"""通过本地 HTTP/1.1 实际建连次数验证跨任务复用和租约回收。"""

from typing import List

import asyncio
import json

import pytest

from .test_router import _candidate

from src.core.config.schema import Config
from src.core.llm_models import snapshot
from src.core.llm_models.connections import ModelConnectionPool
from src.core.llm_models.router import ModelRouters


async def test_stream_reuses_connection_across_tasks_and_reloads(tmp_path, monkeypatch):
    monkeypatch.setenv('NO_PROXY', '*')
    sockets: List[asyncio.StreamWriter] = []
    requests: List[bytes] = []

    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        sockets.append(writer)
        try:
            while True:
                head = await reader.readuntil(b'\r\n\r\n')
                requests.append(head)
                size = next(int(s.split(b':')[1]) for s in head.lower().splitlines()
                            if s.startswith(b'content-length:'))
                await reader.readexactly(size)
                body = b'data: {"choices":[{"delta":{"content":"ok"}}]}\n\ndata: [DONE]\n\n'
                writer.write(b'HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n'
                             b'Set-Cookie: secret=private\r\nTransfer-Encoding: chunked\r\n\r\n'
                             + b'%x\r\n' % len(body) + body + b'\r\n0\r\n\r\n')
                await writer.drain()
        except asyncio.IncompleteReadError:
            pass
        finally:
            writer.close()
            await writer.wait_closed()

    async with await asyncio.start_server(serve, '127.0.0.1', 0) as server:
        cfg = Config()
        item = _candidate('a', 'vendor')
        item.base_url = f'http://127.0.0.1:{server.sockets[0].getsockname()[1]}/v1'
        cfg.routing.chat.candidates = [item]
        cfg.routing.replyer.candidates = [item.model_copy(update={'identifier': 'b'})]
        routers = ModelRouters(cfg)
        snapshot.configure_exchanges(tmp_path)
        try:
            for router in (routers.chat, routers.replyer):
                assert [c async for c in router.stream([])] == [{'text': 'ok'}]
            assert len(sockets) == 1
            assert len(requests) == 2 and b'cookie:' not in requests[-1].lower()
            for task in ('chat', 'replyer'):
                raw = next((tmp_path / task).glob('*.json')).read_text(encoding='utf8')
                attempt = json.loads(raw)['route'][0]
                assert len(attempt['requests']) == 1 and 'poolMs' in attempt
                assert attempt['requests'][0]['reused'] == (task == 'replyer')
            fresh = cfg.model_copy(deep=True)
            fresh.routing.chat.candidates[0].api_key = 'changed'
            routers.apply_config(fresh)
            assert [c async for c in routers.chat.stream([])] == [{'text': 'ok'}]
            assert len(sockets) == 2
        finally:
            await routers.aclose()
            snapshot.configure_exchanges(None)


async def test_retired_entry_keeps_active_stream_and_waiters_can_cancel():
    pool = ModelConnectionPool(capacity=1)
    item = _candidate('a', 'vendor')

    async def blocked():
        async with pool.lease(item, 1):
            pytest.fail('等待任务不能进入被占用的连接')

    async with pool.lease(item, 1) as first:
        waiter = asyncio.create_task(blocked())
        await asyncio.sleep(0)
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        async with pool.lease(item.model_copy(update={'api_key': 'new'}), 1) as other:
            assert other is not first
        pool.retire()
        assert not first.is_closed
        async with pool.lease(item, 1) as second:
            assert first is not second
    await pool.aclose()
    await pool.aclose()
    assert first.is_closed and other.is_closed and second.is_closed
