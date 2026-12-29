"""实时对话按绝对截止时间共用一个预算。后台任务和独立模型请求沿用各自的时限。"""

from __future__ import annotations

from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from typing import AsyncIterator, Iterator, Optional, Tuple

import asyncio
import weakref


class TurnBudgetExpired(Exception):
    """本轮处理超时，不能算作某一条模型连接的故障。"""


class TurnBudget:
    """只由发起回合的任务管理定时器，投递和回执期间解除取消。"""

    def __init__(self, limit_ms: int) -> None:
        owner = asyncio.current_task()
        if owner is None:
            raise RuntimeError('对话时限需要在异步任务中使用')
        self.owner = weakref.ref(owner)
        self.limit_ms = limit_ms
        self.deadline = asyncio.get_running_loop().time() + limit_ms / 1000
        self.timer = asyncio.timeout_at(self.deadline)
        self.review = False

    def remaining_ms(self) -> int:
        return max(0, int((self.deadline - asyncio.get_running_loop().time()) * 1000))

    def check(self) -> None:
        """同步处理跨过截止时间时，禁止再启动候选或提交新的出站动作。"""
        if self.timer.expired() or asyncio.get_running_loop().time() >= self.deadline:
            raise TurnBudgetExpired

    def before_delivery(self) -> None:
        self.check()
        self.timer.reschedule(None)

    def begin_review(self) -> bool:
        """首轮已经生效，剩余不足一秒时放弃可选复核。投递耗时不返还。"""
        if self.remaining_ms() < 1000:
            return False
        self.review = True
        self.timer.reschedule(self.deadline)
        return True


_active: ContextVar[Optional[TurnBudget]] = ContextVar('turn_budget', default=None)


def current_budget() -> Optional[TurnBudget]:
    """新建异步任务会复制上下文，禁止后台摘要等任务继承前台截止时间。"""
    budget = _active.get()
    if budget is None or budget.owner() is not asyncio.current_task() or budget.timer.when() is None:
        return None
    return budget


@asynccontextmanager
async def turn_budget(limit_ms: int) -> AsyncIterator[TurnBudget]:
    """只转换当前定时器触发的超时，外部取消及其他组件的超时原样传播。"""
    budget = TurnBudget(limit_ms)
    token = _active.set(budget)
    try:
        async with budget.timer:
            yield budget
    except TimeoutError as exc:
        if not budget.timer.expired():
            raise
        raise TurnBudgetExpired from exc
    finally:
        _active.reset(token)


_retrieval: ContextVar[Optional[Tuple[asyncio.Timeout, int]]] = ContextVar('retrieval_window', default=None)


@contextmanager
def retrieval_window(timer: asyncio.Timeout, limit_ms: int) -> Iterator[None]:
    """给辅助任务标注独立时限，供模型观察记录区分用户取消和检索窗口到期。"""
    token = _retrieval.set((timer, limit_ms))
    try:
        yield
    finally:
        _retrieval.reset(token)


def retrieval_limit() -> Optional[Tuple[asyncio.Timeout, int]]:
    return _retrieval.get()
