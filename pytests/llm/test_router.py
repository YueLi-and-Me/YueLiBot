"""模型轮询回归：某个厂商挂了要能自动换下一条连接。

覆盖三件事：
  · 失败切换：主力抛错就换备用，用户这一轮照样有回复；
  · 熔断降序：刚失败过的厂商在冷却期内排到最后，不用每轮都先撞一次；
  · 不可重放：已经吐字之后不许换模型，否则同一句话会被说两遍；
  · 推理不算吐字：只产生过 reasoning 的候选失败仍要切换，备用候选不能被白白跳过；
  · 交白卷换候选：工具调用参数整段缺失按 toolcall 切换下一候选，同厂商同族
    本轮直接跳过，且不给厂商记冷却。
"""

from __future__ import annotations

from typing import Any, AsyncIterator, List
from unittest import mock

import asyncio
import json
import pytest

from src.core.agent.conversation import _structural_tool_call_fault
from src.core.config.schema import Config, ModelCandidate
from src.core.llm_models.openai import LlmError
from src.core.llm_models.router import ModelRouter, ModelRouters, ProviderHealth
from src.core.services.console.turn_panel import ModelCall


def _candidate(name: str, provider: str) -> ModelCandidate:
    return ModelCandidate(
        name=name, provider=provider, kind='openai',
        base_url=f'https://{provider}.example.com/v1', api_key=f'sk-{provider}',
        identifier=f'{name}-model',
    )


def test_hot_reload_keeps_router_reference_and_replaces_same_name_client() -> None:
    """服务持有的路由不变；同名模型改连接后不复用旧客户端，在途旧候选不污染新缓存。"""
    old = _candidate('main', 'old-provider')
    initial = Config()
    initial.routing.chat.candidates = [old]
    routers = ModelRouters(initial)
    held_router = routers.chat
    old_client = held_router.client(old)
    new = _candidate('main', 'new-provider')
    fresh = initial.model_copy(deep=True)
    fresh.routing.chat.candidates = [new]

    routers.apply_config(fresh)
    new_client = held_router.client(new)

    assert routers.chat is held_router
    assert held_router.candidates == [new]
    assert new_client is not old_client
    assert held_router.client(old) is not new_client
    assert held_router.client(new) is new_client


def test_unrelated_hot_reload_preserves_model_client_cache() -> None:
    config = Config()
    candidate = _candidate('main', 'provider')
    config.routing.chat.candidates = [candidate]
    routers = ModelRouters(config)
    client = routers.chat.client(candidate)
    fresh = config.model_copy(deep=True)
    fresh.personality.reply_style = '改用简短回复'

    routers.apply_config(fresh)

    assert routers.chat.client(candidate) is client


class _FakeClient:
    """替掉真实 HTTP 客户端：要么按脚本吐字，要么按脚本抛错。"""

    def __init__(self, chunks: List[str] | None = None, error: LlmError | None = None) -> None:
        self.model = 'fake'
        self._chunks = chunks or []
        self._error = error
        self.calls = 0

    async def stream(self, messages, temperature=0.85, max_tokens=None,
                     signal=None, **_options: Any) -> AsyncIterator[dict]:
        self.calls += 1
        for chunk in self._chunks:
            yield {'text': chunk}
        if self._error:
            raise self._error


class _ClosingClient(_FakeClient):
    """首片后持续等待，并记录上层是否立即关闭了当前候选流。"""

    def __init__(self) -> None:
        super().__init__()
        self.closed = asyncio.Event()

    async def stream(
        self,
        messages,
        temperature=0.85,
        max_tokens=None,
        signal=None,
    ) -> AsyncIterator[dict]:
        self.calls += 1
        try:
            yield {'text': '第一片'}
            await asyncio.Event().wait()
        finally:
            self.closed.set()


class _ReasoningClient(_FakeClient):
    """先返回推理，可选地再返回正文或抛错，用于正文门槛与切换门槛回归。"""

    def __init__(self, reasoning: str, text: str = '',
                 error: LlmError | None = None) -> None:
        super().__init__(error=error)
        self._reasoning = reasoning
        self._text = text

    async def stream(
        self,
        messages,
        temperature=0.85,
        max_tokens=None,
        signal=None,
        **_options: Any,
    ) -> AsyncIterator[dict]:
        self.calls += 1
        yield {'reasoning': self._reasoning}
        if self._text:
            yield {'text': self._text}
        if self._error:
            raise self._error


def _router_with(clients: dict[str, _FakeClient], strategy: str = 'sequential',
                 health: ProviderHealth | None = None) -> ModelRouter:
    """构造一个把 client() 换成假客户端的路由器。"""
    candidates = [_candidate(name, f'厂商{name}') for name in clients]
    router = ModelRouter('chat', candidates, strategy, health)
    router.client = lambda candidate: clients[candidate.name]   # type: ignore[method-assign]
    return router


@pytest.mark.parametrize('task', ['planner', 'replyer'])
async def test_image_blocks_require_visual_candidates(task: str) -> None:
    plain = _candidate('文字', 'A')
    vision = _candidate('视觉', 'B').model_copy(update={'visual': True})
    router = ModelRouter(task, [plain, vision], 'sequential')
    clients = {candidate.name: _FakeClient([candidate.name]) for candidate in (plain, vision)}
    picture = {'type': 'image_url', 'image_url': {'url': 'data:image/jpeg;base64,AA=='}}
    with mock.patch.object(router, 'client', side_effect=lambda candidate: clients[candidate.name]):
        for content, expected in (([picture], '视觉'), ('你好', '文字')):
            output = [chunk['text'] async for chunk in router.stream([{'role': 'user', 'content': content}])]
            assert output == [expected]
    assert clients['文字'].calls == clients['视觉'].calls == 1


class _ToolCallClient(_FakeClient):
    """按脚本在流末产出一条工具调用增量的假客户端。"""

    def __init__(self, calls: List[dict]) -> None:
        super().__init__()
        self._tool_calls = calls

    async def stream(self, messages, temperature=0.85, max_tokens=None,
                     signal=None, **_options: Any) -> AsyncIterator[dict]:
        self.calls += 1
        yield {'tool_calls': self._tool_calls}


# reply 动作的真实必填字段，与 tool_schema 的动作声明保持一致。
_REPLY_REQUIRED = ['mind', 'reasons', 'target', 'length', 'reference']
_REPLY_ARGS = (
    '{"mind": "测试想法", "target": 101, "reasons": ["directly_addressed"], "length": "brief", '
    '"reference": "对方在叫她，回应这条消息"}'
)


def _structural_validator(required_by_tool: dict[str, List[str]]):
    """把会话层的交白卷判据绑定到一份必填字段映射，模拟真实调用点的闭包。"""
    def validate(calls: List[dict]) -> None:
        _structural_tool_call_fault(calls, required_by_tool)
    return validate


async def _collect_tool_calls(router: ModelRouter, validator) -> List[dict]:
    seen: List[dict] = []
    async for chunk in router.stream(
        [{'role': 'user', 'content': '在吗'}],
        tool_call_validator=validator,
    ):
        seen.extend(chunk.get('tool_calls') or [])
    return seen


async def _collect(router: ModelRouter, *, require_text: bool = False) -> str:
    text = ''
    async for chunk in router.stream(
        [{'role': 'user', 'content': '在吗'}],
        require_text=require_text,
    ):
        text += chunk.get('text', '')
    return text


async def test_switches_to_backup_when_primary_fails() -> None:
    clients = {
        '主力': _FakeClient(error=LlmError('quota', '额度用完了')),
        '备用': _FakeClient(chunks=['我在']),
    }
    router = _router_with(clients)

    assert await _collect(router) == '我在'
    assert clients['主力'].calls == 1
    assert clients['备用'].calls == 1


async def test_blocked_family_does_not_skip_another_provider() -> None:
    """同族模型由不同厂商提供时，后者仍是有效的内容策略兜底。"""
    primary = _candidate('主力', '厂商甲')
    primary.identifier = 'gemini-3.7-flash'
    backup = _candidate('备用', '厂商乙')
    backup.identifier = 'gemini-3.6-flash'
    clients = {
        '主力': _FakeClient(error=LlmError('blocked', '内容策略拒绝')),
        '备用': _FakeClient(chunks=['另一厂商可用']),
    }
    router = ModelRouter('chat', [primary, backup], 'sequential')
    router.client = lambda candidate: clients[candidate.name]  # type: ignore[method-assign]

    assert await _collect(router) == '另一厂商可用'
    assert clients['主力'].calls == 1
    assert clients['备用'].calls == 1


async def test_structured_output_switches_when_primary_returns_invalid_json() -> None:
    """JSON mode 的坏正文不得抢占成功位置，备用模型应接管本次调用。"""

    clients = {
        '主力': _FakeClient(chunks=['{"meaning":"群里，"出"表示出征"}']),
        '备用': _FakeClient(chunks=['{"meaning":"群里，“出”表示出征"}']),
    }
    router = _router_with(clients)
    text = ''

    async for chunk in router.stream(
        [{'role': 'user', 'content': '解释“出”'}],
        response_format={'type': 'json_object'},
    ):
        text += chunk.get('text', '')

    assert json.loads(text) == {'meaning': '群里，“出”表示出征'}
    assert clients['主力'].calls == 1
    assert clients['备用'].calls == 1


async def test_structured_output_switches_when_primary_returns_empty_stream() -> None:
    """普通任务可接受的空流不能被结构化任务当成合法 JSON。"""

    clients = {
        '主力': _FakeClient(),
        '备用': _FakeClient(chunks=['{"meaning":"备用结果"}']),
    }
    router = _router_with(clients)
    text = ''

    async for chunk in router.stream(
        [{'role': 'user', 'content': '解释黑话'}],
        response_format={'type': 'json_object'},
    ):
        text += chunk.get('text', '')

    assert json.loads(text) == {'meaning': '备用结果'}
    assert clients['主力'].calls == 1
    assert clients['备用'].calls == 1


async def test_structured_output_switches_when_primary_breaks_business_schema() -> None:
    """语法合法但字段互斥失败时，也必须在正文交付前切到备用候选。"""

    def validate_meaning(raw: str) -> None:
        payload = json.loads(raw)
        if set(payload) != {'meaning'}:
            raise ValueError('结果必须且只能包含 meaning 字段')

    clients = {
        '主力': _FakeClient(chunks=['{"meaning":"信息不足","insufficient":true}']),
        '备用': _FakeClient(chunks=['{"meaning":"群内含义"}']),
    }
    router = _router_with(clients)
    text = ''

    async for chunk in router.stream(
        [{'role': 'user', 'content': '解释黑话'}],
        response_format={'type': 'json_object'},
        response_validator=validate_meaning,
    ):
        text += chunk.get('text', '')

    assert json.loads(text) == {'meaning': '群内含义'}
    assert clients['主力'].calls == 1
    assert clients['备用'].calls == 1


async def test_required_text_switches_when_primary_returns_no_chunks() -> None:
    """视觉任务要求正文时，零增量响应必须继续尝试备用候选。"""
    clients = {
        '主力': _FakeClient(),
        '备用': _FakeClient(chunks=['我在']),
    }
    router = _router_with(clients)

    assert await _collect(router, require_text=True) == '我在'
    assert clients['主力'].calls == 1
    assert clients['备用'].calls == 1


async def test_required_text_switches_after_reasoning_only_candidate() -> None:
    """图片描述不能把只有思考、没有最终正文的响应当作成功。"""
    clients = {
        '主力': _ReasoningClient('还在分析图片'),
        '备用': _FakeClient(chunks=['一只白猫']),
    }
    router = _router_with(clients)

    assert await _collect(router, require_text=True) == '一只白猫'
    assert clients['主力'].calls == 1
    assert clients['备用'].calls == 1


async def test_required_text_rejects_unsupported_image_reasoning() -> None:
    """模型明确报告 Unsupported Image 时，不能缓存它编出的模糊占位描述。"""
    clients = {
        '主力': _ReasoningClient('Unsupported Image：我是纯文本模型', '内容不清晰。'),
        '备用': _FakeClient(chunks=['一只白猫']),
    }
    router = _router_with(clients)

    assert await _collect(router, require_text=True) == '一只白猫'
    assert clients['主力'].calls == 1
    assert clients['备用'].calls == 1


async def test_all_candidates_failing_raises_the_last_error() -> None:
    clients = {
        '主力': _FakeClient(error=LlmError('quota', '额度用完了')),
        '备用': _FakeClient(error=LlmError('auth', 'Key 不对')),
    }
    router = _router_with(clients)

    with pytest.raises(LlmError) as excinfo:
        await _collect(router)

    assert 'Key 不对' in str(excinfo.value)


async def test_no_candidate_reports_where_to_fix_it() -> None:
    router = ModelRouter('chat', [], 'sequential')

    with pytest.raises(LlmError) as excinfo:
        await _collect(router)

    assert 'model_tasks.chat' in excinfo.value.detail


async def test_content_already_sent_is_never_replayed() -> None:
    """已经输出部分内容后不得切换模型继续拼接同一回复。"""
    clients = {
        '主力': _FakeClient(chunks=['你好'], error=LlmError('network', '中途断了')),
        '备用': _FakeClient(chunks=['我在']),
    }
    router = _router_with(clients)

    with pytest.raises(LlmError):
        await _collect(router)

    assert clients['备用'].calls == 0, '已经开口了就不能换人重说一遍'


async def test_reasoning_only_output_still_switches_to_backup() -> None:
    """只吐过推理就断流的候选没有对外副作用，备用候选必须接手。

    真实故障形态：候选在 2.9 秒返回一段思考后连续 30 秒无字节，provider 读超时转成
    network 错误。推理增量不触发调用方的任何解析与副作用，此时切换候选不会
    造成重复台词。
    """
    clients = {
        '主力': _ReasoningClient('先想想', error=LlmError('network', '请求超时（30.0s）')),
        '备用': _FakeClient(chunks=['我在']),
    }
    router = _router_with(clients)

    assert await _collect(router) == '我在'
    assert clients['主力'].calls == 1
    assert clients['备用'].calls == 1


async def test_switched_candidate_record_drops_the_failed_reasoning() -> None:
    """失败候选的思考已经流给调用方，不能挂到接手候选的模型名下。"""
    clients = {
        '主力': _ReasoningClient('主力的思考', error=LlmError('network', '中途断了')),
        '备用': _ReasoningClient('备用的思考', text='我在'),
    }
    router = _router_with(clients)
    calls: List[ModelCall] = []

    with mock.patch(
        'src.core.llm_models.router.note_model_call',
        side_effect=lambda call: calls.append(call) or True,
    ):
        assert await _collect(router) == '我在'

    assert len(calls) == 1
    assert calls[0].reasoning == '备用的思考'
    assert calls[0].text == '我在'


async def test_closing_router_stream_closes_selected_client_immediately() -> None:
    """上层提前结束消费时，路由器必须同步关闭仍挂着的候选 HTTP 流。"""
    client = _ClosingClient()
    router = _router_with({'主力': client})
    stream = router.stream([{'role': 'user', 'content': '在吗'}])

    assert await anext(stream) == {'text': '第一片'}
    await stream.aclose()

    assert client.closed.is_set()


async def test_user_interrupt_is_not_blamed_on_the_provider() -> None:
    clients = {
        '主力': _FakeClient(error=LlmError('aborted', '生成已中断')),
        '备用': _FakeClient(chunks=['我在']),
    }
    health = ProviderHealth()
    router = _router_with(clients, health=health)

    with pytest.raises(LlmError):
        await _collect(router)

    assert clients['备用'].calls == 0, '用户打断不该触发换模型'
    assert health.available('厂商主力') is True, '用户打断不该记到厂商头上'


async def test_failed_provider_goes_last_until_cooldown_expires() -> None:
    """第一次失败之后，下一轮直接从备用开始，不用再白等一次超时。"""
    clients = {
        '主力': _FakeClient(error=LlmError('network', '连不上')),
        '备用': _FakeClient(chunks=['我在']),
    }
    router = _router_with(clients)

    await _collect(router)
    assert clients['主力'].calls == 1

    await _collect(router)
    assert clients['主力'].calls == 1, '冷却期内不该再撞挂掉的主力'
    assert clients['备用'].calls == 2


async def test_timeout_only_demotes_one_candidate_in_one_task() -> None:
    health = ProviderHealth()
    main = _candidate('决策', '共用')
    second = _candidate('备用', '其他')
    planner = ModelRouter('planner', [main, second], health=health)
    replyer = ModelRouter('replyer', [main, second], health=health)
    clients = {'决策': _FakeClient(error=LlmError('timeout', '首字超时')), '备用': _FakeClient(['成功'])}
    with mock.patch.object(planner, 'client', side_effect=lambda candidate: clients[candidate.name]):
        await _collect(planner)
    assert planner.order() == [second, main]
    assert replyer.order() == [main, second]
    assert set(planner.inspect()['modelTimeouts']) == {'决策'}
    assert health.available('共用')


def test_cooldown_expiry_returns_the_provider_to_the_front() -> None:
    health = ProviderHealth(cooldown_ms=0)
    health.penalize('厂商主力')

    # 冷却时长为 0，下一次查询就该恢复——不需要额外的探测请求
    assert health.available('厂商主力') is True
    assert health.snapshot() == {}


def test_everything_cooling_down_still_gets_tried() -> None:
    """所有模型请求失败时必须记录完整错误并进入冷却，不能静默等待冷却结束。"""
    health = ProviderHealth()
    candidates = [_candidate('主力', '厂商A'), _candidate('备用', '厂商B')]
    router = ModelRouter('chat', candidates, 'sequential', health)
    health.penalize('厂商A')
    health.penalize('厂商B')

    assert len(router.order()) == 2


def test_random_strategy_keeps_every_candidate() -> None:
    """随机只改顺序，不能漏掉任何一条候选——漏了就等于少一层保险。"""
    candidates = [_candidate(f'模型{i}', f'厂商{i}') for i in range(4)]
    router = ModelRouter('chat', candidates, 'random')

    for _ in range(20):
        assert {c.name for c in router.order()} == {c.name for c in candidates}


def test_balance_strategy_rotates_healthy_candidates() -> None:
    """负载均衡应逐轮更换首选模型，同时保留完整故障切换顺序。"""
    candidates = [_candidate(f'模型{i}', f'厂商{i}') for i in range(3)]
    router = ModelRouter('chat', candidates, 'balance')

    assert [[candidate.name for candidate in router.order()] for _ in range(4)] == [
        ['模型0', '模型1', '模型2'],
        ['模型1', '模型2', '模型0'],
        ['模型2', '模型0', '模型1'],
        ['模型0', '模型1', '模型2'],
    ]


def test_balance_strategy_skips_cooling_candidate_until_failover() -> None:
    """冷却模型不能占用首选轮次，但仍要留在末尾供最终故障切换。"""
    health = ProviderHealth()
    candidates = [_candidate(f'模型{i}', f'厂商{i}') for i in range(3)]
    router = ModelRouter('chat', candidates, 'balance', health)
    health.penalize('厂商1')

    assert [[candidate.name for candidate in router.order()] for _ in range(2)] == [
        ['模型0', '模型2', '模型1'],
        ['模型2', '模型0', '模型1'],
    ]


def test_health_is_shared_so_one_task_warns_the_others() -> None:
    """对话发现某厂商挂了，视觉不用再撞一次同一堵墙。"""
    health = ProviderHealth()
    chat = ModelRouter('chat', [_candidate('chat', '共用厂商')], 'sequential', health)
    vision = ModelRouter('vision', [_candidate('vision', '共用厂商')], 'sequential', health)

    health.penalize('共用厂商')

    assert health.available('共用厂商') is False
    # 比较冷却中的厂商集合而不是剩余毫秒数：snapshot() 每次调用都现取时钟算余量，
    # 两次 inspect() 之间只要走过 1 毫秒，余量就差 1，全等比较会在机器繁忙时偶发失败。
    # 本用例要证明的是「两个任务看到同一个厂商在冷却」，与余量的精确值无关。
    assert set(chat.inspect()['coolingDown']) == set(vision.inspect()['coolingDown'])
    assert '共用厂商' in chat.inspect()['coolingDown']


def test_model_routers_exposes_all_declared_tasks() -> None:
    routers = ModelRouters(Config())
    expected = {
        'chat', 'planner', 'replyer', 'scene', 'memory', 'proactive', 'summary', 'schedule',
        'vision', 'video', 'expression', 'tts', 'embedding', 'multimodal_embedding', 'rerank',
    }

    assert set(routers.inspect()) == expected
    for task in expected:
        assert routers.for_task(task).task == task


def test_model_routers_rejects_unknown_task_explicitly() -> None:
    routers = ModelRouters(Config())

    with pytest.raises(ValueError, match='未知模型任务：unknown'):
        routers.for_task('unknown')


async def test_run_rotates_for_non_streaming_tasks() -> None:
    """TTS / embedding 走的是 run()，同样要能换厂商。"""
    tried: list[str] = []

    async def call(candidate: ModelCandidate) -> str:
        tried.append(candidate.name)
        if candidate.name == '主力':
            raise RuntimeError('厂商 500')
        return '合成好了'

    router = ModelRouter('tts', [_candidate('主力', '厂商A'), _candidate('备用', '厂商B')])

    assert await router.run(call) == '合成好了'
    assert tried == ['主力', '备用']


async def test_run_format_error_does_not_cool_down_provider() -> None:
    """format 错误（如向量维度不符）每次调用都会复现，不应使同一厂商的候选进入冷却期。"""
    health = ProviderHealth()

    async def call(candidate: ModelCandidate) -> str:
        raise LlmError('format', '向量维度错误')

    router = ModelRouter('embedding', [_candidate('向量', '厂商A')], health=health)

    with pytest.raises(LlmError):
        await router.run(call)
    assert health.available('厂商A') is True


def test_inspect_never_leaks_keys() -> None:
    router = ModelRouter('chat', [_candidate('chat', '厂商A')], 'sequential')

    assert 'sk-厂商A' not in repr(router.inspect())


async def test_background_stream_prints_complete_model_call(monkeypatch) -> None:
    """没有用户回合承载时，路由收尾应把正文与推理交给独立控制台出口。"""
    import src.core.llm_models.router as router_module
    from src.core.services.console.turn_panel import take_steps

    take_steps()
    rendered = []
    monkeypatch.setattr(router_module, 'render_model_call', rendered.append)
    router = _router_with({'主力': _ReasoningClient('完整推理', '完整正文')})

    assert await _collect(router, require_text=True) == '完整正文'
    assert len(rendered) == 1
    assert rendered[0].reasoning == '完整推理'
    assert rendered[0].text == '完整正文'


async def test_turn_stream_is_not_printed_twice(monkeypatch) -> None:
    """用户回合已接住调用时不走独立出口，正文只在轮末面板展示一次。"""
    import src.core.llm_models.router as router_module
    from src.core.services.console.turn_panel import begin_turn, take_steps

    rendered = []
    monkeypatch.setattr(router_module, 'render_model_call', rendered.append)
    begin_turn()
    router = _router_with({'主力': _ReasoningClient('回合推理', '回合正文')})

    assert await _collect(router, require_text=True) == '回合正文'
    calls = take_steps()
    assert rendered == []
    assert len(calls) == 1
    assert calls[0].reasoning == '回合推理'
    assert calls[0].text == '回合正文'


async def test_prompt_record_written_per_call(tmp_path) -> None:
    """每次模型调用都落一份分阶段记录，成功也落。

    多级 Agent 下同一回合有多次调用，控制台只看得到最后一条可见产物；记录按
    任务分目录，是「哪一级收到什么、答了什么」的唯一可回溯来源。
    """
    from src.core.llm_models import snapshot

    snapshot.configure_exchanges(tmp_path, 5)
    try:
        clients = {'主力': _FakeClient(chunks=['我', '在'])}
        router = _router_with(clients)

        assert await _collect(router) == '我在'

        files = list((tmp_path / 'chat').glob('*.json'))
        assert len(files) == 1
        record = json.loads(files[0].read_text(encoding='utf-8'))
        assert record['task'] == 'chat'
        assert record['response']['text'] == '我在'
        assert record['response']['chunks'] == 2
        assert record['request']['messages'] == [{'role': 'user', 'content': '在吗'}]
        assert record['error'] is None
        assert record['timing']['totalMs'] >= 0
    finally:
        snapshot.configure_exchanges(None)


async def test_prompt_record_written_on_failure(tmp_path) -> None:
    """全部候选失败时同样落记录，并带上失败类型——否则最该查的那次反而没有。"""
    from src.core.llm_models import snapshot

    snapshot.configure_exchanges(tmp_path, 5)
    try:
        clients = {'主力': _FakeClient(error=LlmError('quota', '额度用完了'))}
        router = _router_with(clients)

        with pytest.raises(LlmError):
            await _collect(router)

        files = list((tmp_path / 'chat').glob('*.json'))
        assert len(files) == 1
        record = json.loads(files[0].read_text(encoding='utf-8'))
        assert record['error'] == {'type': 'quota', 'message': '额度用完了'}
        assert record['response']['text'] == ''
    finally:
        snapshot.configure_exchanges(None)


async def test_prompt_records_pruned_per_task(tmp_path) -> None:
    """保留份数按任务目录各自计数，超出的从最旧删起。"""
    from src.core.llm_models import snapshot

    snapshot.configure_exchanges(tmp_path, 2)
    try:
        for _ in range(4):
            router = _router_with({'主力': _FakeClient(chunks=['嗯'])})
            assert await _collect(router) == '嗯'

        assert len(list((tmp_path / 'chat').glob('*.json'))) == 2
    finally:
        snapshot.configure_exchanges(None)


async def test_blank_tool_call_switches_to_backup_candidate() -> None:
    """工具调用交白卷（必填字段整段缺失）必须切到下一候选，且不给厂商记冷却。"""
    health = ProviderHealth()
    clients = {
        '主力': _ToolCallClient([{'id': 'call_1', 'name': 'reply', 'arguments': '{}'}]),
        '备用': _ToolCallClient([{'id': 'call_2', 'name': 'reply', 'arguments': _REPLY_ARGS}]),
    }
    router = _router_with(clients, health=health)

    seen = await _collect_tool_calls(
        router, _structural_validator({'reply': _REPLY_REQUIRED}),
    )

    assert [call['id'] for call in seen] == ['call_2']
    assert clients['主力'].calls == 1
    assert clients['备用'].calls == 1
    # 交白卷是模型与网关的组合故障，不该让同厂商其它模型和任务跟着进冷却。
    assert health.available('厂商主力') is True


async def test_blank_tool_call_skips_same_family_same_provider() -> None:
    """同厂商同族的后续候选本轮直接跳过：交白卷在它身上必然重演。"""
    primary = _candidate('主力', '厂商甲')
    primary.identifier = 'gemini-3.6-flash'
    sibling = _candidate('姊妹', '厂商甲')
    sibling.identifier = 'gemini-3.7-flash'
    backup = _candidate('备用', '厂商乙')
    backup.identifier = 'qwen3.8-flash'
    clients = {
        '主力': _ToolCallClient([{'id': 'call_1', 'name': 'reply', 'arguments': '{}'}]),
        '姊妹': _ToolCallClient([{'id': 'call_2', 'name': 'reply', 'arguments': _REPLY_ARGS}]),
        '备用': _ToolCallClient([{'id': 'call_3', 'name': 'reply', 'arguments': _REPLY_ARGS}]),
    }
    router = ModelRouter('planner', [primary, sibling, backup], 'sequential')
    router.client = lambda candidate: clients[candidate.name]  # type: ignore[method-assign]

    seen = await _collect_tool_calls(
        router, _structural_validator({'reply': _REPLY_REQUIRED}),
    )

    assert [call['id'] for call in seen] == ['call_3']
    assert clients['主力'].calls == 1
    assert clients['姊妹'].calls == 0, '同厂商同族候选必须在本轮被跳过'
    assert clients['备用'].calls == 1


async def test_blank_tool_call_still_tries_same_family_from_another_provider() -> None:
    """跳过规则的作用域是「同厂商同族」：另一厂商的同族模型仍是有效兜底。"""
    primary = _candidate('主力', '厂商甲')
    primary.identifier = 'gemini-3.6-flash'
    backup = _candidate('备用', '厂商乙')
    backup.identifier = 'gemini-3.7-flash'
    clients = {
        '主力': _ToolCallClient([{'id': 'call_1', 'name': 'reply', 'arguments': '{}'}]),
        '备用': _ToolCallClient([{'id': 'call_2', 'name': 'reply', 'arguments': _REPLY_ARGS}]),
    }
    router = ModelRouter('planner', [primary, backup], 'sequential')
    router.client = lambda candidate: clients[candidate.name]  # type: ignore[method-assign]

    seen = await _collect_tool_calls(
        router, _structural_validator({'reply': _REPLY_REQUIRED}),
    )

    assert [call['id'] for call in seen] == ['call_2']
    assert clients['主力'].calls == 1
    assert clients['备用'].calls == 1


async def test_valid_and_parameterless_tool_calls_pass_validation() -> None:
    """校验通过时不影响正常产出；没有必填字段的工具带空参数不算交白卷。"""
    clients = {
        '主力': _ToolCallClient([
            {'id': 'call_1', 'name': 'ping', 'arguments': '{}'},
            {'id': 'call_2', 'name': 'reply', 'arguments': _REPLY_ARGS},
        ]),
        '备用': _ToolCallClient([{'id': 'call_3', 'name': 'reply', 'arguments': _REPLY_ARGS}]),
    }
    router = _router_with(clients)

    seen = await _collect_tool_calls(
        router,
        _structural_validator({'ping': [], 'reply': _REPLY_REQUIRED}),
    )

    assert [call['id'] for call in seen] == ['call_1', 'call_2']
    assert clients['主力'].calls == 1
    assert clients['备用'].calls == 0, '校验通过不该触发候选切换'


async def test_all_candidates_blank_raises_toolcall_error() -> None:
    """所有候选都交白卷时按 toolcall 错误抛出，调用层据此归 provider_error。"""
    clients = {
        '主力': _ToolCallClient([{'id': 'call_1', 'name': 'reply', 'arguments': '{}'}]),
        '备用': _ToolCallClient([{'id': 'call_2', 'name': 'reply', 'arguments': '{}'}]),
    }
    router = _router_with(clients)

    with pytest.raises(LlmError) as excinfo:
        await _collect_tool_calls(
            router, _structural_validator({'reply': _REPLY_REQUIRED}),
        )

    assert excinfo.value.kind == 'toolcall'


@pytest.mark.parametrize('invalid', [['{"action":"brief"}'], ['直接说了台词'], []])
async def test_missing_calls_do_not_commit_planner_output(invalid: List[str]) -> None:
    """纯文本和空流都不能绕过工具校验，更不能让错误台词先流到上层。"""
    clients = {
        '主力': _FakeClient(invalid),
        '备用': _ToolCallClient([{'name': 'reply', 'arguments': _REPLY_ARGS}]),
    }
    router = _router_with(clients)
    chunks = [part async for part in router.stream(
        [{'role': 'user', 'content': '在吗'}],
        tools=[{'type': 'function', 'function': {'name': 'reply'}}],
        tool_call_validator=_structural_validator({'reply': _REPLY_REQUIRED}),
    )]
    assert [part['tool_calls'][0]['name'] for part in chunks] == ['reply']
    assert clients['主力'].calls == clients['备用'].calls == 1


async def test_planner_deadline_closes_stalled_tool_stream_after_reasoning() -> None:
    """有推理却迟迟没有完整决策时停止等待，不把半截内容交给调用方。"""
    closed = asyncio.Event()

    class Stalled(_FakeClient):
        async def stream(self, *args: Any, **kwargs: Any) -> AsyncIterator[dict]:
            try:
                yield {'reasoning': '开始判断'}
                await asyncio.Event().wait()
            finally:
                closed.set()

    calls = [{'name': 'reply', 'arguments': _REPLY_ARGS}]
    clients = {'卡住': Stalled(), '正常': _ToolCallClient(calls)}
    router = ModelRouter('planner', [_candidate(k, k) for k in clients], first_token_timeout_ms=50)
    router.client = lambda candidate: clients[candidate.name]  # type: ignore[method-assign]
    async with asyncio.timeout(2):
        chunks = [chunk async for chunk in router.stream(
            [], tools=[{'type': 'function'}],
            tool_call_validator=_structural_validator({'reply': _REPLY_REQUIRED}),
        )]
    assert closed.is_set()
    assert chunks == [{'tool_calls': calls}]


@pytest.mark.parametrize('stream', [False, True])
@pytest.mark.parametrize(('kind', 'winner', 'shared_first'), [
    ('timeout', 'gamma', 'alpha'), ('network', 'gamma', 'gamma'),
    ('billing', 'beta', 'beta'), ('quota', 'beta', 'beta'),
    ('format', 'beta', 'alpha'), ('blocked', 'beta', 'alpha'),
])
async def test_switch_scope_across_tasks(stream: bool, kind: str, winner: str, shared_first: str) -> None:
    """本轮重排和跨任务冷却相互独立，不能因一个模型慢就冷却整个厂商。"""
    health = ProviderHealth()
    items = [_candidate('alpha', 'A'), _candidate('beta', 'A'), _candidate('gamma', 'B')]
    router = ModelRouter('planner', items, health=health)
    other = ModelRouter('replyer', items, health=health)
    error = LlmError(kind, '测试故障')

    async def call(candidate: ModelCandidate) -> str:
        if candidate.name == 'alpha':
            raise error
        return candidate.name

    if stream:
        clients = {c.name: _FakeClient([c.name]) for c in items}
        clients['alpha'] = _FakeClient(error=error)
        with mock.patch.object(router, 'client', side_effect=lambda c: clients[c.name]):
            assert [chunk async for chunk in router.stream([])] == [{'text': winner}]
    else:
        assert await router.run(call) == winner
    assert other.order()[0].name == shared_first


async def test_non_stream_abort_stops_without_cooldown() -> None:
    calls: List[str] = []

    async def call(candidate: ModelCandidate) -> str:
        calls.append(candidate.name)
        raise LlmError('aborted', '主动取消')

    router = ModelRouter('embedding', [_candidate('alpha', 'A'), _candidate('beta', 'B')])
    with pytest.raises(LlmError, match='主动取消'):
        await router.run(call)
    assert calls == ['alpha']
    assert router.order()[0].name == 'alpha'
