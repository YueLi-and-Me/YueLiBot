"""验证绝对截止时间、故障归属与异步任务隔离。"""

from typing import List

import asyncio
import json
import pytest

from .test_router import _candidate

from src.core.config.schema import ModelCandidate
from src.core.llm_models import snapshot
from src.core.llm_models.budget import TurnBudgetExpired, current_budget, turn_budget
from src.core.llm_models.openai import LlmError
from src.core.llm_models.router import ModelRouter


async def test_total_limit_interrupts_next_attempt_without_penalty(tmp_path):
    calls: List[str] = []
    router = ModelRouter('embedding', [_candidate(name, name) for name in ('A', 'B', 'C')])

    async def slow(candidate: ModelCandidate) -> str:
        calls.append(candidate.name)
        if candidate.name == 'A':
            await asyncio.sleep(0.02)
            raise LlmError('format', '本次输入不兼容')
        await asyncio.Event().wait()
        return '不应返回'

    snapshot.configure_exchanges(tmp_path)
    try:
        with pytest.raises(TurnBudgetExpired):
            async with turn_budget(250):
                await router.run(slow)
    finally:
        snapshot.configure_exchanges(None)
    assert current_budget() is None
    assert calls == ['A', 'B']
    assert not router.inspect()['coolingDown'] and not router.inspect()['modelTimeouts']
    record = json.loads(next(tmp_path.glob('*/*.json')).read_text(encoding='utf8'))
    first, second = record['route']
    assert record['error']['type'] == second['errorKind'] == 'budget'
    assert second['failureScope'] == 'turn'
    assert first['remainingMs'] > second['remainingMs']
    assert first['budgetMs'] == second['budgetMs'] == 250


async def test_external_cancel_and_nested_timeout_are_not_budget_expiry():
    with pytest.raises(TimeoutError, match='内部超时'):
        async with turn_budget(2000):
            raise TimeoutError('内部超时')
    with pytest.raises(asyncio.CancelledError):
        async with turn_budget(2000):
            raise asyncio.CancelledError


async def test_background_work_and_confirmed_delivery_are_not_interrupted():
    async def check_background():
        assert current_budget() is None

    async with turn_budget(100) as budget:
        assert current_budget() is budget
        await asyncio.create_task(check_background())
        budget.before_delivery()
        assert current_budget() is None
        await asyncio.sleep(0.12)
        assert not budget.begin_review()
