"""实时检索的并发、时限与回合隔离验收。"""

from typing import Any, AsyncIterator, Dict
from unittest.mock import AsyncMock, Mock

import asyncio
import pytest

from src.core.llm_models.budget import turn_budget
from src.core.platform_io.types import InboundMessage
from src.core.services.chat.retrieval import current_retrieval, turn_retrieval
from src.core.services.maintenance.vector import VectorService

from .test_planner_mind_service import (
    _Broker,
    _Planner,
    _Replyer,
    _call,
    _group_member,
    _reply_call,
    _tool_chat,
    _turn,
)


async def test_same_round_shares_only_exact_query_and_service(db):
    service = Mock(spec=VectorService)
    service.embed_query = AsyncMock(return_value=b'first')
    other = Mock(spec=VectorService)
    other.embed_query = AsyncMock(return_value=b'other')
    for iteration in (1, 2):
        async with turn_budget(5000) as budget, turn_retrieval(budget, 3000) as retrieval:
            assert 0 < retrieval.allowance_ms() <= 2500
            first = retrieval.start(service, '同一查询')
            assert retrieval.start(service, '同一查询') is first
            assert await first == b'first'
            assert await retrieval.start(other, '同一查询') == b'other'
            assert await retrieval.start(service, '不同查询') == b'first'
            assert service.embed_query.await_count == iteration * 2
        assert current_retrieval() is None


async def test_cancelled_consumer_leaves_shared_vector_and_exit_reaps_prefetch(db, monkeypatch):
    chat = _tool_chat(db, _Planner([]), _Replyer())
    finished = asyncio.Event()
    started = asyncio.Event()

    async def compute(text):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            finished.set()

    monkeypatch.setattr(chat._vector, '_client', Mock())
    monkeypatch.setattr(chat._vector, 'embed_query', compute)
    async with turn_budget(5000) as budget, turn_retrieval(budget, 3000) as retrieval:
        task = retrieval.start(chat._vector, '测试')
        await started.wait()
        consumer = asyncio.create_task(chat._embed_query('测试'))
        await asyncio.sleep(0)
        consumer.cancel()
        with pytest.raises(asyncio.CancelledError):
            await consumer
        assert not task.done()
    assert finished.is_set() and task.cancelled()


async def test_mandatory_reply_starts_embedding_with_planner_and_limits_wait(db, monkeypatch):
    started = asyncio.Event()
    calls = []

    async def embed(text):
        calls.append(text)
        started.set()
        await asyncio.Event().wait()

    class Planner(_Planner):
        async def stream(self, messages=None, **kwargs: Any) -> AsyncIterator[Dict[str, Any]]:
            await asyncio.wait_for(started.wait(), timeout=0.5)
            async for item in super().stream(messages, **kwargs):
                yield item

    broker = _Broker()
    chat = _tool_chat(db, Planner([_reply_call('说清时间')]), _Replyer(), broker)
    chat._cfg.conversation_agent.retrieval_timeout_ms = 100
    monkeypatch.setattr(chat._vector, '_client', Mock())
    monkeypatch.setattr(chat._vector, 'embed_query', embed)
    ctx = _group_member(chat._registry, '97531', '小李')
    await chat.send(InboundMessage(text='什么时候见面？', context=ctx, mentioned_me=True))
    await asyncio.wait_for(_turn(chat, ctx.stream.id), timeout=2)
    assert len(calls) == 1 and len(broker.dispatched) == 1


async def test_discretionary_silence_never_requests_embedding(db, monkeypatch):
    planner = _Planner([_call('silent', mind='在聊别的事情', reasons=['others_conversation'])])
    chat = _tool_chat(db, planner, _Replyer())
    embed = AsyncMock()
    monkeypatch.setattr(chat._vector, '_client', Mock())
    monkeypatch.setattr(chat._vector, 'embed_query', embed)
    ctx = _group_member(chat._registry, '97531', '小李')
    await chat.send(InboundMessage(text='月璃在吗', context=ctx, name_mentioned=True))
    await _turn(chat, ctx.stream.id)
    assert planner.messages
    embed.assert_not_awaited()


async def test_underlying_timeout_is_not_misreported_as_window_expiry(db):
    service = Mock(spec=VectorService)
    service.embed_query = AsyncMock(side_effect=TimeoutError('内部超时'))
    async with turn_budget(5000) as budget, turn_retrieval(budget, 3000) as retrieval:
        with pytest.raises(TimeoutError, match='内部超时'):
            await retrieval.start(service, '查询')
