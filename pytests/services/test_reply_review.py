"""验证 QQ 协议回执、同轮重决策和补充发言隔离。"""

from typing import Any, AsyncIterator, Dict
from unittest.mock import AsyncMock, Mock

import asyncio
import pytest

from src.core.api.http import PlatformSendResultBody, platform_send_result
from src.core.api.state import app_state
from src.core.observe.store import event_store
from src.core.platform_io.drivers.qq_ws import QqWebSocketDriver
from src.core.platform_io.types import DeliveryReceipt, InboundMessage, OutboundMessage
from src.core.services.chat.reply_context import check_draft
from src.core.tooling.spec import ToolExecutionResult
from src.platforms.onebot11.backend import BackendOutbound, _parse_outbound
from src.platforms.onebot11.config import AdapterDocument
from src.platforms.onebot11.runner import OneBot11Runner

from .test_planner_mind_service import (
    _Broker,
    _Planner,
    _Replyer,
    _call,
    _group_member,
    _minds,
    _reply_call,
    _tool_chat,
    _turn,
)


class _ConfirmedBroker(_Broker):
    """走真实编码、适配器消费与主体回执处理，替换外部网络。"""

    def __init__(self, fail_at: int = 0) -> None:
        super().__init__()
        self.fail_at = fail_at
        self.calls = 0
        self.results = []

    async def dispatch(self, message: OutboundMessage) -> DeliveryReceipt:
        self.dispatched.append(message)

        async def push(stream_id, channel, payload):
            assert channel == 'qq.send'
            item = _parse_outbound({'stream_id': stream_id, 'payload': payload})
            assert item.receipt_id

            async def outbound() -> AsyncIterator[BackendOutbound]:
                yield item

            async def report(out: BackendOutbound, sent: int, error: str) -> None:
                self.results.append((sent, error))
                key = (out.stream_id, out.turn_id, out.receipt_id)
                assert not app_state.chat.confirm_send(out.stream_id + 1, *key[1:], sent, error)
                assert not app_state.chat.confirm_send(*key, 1000, '')
                await platform_send_result(PlatformSendResultBody(
                    streamId=out.stream_id, turnId=out.turn_id, receiptId=out.receipt_id, sent=sent, error=error,
                ))
                assert not app_state.chat.confirm_send(*key, sent, error)

            async def send(*args):
                self.calls += 1
                if self.calls == self.fail_at:
                    raise asyncio.TimeoutError()
                return {'status': 'ok'}

            backend = Mock(iter_outbound=outbound, report_send_result=AsyncMock(side_effect=report))
            transport = Mock(call_action=AsyncMock(side_effect=send))
            runner = OneBot11Runner(Mock(spec=AdapterDocument), 1, 'test', backend=backend, transport=transport)
            await runner._consume_backend_outbound()
            backend.report_send_result.assert_awaited_once()
            return 1

        return await QqWebSocketDriver(push).send(message)


def _setup(db, monkeypatch, planner, replyer, fail_at=0):
    broker = _ConfirmedBroker(fail_at)
    chat = _tool_chat(db, planner, replyer, broker)
    chat._cfg.conversation_agent.review_after_reply = True
    chat._cfg.typing.delay_enabled = False
    monkeypatch.setattr(app_state, 'chat', chat)
    context = _group_member(chat._registry, '97531', '小李')
    return chat, context, broker


async def _ask(chat, context):
    await chat.send(InboundMessage(text='什么时候，在哪儿集合？', context=context, mentioned_me=True))
    await asyncio.wait_for(_turn(chat, context.stream.id), 3)
    assert not chat._pending_sends


async def test_review_uses_confirmed_bubbles_and_can_end_forced_turn(db, monkeypatch):
    def stop(tools):
        assert {t['function']['name'] for t in tools} == {'silent', 'reply'}
        return _call('silent', mind='说清楚了', reasons=['no_new_value'])

    planner = _Planner([_reply_call('告诉他时间地点'), stop])
    replyer = _Replyer('<say>明天三点。</say><say>在南门。</say>')
    chat, context, broker = _setup(db, monkeypatch, planner, replyer)
    await _ask(chat, context)
    assert broker.results == [(2, '')]
    assert len(planner.messages) == 2 and len(replyer.messages) == 1
    receipt = planner.messages[-1][-1]['content']
    assert '告诉他时间地点' in receipt and '文字："明天三点"' in receipt and '文字："在南门"' in receipt
    assert '<say>' not in receipt
    assert len(_minds(chat, context.stream.id)) == 1
    assert not chat.follow_up_declined(context.stream.id)
    assert event_actions() == ['silent']


def event_actions():
    return [e['action'] for e in event_store.search(kinds=['reply_review']).events]


@pytest.mark.parametrize('fail_at', [0, 2])
async def test_supplement_gets_first_reply_and_independent_receipt(db, monkeypatch, fail_at):
    planner = _Planner([_reply_call('先说时间'), _reply_call('漏说了地点')])
    replyer = _Replyer('<say>明天三点</say>')

    def supplement(tools):
        replyer.text = '<say>在南门</say>'
        return _reply_call('漏说了地点')(tools)

    planner.script[1] = supplement
    chat, context, broker = _setup(db, monkeypatch, planner, replyer, fail_at)
    await _ask(chat, context)
    assert len(planner.messages) == len(replyer.messages) == 2
    receipt = replyer.messages[1][-1]['content']
    assert '明天三点' in receipt and '先说时间' not in receipt
    first, second = broker.dispatched
    assert first.receipt_id != second.receipt_id and first.turn_id == second.turn_id
    assert first.segments == ['明天三点'] and second.segments == ['在南门']
    entries = _minds(chat, context.stream.id)
    assert len(entries) == (1 if fail_at else 2)
    assert not entries[0].get('deliveryFailed')


@pytest.mark.parametrize('fail_at', [1, 2])
async def test_partial_failure_never_reviews_or_remembers_unsent_text(db, monkeypatch, fail_at):
    planner = _Planner([_reply_call('说时间地点')])
    replyer = _Replyer('<say>明天三点</say><say>南门</say>')
    chat, context, broker = _setup(db, monkeypatch, planner, replyer, fail_at)
    await _ask(chat, context)
    assert broker.results == [(fail_at - 1, 'TimeoutError')]
    assert len(planner.messages) == 1
    rows = db.execute("SELECT content FROM messages WHERE role='assistant'").fetchall()
    assert [r[0] for r in rows] == (['<say>明天三点</say>'] if fail_at == 2 else [])


async def test_new_input_stops_review_without_returning_answered_batch(db, monkeypatch):
    class _InterruptedPlanner(_Planner):
        async def stream(self, messages=None, **kwargs: Any) -> AsyncIterator[Dict[str, Any]]:
            if self.messages:
                await chat.send(InboundMessage(text='我改成去北门了', context=context, mentioned_me=True))
            async for item in super().stream(messages, **kwargs):
                yield item

    planner = _InterruptedPlanner([_reply_call('说时间')])
    chat, context, broker = _setup(db, monkeypatch, planner, _Replyer('<say>明天三点</say>'))
    await _ask(chat, context)
    assert len(broker.dispatched) == 1 and len(planner.messages) == 2
    assert [item.text for item in chat._buffers[context.stream.id]] == ['我改成去北门了']
    assert len(_minds(chat, context.stream.id)) == 1


async def test_review_cannot_resend_identical_answer(db, monkeypatch):
    planner = _Planner([_reply_call('先说时间'), _reply_call('再说一遍')])
    chat, context, broker = _setup(db, monkeypatch, planner, _Replyer('<say>明天三点</say>'))
    await _ask(chat, context)
    assert len(planner.messages) == 2
    assert broker.calls == 1
    assert len(_minds(chat, context.stream.id)) == 1


async def test_missing_receipt_does_not_become_history(db, monkeypatch):
    planner = _Planner([_reply_call('回答时间')])
    chat, context, _ = _setup(db, monkeypatch, planner, _Replyer('<say>明天三点</say>'))
    broker = _Broker()
    chat._broker = broker
    wait = asyncio.wait_for

    async def expire_receipt(future, timeout):
        if future in [item[1] for item in chat._pending_sends.values()]:
            timeout = 0
        return await wait(future, timeout)

    monkeypatch.setattr(asyncio, 'wait_for', expire_receipt)
    await _ask(chat, context)
    [message] = broker.dispatched
    assert not chat.confirm_send(context.stream.id, message.turn_id, message.receipt_id, 1, '')
    assert len(planner.messages) == 1 and not _minds(chat, context.stream.id)
    assert not db.execute("SELECT 1 FROM messages WHERE role='assistant'").fetchone()



def _stop_review():
    return _call('silent', mind='已经回应完毕', reasons=['no_new_value'])


async def test_rewrite_only_releases_corrected_reply(db, monkeypatch):
    class _Drafts(_Replyer):
        async def stream(self, messages=None, **kwargs):
            self.messages.append(messages)
            if len(self.messages) == 1:
                yield {'text': '<say>古人说“童子何知，但可乐也”</say>'}
            else:
                yield {'text': '<say>卖萌还得看年纪呀</say>'}

    replyer = _Drafts()
    planner = _Planner([_reply_call('接句玩笑'), _stop_review()])
    chat, context, broker = _setup(db, monkeypatch, planner, replyer)
    await chat.send(InboundMessage(text='多大了还卖萌', context=context, mentioned_me=True))
    await _turn(chat, context.stream.id)
    assert len(replyer.messages) == 2 and len(planner.messages) == 2
    assert '修改原因' in replyer.messages[1][-1]['content']
    assert '未发送草稿' not in str(planner.messages[1])
    assert '童子何知' not in str(planner.messages[1])
    assert [m.segments for m in broker.dispatched] == [['卖萌还得看年纪呀']]
    assert not db.execute("SELECT 1 FROM messages WHERE content LIKE '%童子何知%'").fetchone()


async def test_visible_handoff_facts_and_bounded_rewrite(db, monkeypatch):
    replyer = _Replyer('<say>看不到，我只拿到结果</say>')
    planner = _Planner([_reply_call('说明能看哪些内容')])
    chat, context, broker = _setup(db, monkeypatch, planner, replyer)
    await chat.send(InboundMessage(
        text='小璃你能看到你的planner给replyer发了什么吗', context=context, mentioned_me=True,
    ))
    await _turn(chat, context.stream.id)
    assert len(replyer.messages) == 2
    for request in [planner.messages[0], replyer.messages[0]]:
        assert '两者共享交接内容' in request[0]['content']
        assert '成功发送不代表对方已读' in request[0]['content']
    assert not broker.dispatched and not _minds(chat, context.stream.id)
    assert len(event_store.search(kinds=['reply_draft_rejected']).events) == 2


def test_draft_check_does_not_prohibit_quotes_or_private_reasoning_boundary():
    quote = '古人说“学而时习之”'
    assert check_draft(quote, target='这话什么意思', evidence=quote) is None
    assert check_draft('看不到，我只接到摘要', target='能看到planner传来的完整推理吗', evidence='') is None
    assert check_draft('一啖之歡竟貽後患', target='用古文说', evidence='') is None


@pytest.mark.parametrize('budget,second_query,expected', [
    (1, '', 1), (2, '集合地点', 1), (2, '改期通知', 2),
])
async def test_review_shares_search_budget_and_results(db, monkeypatch, budget, second_query, expected):
    script = [_call('recall', query='集合地点'), _reply_call('答集合问题')]
    if second_query:
        script.append(_call('recall', query=second_query))
    script.append(_stop_review())
    planner = _Planner(script)
    chat, context, broker = _setup(db, monkeypatch, planner, _Replyer('<say>三点南门</say>'))
    chat._cognitive_rounds = budget
    search = AsyncMock()
    search.execute.return_value = ToolExecutionResult('recall', True, observation='旧通知写明南门集合')
    chat._tool_registry.configure_action_executor('recall', search)
    await _ask(chat, context)
    assert len(broker.dispatched) == 1
    assert len(planner.messages) == len(script)
    assert '旧通知写明南门集合' in str(planner.messages[2])
    assert '本轮发送回执' in planner.messages[2][-1]['content']
    assert search.execute.await_count == expected
    assert event_actions() == ['silent']


async def test_impression_refresh_is_shared_and_does_not_delay_chat(db, monkeypatch):
    planner = _Planner([_reply_call('回答时间'), _stop_review()])
    chat, context, broker = _setup(db, monkeypatch, planner, _Replyer('<say>明天三点</say>'))
    pending = asyncio.Event()

    async def refresh(*args):
        await pending.wait()

    slow = AsyncMock(side_effect=refresh)
    monkeypatch.setattr(chat, '_conversation_impression', slow)
    try:
        await _ask(chat, context)
        assert len(broker.dispatched) == 1
        assert chat._live_impression(context, 100) is None
        assert slow.await_count == 1
    finally:
        pending.set()
        await asyncio.gather(*chat._impression_tasks.values())


async def test_slow_expression_selection_does_not_hold_reply(db, monkeypatch):
    planner = _Planner([_reply_call('回答时间'), _stop_review()])
    chat, context, broker = _setup(db, monkeypatch, planner, _Replyer('<say>明天三点</say>'))
    monkeypatch.setattr('src.core.services.chat.context_build.EXPRESSION_WAIT_SECONDS', 0.02)
    monkeypatch.setattr('src.core.services.chat.context_build.fetch_expression_pool', lambda *a, **kw: ([object()], 1))
    selector = AsyncMock()

    async def select(*args, **kwargs):
        await asyncio.Event().wait()

    selector.select.side_effect = select
    chat._expression_selector = selector
    await _ask(chat, context)
    assert len(broker.dispatched) == 1 and selector.select.await_count == 1
    assert event_store.search(kinds=['expression_select']).events[0]['source'] == 'timeout'



async def test_review_waits_for_evidence_before_committing_correction(db, monkeypatch):
    lookup = _call('recall', query='改期通知')
    premature = _call('reply', mind='还没看到结果', reasons=['can_add_value'], target=1,
                      length='brief', reference='猜测可能改期')
    lookup['tool_calls'].extend(premature['tool_calls'])
    planner = _Planner([_reply_call('说时间'), lookup, _stop_review()])
    chat, context, broker = _setup(db, monkeypatch, planner, _Replyer('<say>三点南门</say>'))
    chat._cognitive_rounds = 2
    search = AsyncMock()
    search.execute.return_value = ToolExecutionResult('recall', True, observation='没有改期')
    chat._tool_registry.configure_action_executor('recall', search)
    await _ask(chat, context)
    assert search.execute.await_count == 1
    assert len(planner.messages) == 3 and '没有改期' in str(planner.messages[-1])
    assert len(broker.dispatched) == 1 and event_actions() == ['silent']


@pytest.mark.parametrize('review', [False, True])
async def test_turn_budget_expiry_never_replays_confirmed_message(db, monkeypatch, review):
    """慢决策应停止本轮，慢复核应保留已确认的首轮结果且只结算一次。"""
    class SlowPlanner(_Planner):
        async def stream(self, messages=None, **kwargs: Any) -> AsyncIterator[Dict[str, Any]]:
            if not review or self.messages:
                await asyncio.Event().wait()
            async for item in super().stream(messages, **kwargs):
                yield item

    planner = SlowPlanner([_reply_call('先说时间')])
    chat, context, broker = _setup(db, monkeypatch, planner, _Replyer('<say>三点</say>'))
    chat._cfg.conversation_agent.turn_timeout_ms = 1500
    finish = Mock(wraps=chat._finish_acted_turn)
    monkeypatch.setattr(chat, '_finish_acted_turn', finish)
    await _ask(chat, context)
    errors = event_store.search(kinds=['llm_error']).events
    if review:
        assert broker.results == [(1, '')] and finish.call_count == 1
        assert event_actions() == ['timeout'] and not errors
    else:
        assert not broker.dispatched and not finish.called
        assert [event['errorKind'] for event in errors] == ['budget']
