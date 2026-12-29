"""模型路由共享的 HTTP 连接。每组路由独立持有，热更新只淘汰旧连接，在途流可以正常收尾。"""

from __future__ import annotations

from contextlib import asynccontextmanager
from http.cookiejar import CookieJar, DefaultCookiePolicy
from typing import Any, AsyncIterator, Dict, Set, Tuple

import asyncio
import os
import time

import httpx

from .timing import current_attempt, elapsed_ms, http_hooks

from src.core.config.schema import ModelCandidate
from src.core.logging.logger import get_logger

logger = get_logger(__name__)


class _NoCookies(DefaultCookiePolicy):
    """模型认证逐请求提供，不能让上一轮响应设置下一轮的 Cookie。"""

    def set_ok(self, cookie: Any, request: Any) -> bool:
        return False


def _proxy_environment() -> Tuple[Tuple[str, str], ...]:
    """与 HTTPX 默认环境代理及证书配置一起更新，内容仅作进程内比较。"""
    return tuple(sorted(
        (name, value) for name, value in os.environ.items()
        if name.lower() in ('http_proxy', 'https_proxy', 'all_proxy', 'no_proxy', 'ssl_cert_file', 'ssl_cert_dir')
    ))


class _Entry:
    """HTTPX 负责剔除断开的套接字。统一在外层排队，避免把拥塞时长算进建连耗时。"""

    def __init__(self, timeout: float, capacity: int) -> None:
        self.client = httpx.AsyncClient(
            timeout=timeout, cookies=CookieJar(policy=_NoCookies()), **http_hooks(),
            limits=httpx.Limits(max_connections=capacity, max_keepalive_connections=min(capacity, 8),
                                keepalive_expiry=60),
        )
        self.slots = asyncio.Semaphore(capacity)
        self.users = 0
        self.retired = False


class ModelConnectionPool:
    """在单个运行时内跨任务复用客户端。租约覆盖排队、读取及整个流的关闭过程。"""

    def __init__(self, capacity: int = 32) -> None:
        if capacity < 1:
            raise ValueError('连接并发数必须大于 0')
        self._capacity = capacity
        self._entries: Dict[Tuple[Any, ...], _Entry] = {}
        self._closing: Set[asyncio.Task[None]] = set()
        self._environment = _proxy_environment()
        self._closed = False
        self._idle = asyncio.Event()
        self._idle.set()
        self._users = 0

    def _close(self, entry: _Entry) -> None:
        task = asyncio.create_task(entry.client.aclose())
        self._closing.add(task)
        task.add_done_callback(self._closed_entry)

    def _closed_entry(self, task: asyncio.Task[None]) -> None:
        """热更新的关闭任务可能早于停机完成，及时取回并记录异常。"""
        self._closing.discard(task)
        if not task.cancelled() and (error := task.exception()) is not None:
            logger.error('模型连接池关闭失败', error=type(error).__name__)

    def retire(self) -> None:
        """撤下旧配置，空闲连接立即安排关闭，最后一名使用者释放时关闭在途连接。"""
        for entry in self._entries.values():
            entry.retired = True
            if not entry.users:
                self._close(entry)
        self._entries.clear()

    async def aclose(self) -> None:
        """停止新租约，等所有在途请求和异步关闭操作结束。"""
        self._closed = True
        self.retire()
        await self._idle.wait()
        if self._closing:
            await asyncio.gather(*self._closing)

    @asynccontextmanager
    async def lease(self, candidate: ModelCandidate, timeout: float) -> AsyncIterator[httpx.AsyncClient]:
        """按实际连接、凭据和超时隔离。键只保留在内存中，不进入观测和日志。"""
        if self._closed:
            raise RuntimeError('模型连接池已关闭')
        environment = _proxy_environment()
        if self._environment != environment:
            self.retire()
            self._environment = environment
        key = (candidate.provider, candidate.base_url.rstrip('/'), candidate.kind, candidate.auth_type,
               candidate.auth_name, candidate.api_key, timeout)
        entry = self._entries.get(key)
        if entry is None:
            entry = self._entries[key] = _Entry(timeout, self._capacity)
        entry.users += 1
        self._users += 1
        self._idle.clear()
        started = time.monotonic()
        acquired = False
        attempt = current_attempt()
        try:
            try:
                async with asyncio.timeout(timeout):
                    await entry.slots.acquire()
                    acquired = True
            except TimeoutError as exc:
                # 只在超时分支导入，避免协议实现与连接层形成模块初始化环。
                from .openai import LlmError
                raise LlmError('pool', '等待模型连接池空位超时') from exc
            finally:
                if attempt is not None:
                    attempt.data['poolMs'] = attempt.data.get('poolMs', 0) + elapsed_ms(started)
            yield entry.client
        finally:
            if acquired:
                entry.slots.release()
            entry.users -= 1
            self._users -= 1
            if entry.retired and not entry.users:
                self._close(entry)
            if not self._users:
                self._idle.set()


@asynccontextmanager
async def model_client(timeout: float) -> AsyncIterator[httpx.AsyncClient]:
    """只有具备生命周期的路由组可以持有连接，独立测试及单次探测随调用结束关闭。"""
    attempt = current_attempt()
    if attempt is not None and attempt.pool is not None and attempt.candidate is not None:
        async with attempt.pool.lease(attempt.candidate, timeout) as client:
            yield client
    else:
        async with httpx.AsyncClient(**http_hooks(), timeout=timeout) as client:
            yield client
