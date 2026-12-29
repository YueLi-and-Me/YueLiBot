"""记录一次候选尝试中的实际 HTTP 阶段。不额外发起解析、探测或模型请求。"""

from __future__ import annotations

from contextvars import ContextVar
from typing import TYPE_CHECKING, Any, Dict, List, Optional

import asyncio
import socket
import time

if TYPE_CHECKING:
    from .connections import ModelConnectionPool

    from src.core.config.schema import ModelCandidate


def elapsed_ms(start: float) -> int:
    """用单调时钟计算经过的毫秒数，保留零毫秒的快速命中。"""
    return int((time.monotonic() - start) * 1000)


class AttemptTiming:
    """同一候选可能重试或分批发送多个请求。只保留计时、分类和状态码。"""

    def __init__(self, model: str, provider: str, pool: Optional[ModelConnectionPool] = None,
                 candidate: Optional[ModelCandidate] = None) -> None:
        self.pool = pool
        self.candidate = candidate
        self.started = time.monotonic()
        self.has_alternative = False
        self.requests: List[Dict[str, Any]] = []
        self.data: Dict[str, Any] = {'model': model, 'provider': provider, 'requests': self.requests}

    def finish(self, outcome: str) -> None:
        self.pool = None
        self.candidate = None
        self.data.update(outcome=outcome, totalMs=elapsed_ms(self.started))

    async def attach(self, request: Any) -> None:
        """HTTPX 请求钩子。每次重试使用独立记录，不保存 URL、请求头或正文。"""
        row: Dict[str, Any] = {}
        self.requests.append(row)
        request.extensions['trace'] = HttpTiming(row).trace
        request.extensions['model_timing'] = row

    async def response(self, response: Any) -> None:
        row = response.request.extensions.get('model_timing')
        if row is not None:
            row['status'] = response.status_code
            if 'network_stream' in response.extensions:
                row['reused'] = 'tcpMs' not in row and 'connectMs' not in row


_current: ContextVar[Optional[AttemptTiming]] = ContextVar('model_attempt', default=None)


def begin_attempt(attempt: AttemptTiming) -> Optional[AttemptTiming]:
    """嵌套调用结束时恢复外层计时器，避免将下一个候选附到上一份记录。"""
    previous = _current.get()
    _current.set(attempt)
    return previous


def end_attempt(previous: Optional[AttemptTiming]) -> None:
    _current.set(previous)


def has_alternative() -> bool:
    """还有可用候选时，瞬时故障交由外层切换，避免在单一连接上消耗全部时间。"""
    attempt = _current.get()
    return attempt is not None and 'outcome' not in attempt.data and attempt.has_alternative


def current_attempt() -> Optional[AttemptTiming]:
    """长寿命客户端在实际请求时寻找所属候选，不捕获创建客户端的那一轮。"""
    attempt = _current.get()
    return attempt if attempt is not None and 'outcome' not in attempt.data else None


async def _request(request: Any) -> None:
    attempt = current_attempt()
    if attempt is not None:
        await attempt.attach(request)


async def _response(response: Any) -> None:
    attempt = current_attempt()
    if attempt is not None:
        await attempt.response(response)


def http_hooks() -> Dict[str, Any]:
    return {'event_hooks': {'request': [_request], 'response': [_response]}} if current_attempt() else {}


# httpcore 的 connect_tcp 包含系统解析。只在实际建连区间观察当前循环的解析，
# 不改进程级 socket、不预解析、不改解析结果。并发连接用任务局部变量各自归账。
_resolving: ContextVar[Optional[HttpTiming]] = ContextVar('model_resolving', default=None)
_observers: Dict[asyncio.AbstractEventLoop, ResolverObserver] = {}


class ResolverObserver:
    """同一事件循环并发建连共用一个观察器。最后一个请求退出时原样恢复。"""

    def __init__(self, loop: asyncio.BaseEventLoop) -> None:
        self.loop = loop
        self.users = 0
        self.resolve = loop.getaddrinfo
        self.original = vars(loop).get('getaddrinfo')
        loop.getaddrinfo = self.timed_resolve

    async def timed_resolve(self, *args: Any, **kwargs: Any) -> Any:
        observer = _resolving.get()
        if observer is None or observer.resolver is not self:
            return await self.resolve(*args, **kwargs)
        started = time.monotonic()
        try:
            return await self.resolve(*args, **kwargs)
        except socket.gaierror:
            observer.row['failedStage'] = 'dns'
            raise
        except asyncio.CancelledError:
            observer.row['interruptedStage'] = 'dns'
            raise
        finally:
            observer.dns_seconds += time.monotonic() - started

    def release(self) -> None:
        self.users -= 1
        if self.users:
            return
        del _observers[self.loop]
        # 不覆盖建连期间其他组件安装的解析器。
        if self.loop.getaddrinfo == self.timed_resolve:
            if self.original is None:
                del self.loop.getaddrinfo
            else:
                self.loop.getaddrinfo = self.original


class HttpTiming:
    """一次请求的分段计时。复用连接时不虚构 DNS、TCP 或 TLS 数字。"""

    def __init__(self, row: Dict[str, Any]) -> None:
        self.row = row
        self.resolver: Optional[ResolverObserver] = None
        self.dns_seconds = 0.0
        self.starts: Dict[str, float] = {}

    async def trace(self, event: str, info: Dict[str, Any]) -> None:
        """只消费 httpcore 的阶段事件，不读取可能含认证信息的事件参数。"""
        _, stage, state = event.rsplit('.', 2)
        field = {
            'connect_tcp': 'connect', 'start_tls': 'tls',
            'receive_response_headers': 'headers', 'receive_response_body': 'body',
        }.get(stage)
        if not field:
            return
        if state == 'started':
            self.starts[field] = time.monotonic()
            if field == 'connect':
                loop = asyncio.get_running_loop()
                if isinstance(loop, asyncio.BaseEventLoop):
                    if loop not in _observers:
                        _observers[loop] = ResolverObserver(loop)
                    self.resolver = _observers[loop]
                    self.resolver.users += 1
                    _resolving.set(self)
            return
        if state not in ('complete', 'failed') or field not in self.starts:
            return
        duration = time.monotonic() - self.starts.pop(field)
        if field == 'connect' and self.resolver is not None:
            self.resolver.release()
            self.resolver = None
            _resolving.set(None)
            self.row['dnsMs'] = int(self.dns_seconds * 1000)
            duration = max(0.0, duration - self.dns_seconds)
            self.dns_seconds = 0.0
            field = 'tcp'
        self.row[field + 'Ms'] = int(duration * 1000)
        if state == 'failed':
            if isinstance(info.get('exception'), (asyncio.CancelledError, GeneratorExit)):
                self.row.setdefault('interruptedStage', field)
            else:
                self.row.setdefault('failedStage', field)
