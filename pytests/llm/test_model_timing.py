"""验证实际 HTTP 分段、并发隔离、取消清理与非流式记录的隐私边界。"""

from pathlib import Path
from typing import Any

import asyncio
import json
import socket

import httpx
import pytest

from src.core.config.schema import ModelCandidate
from src.core.llm_models import snapshot
from src.core.llm_models.router import ModelRouter
from src.core.llm_models.timing import AttemptTiming, HttpTiming


async def test_real_http_and_parallel_dns(monkeypatch: pytest.MonkeyPatch) -> None:
    """用局部 HTTP 服务确认解析只做一次，连接池复用时不再报告 DNS。"""
    loop = asyncio.get_running_loop()
    original = loop.getaddrinfo
    calls = []

    async def resolve(host: str, port: int, **kwargs: Any) -> Any:
        calls.append(host)
        await asyncio.sleep(0.02)
        return await original('127.0.0.1', port, **kwargs)

    monkeypatch.setattr(loop, 'getaddrinfo', resolve)

    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            for _ in range(2):
                await reader.readuntil(b'\r\n\r\n')
                await asyncio.sleep(0.01)
                writer.write(b'HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok')
                await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    async with await asyncio.start_server(serve, '127.0.0.1', 0) as server:
        port = server.sockets[0].getsockname()[1]

        async def read(name: str) -> None:
            timing = AttemptTiming(name, 'test')
            hooks = {'request': [timing.attach], 'response': [timing.response]}
            async with httpx.AsyncClient(trust_env=False, event_hooks=hooks) as client:
                for _ in range(2):
                    await client.get(f'http://{name}.invalid:{port}/?token=private')
            initial, reused = timing.requests
            assert initial['dnsMs'] >= 10 and initial['tcpMs'] >= 0
            assert initial['headersMs'] >= 5 and initial['status'] == 200
            assert 'dnsMs' not in reused and 'tcpMs' not in reused
            assert 'private' not in json.dumps(timing.data)

        await asyncio.gather(read('first'), read('second'))
    assert len(calls) == 2
    assert loop.getaddrinfo is resolve


@pytest.mark.parametrize('cancel', [False, True])
async def test_failed_resolution_releases_observer(monkeypatch: pytest.MonkeyPatch, cancel: bool) -> None:
    loop = asyncio.get_running_loop()

    async def fail(*args: Any, **kwargs: Any) -> None:
        if cancel:
            raise asyncio.CancelledError
        raise socket.gaierror('unavailable')

    monkeypatch.setattr(loop, 'getaddrinfo', fail)
    row = {}
    timer = HttpTiming(row)
    await timer.trace('connection.connect_tcp.started', {})
    with pytest.raises(asyncio.CancelledError if cancel else socket.gaierror) as error:
        await loop.getaddrinfo('host.invalid', 443)
    await timer.trace('connection.connect_tcp.failed', {'exception': error.value})
    assert row['interruptedStage' if cancel else 'failedStage'] == 'dns'
    assert loop.getaddrinfo is fail


async def test_non_stream_snapshots_are_metadata_only(tmp_path: Path) -> None:
    snapshot.configure_exchanges(tmp_path)
    try:
        candidate = ModelCandidate(name='local', provider='fixture', kind='openai',
                                   identifier='model', base_url='http://localhost', api_key='')

        async def invoke(model: ModelCandidate) -> str:
            raise RuntimeError('private-input')

        with pytest.raises(RuntimeError):
            await ModelRouter('embedding', [candidate]).run(invoke)
        raw = next((tmp_path / 'embedding').glob('*.json')).read_text(encoding='utf8')
        assert 'private-input' not in raw
        info = json.loads(raw)
        assert info['route'][0]['outcome'] == 'failed'
        assert info['providerRequest'] is None
    finally:
        snapshot.configure_exchanges(None)
