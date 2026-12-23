"""共同群询问按实际成员、时间、群归属与发言身份隔离。"""

from dataclasses import replace
from typing import Any, Dict, List

import pytest

from src.core.api.http import PlatformInboundBody
from src.core.memory.group_replies import recall_group_replies
from src.core.memory.store import MemoryStore
from src.core.platform_io.registry import StreamRegistry
from src.core.platform_io.types import InboundMessage
from src.core.runtime.clock import now
from src.platforms.onebot11.backend import BackendClient
from src.platforms.onebot11.config import GroupAccessConfig
from src.platforms.onebot11.events import QqInboundEvent
from src.platforms.onebot11.group_history import shared_group_history
from src.platforms.onebot11.runner import OneBot11Runner

from .test_m3_2_napcat import _document
from pytests.services.test_planner_mind_service import _Planner, _Replyer, _reply_call, _tool_chat, _turn


_AT = now() // 1000 - 3
_QUERY = '刚才群里对小林说话温柔一点'
_EVENT = QqInboundEvent('direct', '24680', '24680', '旁观者', '', '月璃', _QUERY, False, '123')


def _line(at: int, who: int, name: str, content: str, group: int = 11111) -> Dict[str, Any]:
    return {
        'time': at, 'message_type': 'group', 'group_id': group, 'user_id': who,
        'sender': {'user_id': who, 'card': name}, 'group_name': '读书群' if group == 11111 else '游戏群',
        'message': [{'type': 'text', 'data': {'text': content}}],
    }


class _Transport:
    def __init__(self) -> None:
        self.member = {'user_id': 24680, 'join_time': _AT - 600}
        self.messages = [
            _line(_AT - 601, 13579, '月璃', '入群前的消息'),
            _line(_AT - 301, 55555, '小林同学', '怎么不给我买蛋糕'),
            _line(_AT - 298, 13579, '月璃', '自己攒点零花钱'),
            _line(_AT - 297, 13579, '月璃', '周末再去吧'),
            _line(_AT - 296, 11112, '月璃', '同名用户的消息'),
            dict(_line(_AT - 293, 13579, '月璃', '已撤回'), recalled=True),
            dict(_line(_AT - 291, 13579, '月璃', '私聊机密'), message_type='private'),
            _line(_AT - 289, 13579, '月璃', '非共同群', 33333),
            _line(_AT + 1, 13579, '月璃', '提问之后'),
        ]
        self.actions: List[str] = []

    async def call_action(self, action, params):
        self.actions.append(action)
        group = params['group_id']
        if action == 'get_group_member_info':
            assert params['no_cache'] and params['user_id'] == 24680
            return {'data': {'group_id': group, **self.member}}
        assert action == 'get_group_msg_history'
        return {'data': {'messages': self.messages if group == 11111 else [
            _line(_AT - 90, 77777, '小周', '晚上一起开黑', group),
        ]}}

    async def iter_events(self):
        yield {
            'post_type': 'message', 'message_type': 'private', 'time': _AT,
            'message_id': 123, 'user_id': 24680, 'self_id': 13579,
            'message': [{'type': 'text', 'data': {'text': _QUERY}}],
            'sender': {'user_id': 24680, 'nickname': '旁观者'},
        }


async def _lookup(transport, event=_EVENT):
    return await shared_group_history(transport, event, ['11111', '22222'], '13579', _AT)


async def test_public_history_selects_one_group_without_requiring_reader_speech():
    transport = _Transport()
    result = await _lookup(transport)
    assert result.group == '11111'
    assert [line.speaker for line in result.lines] == ['member', 'bot', 'bot', 'member']
    assert [line.text for line in result.lines] == [
        '怎么不给我买蛋糕', '自己攒点零花钱', '周末再去吧', '同名用户的消息',
    ]
    assert not (await _lookup(transport, replace(_EVENT, text='群里说了什么'))).lines
    assert (await _lookup(transport, replace(_EVENT, text='你刚才对小林有点凶'))).group == '11111'
    assert await _lookup(transport, replace(_EVENT, text='你刚才对小陈说了啥')) is None
    assert await _lookup(transport, replace(_EVENT, text='你刚才怎么凶我了')) is None
    assert (await _lookup(transport, replace(_EVENT, text='群22222最近聊什么'))).group == '22222'
    assert (await _lookup(transport, replace(_EVENT, text='游戏群里说了什么'))).group == '22222'
    assert (await _lookup(transport, replace(_EVENT, text='群里谁说要开黑'))).group == '22222'
    assert (await _lookup(transport, replace(_EVENT, text='在11111群里说了什么'))).group == '11111'
    assert not (await _lookup(transport, replace(_EVENT, text='在33333群里说了什么'))).lines


@pytest.mark.parametrize('invalid', [
    {'user_id': 11112}, {'group_id': 33333}, {'join_time': 0}, {'join_time': None}, {'join_time': _AT},
])
async def test_unverified_membership_never_reads_history(invalid):
    transport = _Transport()
    transport.member.update(invalid)
    assert not (await _lookup(transport)).lines
    assert 'get_group_msg_history' not in transport.actions


async def test_only_authored_private_questions_trigger_lookup():
    transport = _Transport()
    assert await _lookup(transport, replace(_EVENT, authored_text='看看转发')) is None
    assert await _lookup(transport, replace(_EVENT, stream_kind='group')) is None
    assert await _lookup(transport, replace(_EVENT, sender_external_id='77777')) is None
    assert not transport.actions


async def test_private_identity_and_time_are_checked_in_backend(db):
    result = await _lookup(_Transport())
    direct = StreamRegistry(db).resolve_inbound('qq', 'direct', '24680', '24680', '旁观者', '', 1)
    at = _AT * 1000
    bound = MemoryStore(db).append_message(direct.stream.id, direct.person.id, 'user', _QUERY, at)

    def render(history):
        return recall_group_replies(db, direct, _QUERY, at, bound, history=history)

    assert '零花钱' in render(result)
    assert not render(result.model_copy(update={'reader': '77777'}))
    assert not render(result.model_copy(update={'joined_at': at}))
    assert not render(result.model_copy(update={'lines': (result.lines[0].model_copy(update={'at': at}),)}))


async def test_runner_passes_history_separately_to_both_private_prompt_stages(db):
    bodies = []

    class Http:
        async def post(self, path, json):
            bodies.append(PlatformInboundBody.model_validate(json))
            return self

        def raise_for_status(self):
            pass

        def json(self):
            return {'accepted': True}

    backend = BackendClient(1, 'test')
    backend._http = Http()
    runner = OneBot11Runner(
        _document(1, group=GroupAccessConfig(list=['11111', '22222'])), backend_port=1,
        token='test', transport=_Transport(), backend=backend,
    )
    await runner._consume_protocol_events('13579', '月璃')
    [body] = bodies
    assert body.text == _QUERY and body.shared_group_history.group == '11111'
    planner = _Planner([_reply_call('认真回答')])
    replyer = _Replyer()
    chat = _tool_chat(db, planner, replyer)
    direct = chat._registry.resolve_inbound('qq', 'direct', '24680', '24680', '旁观者', '', 1)
    await chat.send(InboundMessage(text=body.text, context=direct, shared_group_history=body.shared_group_history))
    await _turn(chat, direct.stream.id)
    for calls in (planner.messages, replyer.messages):
        [excerpt] = [item for item in calls[-1] if '零花钱' in str(item)]
        assert excerpt['role'] == 'user' and '小林同学' in excerpt['content']
        assert '开黑' not in str(calls[-1])
    assert not db.execute("SELECT 1 FROM messages WHERE content LIKE '%零花钱%'").fetchone()


async def test_failed_status_does_not_let_membership_cache_authorize_history():
    class Unavailable(_Transport):
        async def call_action(self, action, params):
            assert action == 'get_group_member_info'
            raise TimeoutError()

    assert not (await _lookup(Unavailable())).lines
    assert not (await shared_group_history(_Transport(), _EVENT, ['11111'], '13579', None)).lines


async def test_recent_window_does_not_include_earlier_bystander_chat():
    transport = _Transport()
    transport.member['join_time'] = _AT - 86400
    transport.messages = [_line(_AT - 7200, 55555, '小林同学', '两小时前的消息')]
    assert not (await shared_group_history(transport, _EVENT, ['11111'], '13579', _AT)).lines
    event = replace(_EVENT, text='今天群里小林说了什么')
    assert (await _lookup(transport, event)).lines[0].text == '两小时前的消息'


async def test_recent_anchor_preserves_question_and_split_answer_across_cutoff():
    transport = _Transport()
    transport.member['join_time'] = _AT - 7200
    transport.messages = [
        _line(_AT - 3800, 44444, '小雨', '另一件事'),
        _line(_AT - 3609, 55555, '阿竹', '周末去哪里看展'),
        _line(_AT - 3602, 13579, '月璃', '在北馆'),
        _line(_AT - 3580, 13579, '月璃', '记得提前预约'),
        _line(_AT - 3200, 33333, '甲', '已经换了个话题'),
    ]
    event = replace(_EVENT, text='你刚才在群里说预约什么')
    result = await _lookup(transport, event)
    assert [line.text for line in result.lines] == ['周末去哪里看展', '在北馆', '记得提前预约']
    transport.member['join_time'] = _AT - 3605
    result = await _lookup(transport, event)
    assert [line.text for line in result.lines] == ['在北馆', '记得提前预约']
    transport.messages = transport.messages[:3]
    assert not (await shared_group_history(transport, event, ['11111'], '13579', _AT)).lines


async def test_dense_conversation_preserves_anchor_and_limits_excerpt():
    transport = _Transport()
    transport.messages = [_line(_AT - 100 + i, 77777, '小周', f'第{i}条') for i in range(25)]
    transport.messages[12] = _line(_AT - 88, 55555, '小林同学', '今天去哪儿')
    result = await _lookup(transport)
    assert len(result.lines) == 10
    assert any(line.text == '今天去哪儿' for line in result.lines)
    assert list(result.lines) == sorted(result.lines, key=lambda line: line.at)


@pytest.mark.parametrize(('question', 'needs_search'), [
    ('还记得刚才在群里跟小林说什么了吗', False),
    ('你在群里怎么回复小林的', False),
    ('在群里跟阿竹说了什么', True),
    ('你在群里跟小林说了什么，顺便查查上次见面的时间', True),
    ('群里有人提过我以前的工作吗', True),
])
async def test_only_a_supported_quote_question_skips_memory_tools(db, question, needs_search):
    history = await _lookup(_Transport())
    names = []

    def decide(tools):
        names.extend(tool['function']['name'] for tool in tools)
        return _reply_call('接着聊')(tools)

    planner = _Planner([decide])
    chat = _tool_chat(db, planner, _Replyer())
    chat._cognitive_rounds = 4
    direct = chat._registry.resolve_inbound('qq', 'direct', '24680', '24680', '旁观者', '', 1)
    await chat.send(InboundMessage(text=question, context=direct, shared_group_history=history))
    await _turn(chat, direct.stream.id)
    assert len(planner.messages) == 1
    assert 'reply' in names
    assert ('recall' in names) is needs_search
    assert ('inspect' in names) is needs_search
