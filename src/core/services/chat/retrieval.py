"""一轮实时对话只复用查询向量，不缓存事实、权限结果、排序或回复内容。"""

from __future__ import annotations

from contextlib import asynccontextmanager
from contextvars import ContextVar
from typing import AsyncIterator, Dict, Optional, Tuple

import asyncio

from src.core.llm_models.budget import TurnBudget, retrieval_window
from src.core.logging.logger import get_logger
from src.core.observe import events as trace
from src.core.services.maintenance.vector import VectorService

logger = get_logger(__name__)


class TurnRetrieval:
    """每轮拥有独立任务表。仅等待查询向量，必要的词面召回和权限检查始终在原调用点执行。"""

    def __init__(self, budget: TurnBudget, limit_ms: int) -> None:
        self.budget = budget
        self.limit_ms = limit_ms
        self.closed = False
        self._tasks: Dict[Tuple[VectorService, str], asyncio.Task[Optional[bytes]]] = {}

    def allowance_ms(self) -> int:
        """辅助请求最多使用当前剩余时间的一半，为后续正文生成预留时间。"""
        return min(self.limit_ms, self.budget.remaining_ms() // 2)

    def start(self, service: VectorService, text: str) -> asyncio.Task[Optional[bytes]]:
        """同一服务、同一原文只启动一次。只在当前事件循环、首次挂起之前登记任务。"""
        if self.closed:
            raise RuntimeError('本轮检索已经结束')
        key = (service, text)
        if key not in self._tasks:
            self._tasks[key] = asyncio.create_task(self._compute(service, text, self.allowance_ms()))
        else:
            trace.emit('retrieval_vector', source='reuse')
        return self._tasks[key]

    async def _compute(self, service: VectorService, text: str, limit: int) -> Optional[bytes]:
        """只处理自身计时器的到期，外部取消及底层抛出的异常按原语义传播。"""
        timer = asyncio.timeout(limit / 1000)
        try:
            async with timer:
                with retrieval_window(timer, limit):
                    return await service.embed_query(text)
        except TimeoutError:
            if not timer.expired():
                raise
            logger.warning('实时查询向量超过检索时限，本次保留词面检索', limitMs=limit)
            trace.emit('retrieval_vector', source='timeout', limitMs=limit)
            return None

    async def close(self) -> None:
        """回合提前结束时取消尚未完成的预取，取回异常并释放查询原文。"""
        self.closed = True
        tasks = list(self._tasks.values())
        self._tasks.clear()
        for task in tasks:
            if not task.done():
                task.cancel()
        for result in await asyncio.gather(*tasks, return_exceptions=True):
            if isinstance(result, Exception):
                logger.error('实时查询向量任务失败', error=type(result).__name__)


_active: ContextVar[Optional[TurnRetrieval]] = ContextVar('turn_retrieval', default=None)


def current_retrieval() -> Optional[TurnRetrieval]:
    """工具执行子任务也能命中本轮任务表，回合退出后不再复用。"""
    retrieval = _active.get()
    return retrieval if retrieval is not None and not retrieval.closed else None


@asynccontextmanager
async def turn_retrieval(budget: TurnBudget, limit_ms: int) -> AsyncIterator[TurnRetrieval]:
    """作用域包含首轮和发言后复核，互相独立的会话不能共享任务。"""
    retrieval = TurnRetrieval(budget, limit_ms)
    token = _active.set(retrieval)
    try:
        yield retrieval
    finally:
        _active.reset(token)
        await retrieval.close()
