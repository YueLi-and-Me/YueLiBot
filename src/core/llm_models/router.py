"""实现任务级模型候选路由、失败切换和提供者健康状态管理。

配置将提供者连接、具体模型和任务候选列表分层关联；``ModelRouter`` 按选择策略
执行候选调用，提供者连续失败时进入冷却并降低后续请求中的优先级。提供者内部
重试只在没有其他可尝试候选时启用，避免同一故障在两层反复等待。

每个实际发出请求的候选尝试各记一笔用量（``usage.UsageAttempt``）：流式路径在
``client.stream(...)`` 返回后立刻剥离 provider 交来的用量增量，非流式路径为每个
候选设置用量收集器；尝试收尾处按结局（正常、失败、被打断）落账一次。
"""

from __future__ import annotations

from contextlib import aclosing
from typing import Any, AsyncIterator, Awaitable, Callable, Dict, List, Sequence, Set, TypeVar

import asyncio
import json
import random
import re
import time

import httpx

from .connections import ModelConnectionPool
from .budget import TurnBudgetExpired, current_budget, retrieval_limit
from .openai import (
    LlmError,
    MissingToolCallError,
    OpenAiChatProvider,
    error_hint,
    resolve_base_url,
)
from .protocol import (
    ResponseValidator,
    ToolCallValidator,
    is_committing_chunk,
)
from .snapshot import (
    current_render_params,
    dump_exchange,
    record_attempt,
    record_internal_request,
    select_candidate,
)
from .timing import AttemptTiming, begin_attempt, end_attempt
from .usage import (
    AttemptOutcome,
    TokenUsage,
    UsageAttempt,
    UsageCollector,
    collect_usage,
    strip_usage,
)

from src.core.runtime.clock import now as current_time
from src.core.logging.logger import get_logger
from src.core.config.schema import Config, ModelCandidate, TaskRouting
from src.core.observe.events import current_stage_id, current_stream_id, current_turn_id, emit
from src.core.services.console.trace_console import render_model_call
from src.core.services.console.turn_panel import ModelCall, note_model_call
from src.plugin_system.attribution import current_plugin_origin

logger = get_logger(__name__)

T = TypeVar('T')

# 从模型标识里剥出厂商的模型族名。名字有三种前缀要跳过：渠道标签 `[Heavy]`、
# 路径式命名空间 `Qwen/`，以及紧跟族名的版本号。
_MODEL_FAMILY = re.compile(r'^(?:\[[^\]]*\])?(?:[^/]*/)?([A-Za-z]+)')


def _remaining(
    order: Sequence[ModelCandidate],
    index: int,
    blocked_scopes: set[tuple[str, str]],
    exhausted: Set[str],
) -> int:
    """统计当前候选之后还有几个真正会被尝试的候选。

    同族已被判定确定性失败（内容策略拒绝或工具调用交白卷）的候选会被跳过，
    计入「剩余」会让失败日志高估补救机会。

    :param order: 本轮候选顺序。
    :param index: 当前候选在 ``order`` 中的下标。
    :param blocked_scopes: 已被判定确定性失败的 ``(厂商, 模型族)`` 集合。
    :param exhausted: 本轮收到明确账户余额不足错误的厂商配置名称。
    :return: 下标之后未被同族跳过规则排除的候选数量。
    副作用：只读入参。
    """
    return sum(
        1
        for later in order[index + 1:]
        if later.provider not in exhausted and _policy_scope(later) not in blocked_scopes
    )


def _model_family(candidate: ModelCandidate) -> str:
    """取候选所属的模型族名，用于判断两个候选是否共享同一套内容策略。

    :param candidate: 待判定的模型候选。
    :return: 小写族名（如 ``gemini``、``claude``、``qwen``）；标识里取不出字母
        前缀时退回完整标识的小写形式，此时该候选只与自身同族。
    副作用：不访问网络，不修改候选。
    """
    text = candidate.identifier or candidate.name
    match = _MODEL_FAMILY.match(text)
    return match.group(1).casefold() if match else text.casefold()


def _policy_scope(candidate: ModelCandidate) -> tuple[str, str]:
    """返回同族跳过规则的最小安全作用域。

    同一模型族经不同厂商或网关提供时，内容策略与工具调用转换可能不同，不能因
    一个厂商的确定性失败就跳过另一个明确配置的兜底候选。因此作用域必须同时
    包含厂商与模型族。

    :param candidate: 待归类的模型候选。
    :return: 小写的 ``(厂商名, 模型族名)`` 二元组。
    副作用：无。
    """
    return candidate.provider.casefold(), _model_family(candidate)


class _ExchangeRecord:
    """聚合一次模型调用的产出，并在调用收尾时落一份分阶段记录。

    路由层是所有模型任务的唯一必经出口，聚合放在这里意味着新增一级 Agent
    （planner / replyer 拆分之后会有更多级）不需要各自记得补观测。

    :ivar task: 模型任务名，决定记录写进哪个子目录。
    """

    def __init__(self, task: str) -> None:
        """创建空记录并启动耗时计时。

        :param task: 模型任务名，决定记录写进哪个子目录。
        副作用：仅初始化进程内状态，启动单调时钟计时。
        """
        self.task = task
        self._started = time.monotonic()
        self.route: List[Dict[str, Any]] = []
        self._model = self._provider = ''
        self._text: list[str] = []
        self._reasoning: list[str] = []
        self._tool_calls: list[dict] = []
        self._chunks = 0
        self._first_token_ms: int | None = None
        self._error_type = ''
        self._error = ''
        self._usage: TokenUsage | None = None

    def select(self, model: str, provider: str) -> None:
        """记录本次实际选中的候选；候选切换时以最后一次为准。

        选定新候选时清空已累积的产出：失败候选可能已经吐出 reasoning 并流到调用
        方，不清空会让它的思考文本挂在下一个候选的模型名下，面板与落盘记录都会
        把两个模型的输出拼成一段。总耗时起点不重置，仍覆盖全部尝试。

        :param model: 选中的模型标识。
        :param provider: 选中的厂商名。
        副作用：覆盖候选记录并清空已累积的文本、推理、工具调用与用量。
        """
        self._first_token_ms = None
        self._model = model
        self._provider = provider
        self._text.clear()
        self._reasoning.clear()
        self._tool_calls.clear()
        self._chunks = 0
        self._usage = None

    def record_usage(self, usage: TokenUsage | None) -> None:
        """记下当前候选尝试收尾时的用量；候选切换后以最终候选为准。

        :param usage: 服务商返回并已标准化的用量；没返回时为 ``None``。
        副作用：覆盖已记录的用量。
        """
        self._usage = usage

    def first_token(self, elapsed_ms: int) -> None:
        """记录首字耗时；候选切换后以真正产出的那一次为准。

        :param elapsed_ms: 从调用开始到首个增量的毫秒数。
        副作用：覆盖已记录的首字耗时。
        """
        self._first_token_ms = elapsed_ms

    def observe(self, chunk: dict) -> None:
        """累计一条流式增量的可见文本与推理文本。

        :param chunk: 统一增量字典，可含 ``text``、``reasoning``、``tool_calls``。
        副作用：累计计数与文本缓冲。
        """
        self._chunks += 1
        text = chunk.get('text')
        if text:
            self._text.append(text)
        reasoning = chunk.get('reasoning')
        if reasoning:
            self._reasoning.append(reasoning)
        tool_calls = chunk.get('tool_calls')
        if tool_calls:
            self._tool_calls.extend(tool_calls)

    def fail(self, error_type: str, message: str) -> None:
        """记录本次调用最终失败的类型与消息。

        :param error_type: 统一错误类别（如 ``network``、``billing``）。
        :param message: 错误消息原文。
        副作用：覆盖已记录的失败信息。
        """
        self._error_type = error_type
        self._error = message

    def write(self, *, timings_only: bool = False) -> None:
        """落盘本次调用记录。

        观测失败不能影响对话：这里捕获写盘异常并只记一行警告。落盘属于旁路
        设施，磁盘满或权限不足时让正在进行的回复整个失败是更坏的结果；异常
        本身仍然完整保留在日志中，不做静默忽略。
        """
        try:
            path = dump_exchange(
                task=self.task,
                model=getattr(self, '_model', ''),
                provider=getattr(self, '_provider', ''),
                output_text=''.join(self._text),
                reasoning_text=''.join(self._reasoning),
                tool_calls=self._tool_calls or None,
                chunk_count=self._chunks,
                route=self.route,
                timings_only=timings_only,
                first_token_ms=self._first_token_ms,
                total_ms=int((time.monotonic() - self._started) * 1_000),
                error_type=self._error_type,
                error=self._error,
                usage=self._usage.as_dict() if self._usage is not None else None,
            )
        except OSError as exc:
            # 落盘失败不能连带丢掉面板：写不进磁盘时，终端上那份现场就是唯一
            # 还能看到「这一级做了什么」的地方。
            logger.warning('prompt_record_failed', task=self.task, error=str(exc))
            path = None
        if path is not None:
            emit('prompt_record', task=self.task, path=str(path))
        if timings_only:
            return
        # 同一份事实再交给控制台。活跃用户回合先收集、在轮末合并展示；视觉、
        # 摘要、日程、记忆等回合外调用没有轮末出口，完成后立即独立展示。
        # ``note_model_call`` 通过 ContextVar 判断归属并返回是否已被回合收集，
        # 保证一次响应只打印一次。
        call = ModelCall(
            task=self.task,
            model=getattr(self, '_model', ''),
            provider=getattr(self, '_provider', ''),
            first_token_ms=self._first_token_ms,
            total_ms=int((time.monotonic() - self._started) * 1_000),
            reasoning=''.join(self._reasoning),
            text=''.join(self._text),
            tool_calls=list(self._tool_calls),
            record_path=str(path) if path is not None else '',
            error=f'{self._error_type}：{self._error}' if self._error_type else '',
            error_kind=self._error_type,
            usage=self._usage,
        )
        if not note_model_call(call):
            render_model_call(call)


# 刚失败过的厂商在这段时间内排到候选队尾。
# 冷却期避免 sequential 策略在每轮请求中重复等待已失败的厂商；到期后自动恢复候选。
PROVIDER_COOLDOWN_MS = 60_000


class _Cooldown:
    """记录厂商最近一次失败时间，并在冷却期内降低其候选优先级。

    多个任务路由器共享同一实例，使一个厂商的失败状态在任务之间生效。
    """

    def __init__(self, cooldown_ms: int = PROVIDER_COOLDOWN_MS) -> None:
        """创建厂商健康状态表。

        :param cooldown_ms: 单次失败后的冷却时长，单位为毫秒，默认值为 60000。
        副作用：初始化空的失败时间映射，不访问网络。
        """
        self._cooldown_ms = cooldown_ms
        self._penalized_at: Dict[str, int] = {}

    def penalize(self, provider: str) -> None:
        """记录厂商当前时间的失败。

        :param provider: 厂商名称。
        副作用：覆盖该厂商最近失败时间。
        """
        self._penalized_at[provider] = current_time()

    def recover(self, provider: str) -> None:
        """清除厂商的失败惩罚。

        :param provider: 厂商名称。
        副作用：从失败时间映射移除该厂商；不存在时无操作。
        """
        self._penalized_at.pop(provider, None)

    def available(self, provider: str) -> bool:
        """判断厂商是否已过冷却期。

        :param provider: 厂商名称。
        :return: 未被惩罚或冷却已结束时返回 `True`。
        副作用：冷却结束时从映射中删除过期惩罚。
        """
        penalized_at = self._penalized_at.get(provider)
        if penalized_at is None:
            return True
        if current_time() - penalized_at >= self._cooldown_ms:
            del self._penalized_at[provider]
            return True
        return False

    def snapshot(self) -> Dict[str, int]:
        """生成厂商冷却状态的只读快照。

        :return: 冷却中厂商到剩余冷却毫秒数的映射；已恢复的厂商不会出现在结果中。

        副作用：
            读取当前系统时钟，不清理过期映射；状态清理由 ``available`` 负责。
        """
        now = current_time()
        return {
            provider: max(0, self._cooldown_ms - (now - at))
            for provider, at in self._penalized_at.items()
            if now - at < self._cooldown_ms
        }


class ProviderHealth(_Cooldown):
    """共享连接和账户健康状态。模型配额按厂商及实际模型标识跨任务独立冷却。"""

    def __init__(self, cooldown_ms: int = PROVIDER_COOLDOWN_MS) -> None:
        super().__init__(cooldown_ms)
        self.models = _Cooldown(cooldown_ms)


def _model_key(candidate: ModelCandidate) -> str:
    """同一个模型在不同任务里可以使用不同别名。"""
    return json.dumps([candidate.provider, candidate.identifier], ensure_ascii=False)


def _failure_scope(exc: Exception, timing: AttemptTiming) -> str:
    """区分连接、账户、单模型、任务超时与本次输入。只依据明确错误码跳过账户。"""
    row = timing.requests[-1] if timing.requests else {}
    kind = exc.kind if isinstance(exc, LlmError) else type(exc).__name__
    cause = exc.__cause__ or exc
    if kind in ('aborted', 'pool'):
        return 'request'
    if isinstance(exc, LlmError) and (exc.account_exhausted or exc.code.casefold() == 'invalid_api_key'):
        return 'account'
    if row.get('status') == 401:
        return 'account'
    if kind in ('blocked', 'toolcall'):
        return 'family'
    if kind in ('billing', 'quota', 'model', 'auth') or row.get('status') in (402, 403, 429):
        return 'model'
    stage = row.get('failedStage') or row.get('interruptedStage')
    if stage in ('dns', 'tcp', 'connect', 'tls') or isinstance(cause, httpx.ConnectTimeout):
        return 'provider'
    if kind == 'timeout' or isinstance(cause, (TimeoutError, httpx.TimeoutException)):
        return 'task'
    if kind == 'network' or isinstance(cause, (ConnectionError, httpx.TransportError)) or row.get('status', 0) >= 500:
        return 'provider'
    return 'request'


class ModelRouter:
    """管理一个任务的模型候选序列和流式/非流式切换。

    对外提供与 provider 兼容的 `stream` 方法；候选彼此平级，挑选策略与厂商
    健康状态共同决定当前轮次的实际尝试顺序。
    """

    def __init__(self, task: str, candidates: Sequence[ModelCandidate],
                 strategy: str = 'sequential',
                 health: ProviderHealth | None = None,
                 first_token_timeout_ms: int = 30_000,
                 slow_threshold_ms: int = 8_000,
                 pool: ModelConnectionPool | None = None) -> None:
        """创建一个任务级模型路由器。

        :param task: 任务名称。
        :param candidates: 按优先级排列的模型候选序列。
        :param strategy: `sequential`、`random` 或 `balance`，默认值为
            `sequential`；`balance` 在健康候选之间逐轮轮询。
        :param health: 可选共享厂商健康状态；为空时创建新实例。
        :param first_token_timeout_ms: 首个增量的任务级超时，默认值为 30000。
        :param slow_threshold_ms: 慢响应记录阈值，默认值为 8000；0 表示禁用。
        副作用：复制候选序列并初始化客户端缓存，不建立模型连接。
        """
        self.task = task
        self._pool = pool
        self._candidates = list(candidates)
        self._strategy = strategy
        self._health = health or ProviderHealth()
        # 各任务等待首字和完整决策的期限不同。单个模型超时不代表整个厂商不可用。
        self._timeouts = _Cooldown()
        self._first_token_timeout_ms = first_token_timeout_ms
        self._slow_threshold_ms = slow_threshold_ms
        # 每个任务独立计数；order() 在进入任何 await 前完成，当前事件循环中的
        # 并发请求不会读到同一个游标值。
        self._balance_cursor = 0
        self._clients: Dict[str, OpenAiChatProvider] = {}
        self._client_state = (self._candidates, self._clients)

    def apply_config(self, routing: TaskRouting) -> None:
        """更新后续调用使用的候选、策略与超时，不替换被业务服务持有的路由对象。

        :param routing: 已通过完整配置校验的任务路由。
        副作用：路由变化时清空客户端缓存；在途请求继续持有其原客户端与候选。
        """
        if (
            self._candidates == routing.candidates
            and self._strategy == routing.strategy
            and self._first_token_timeout_ms == routing.first_token_timeout_ms
            and self._slow_threshold_ms == routing.slow_threshold_ms
        ):
            return
        self._candidates = list(routing.candidates)
        self._timeouts = _Cooldown()
        self._strategy = routing.strategy
        self._first_token_timeout_ms = routing.first_token_timeout_ms
        self._slow_threshold_ms = routing.slow_threshold_ms
        self._balance_cursor = 0
        self._clients = {}
        self._client_state = (self._candidates, self._clients)

    @property
    def ready(self) -> bool:
        """判断当前任务是否至少配置一个模型候选。

        :return: 候选序列非空时返回 `True`。
        副作用：不修改路由状态。
        """
        return bool(self._candidates)

    @property
    def candidates(self) -> List[ModelCandidate]:
        """返回模型候选的浅复制列表。

        :return: 当前候选对象列表的副本。
        副作用：不修改内部候选序列。
        """
        return list(self._candidates)

    @property
    def model(self) -> str:
        """返回候选序列首项的模型标识，供日志和观察面板展示。

        :return: 首个候选的 ``identifier``；没有候选时返回空字符串。该值不代表当前轮次
            一定实际调用的模型，实际调用顺序由 ``order`` 决定。

        副作用：
            仅读取候选序列，不创建客户端或发起模型请求。
        """
        return self._candidates[0].identifier if self._candidates else ''

    def order(self) -> List[ModelCandidate]:
        """本轮的尝试顺序。

        冷却中的服务商排到最后而不是被丢弃；当所有候选都处于冷却期时仍保留完整候选
        集合，以便本轮可以继续尝试并记录实际故障。

        :return: 按配置策略排序、可用候选在前且冷却候选在后的新列表；没有候选时返回空列表。

        副作用：
            读取并可能清理已过期的厂商冷却记录；负载均衡策略会推进轮询游标，
            不修改候选配置。
        """
        if not self._candidates:
            return []
        ordered = list(self._candidates)
        if self._strategy == 'random':
            ordered = random.sample(ordered, len(ordered))
        ready: List[ModelCandidate] = []
        cooling: List[ModelCandidate] = []
        for candidate in ordered:
            if self._available(candidate):
                ready.append(candidate)
            else:
                cooling.append(candidate)
        if self._strategy == 'balance':
            # 只在健康候选中轮询，避免冷却候选占用轮次导致分配倾斜；所有候选都
            # 冷却时仍轮询完整集合，让失败诊断与自动恢复路径保持可达。
            pool = ready or cooling
            offset = self._balance_cursor % len(pool)
            self._balance_cursor += 1
            rotated = pool[offset:] + pool[:offset]
            return rotated + cooling if ready else rotated
        return ready + cooling

    def _available(self, candidate: ModelCandidate) -> bool:
        return (
            self._health.available(candidate.provider)
            and self._health.models.available(_model_key(candidate))
            and self._timeouts.available(candidate.name)
        )

    def _record_failure(
        self, exc: Exception, timing: AttemptTiming, order: List[ModelCandidate], index: int,
        blocked_scopes: Set[tuple[str, str]], exhausted: Set[str],
    ) -> None:
        """两种调用路径共享故障分类，仅更新对应范围的冷却和本次剩余顺序。

        已尝试的前缀始终不动。连接异常和慢响应先换健康线路，保留同线路其他模型
        作为后续候选。结构化格式不合格不连累厂商，确定性拒绝仅跳过本次同族。
        """
        candidate = order[index]
        scope = _failure_scope(exc, timing)
        timing.data['failureScope'] = scope
        if scope == 'family':
            blocked_scopes.add(_policy_scope(candidate))
        elif scope == 'model':
            self._health.models.penalize(_model_key(candidate))
        elif scope == 'task':
            self._timeouts.penalize(candidate.name)
        elif scope in ('provider', 'account'):
            self._health.penalize(candidate.provider)
            if scope == 'account':
                exhausted.add(candidate.provider)
        if scope in ('provider', 'task', 'model'):
            def priority(other: ModelCandidate) -> int:
                if not self._available(other):
                    return 2
                return int(scope != 'model' and other.provider == candidate.provider)

            order[index + 1:] = sorted(order[index + 1:], key=priority)

    def _record_success(self, candidate: ModelCandidate) -> None:
        self._timeouts.recover(candidate.name)
        self._health.models.recover(_model_key(candidate))
        self._health.recover(candidate.provider)

    def client(self, candidate: ModelCandidate) -> OpenAiChatProvider:
        """获取候选对应的 OpenAI 兼容客户端，并按候选名称缓存实例。

        :param candidate: 已校验的模型候选配置。

        :return: 与候选连接参数和模型标识绑定的 ``OpenAiChatProvider``。

        :raises ValueError: 候选 URL、鉴权方式或超时重试配置不合法时由 provider 构造函数抛出。

        副作用：
            首次访问某候选时创建并缓存客户端；不在此方法中建立网络连接。
        """
        # 缓存与候选作为同一份快照读取。旧请求在重载后才走到这里时，仍可构造旧
        # 客户端，但不能把同名旧模型写进新缓存，污染下一轮的模型选择。
        candidates, clients = self._client_state
        cacheable = candidate in candidates
        client = clients.get(candidate.name) if cacheable else None
        if client is None:
            client = OpenAiChatProvider(
                base_url=resolve_base_url(candidate.kind, candidate.base_url),
                api_key=candidate.api_key,
                model=candidate.identifier,
                auth_type=candidate.auth_type,
                auth_name=candidate.auth_name,
                extra_body=candidate.extra_body,
                api_format=candidate.api_format,
                require_tool_call=self.task == 'planner',
                reasoning_parse_mode=candidate.reasoning_parse_mode,
                headers=candidate.default_headers,
                query=candidate.default_query,
                timeout_ms=candidate.timeout_ms,
                max_retries=candidate.max_retries,
                retry_interval_ms=candidate.retry_interval_ms,
            )
            if cacheable:
                clients[candidate.name] = client
        return client

    def _no_candidate_error(self) -> LlmError:
        """构造当前任务没有可用模型时的标准错误。

        :return: 包含任务名称和配置修复位置的 :class:`LlmError`。
        副作用：不修改路由状态。
        """
        return LlmError(
            'model',
            f'{self.task} 任务没有可用模型',
            f'在 models.toml 的 model_tasks.{self.task}.model_list 里填至少一个模型',
        )

    async def stream(self, messages: List[dict], temperature: float = 0.85,
                     max_tokens: int | None = None,
                     signal: asyncio.Event | None = None,
                     response_format: Dict[str, str] | None = None,
                     tools: List[dict] | None = None,
                     require_text: bool = False,
                     response_validator: ResponseValidator | None = None,
                     tool_call_validator: ToolCallValidator | None = None,
                     ) -> AsyncIterator[dict]:
        """依次尝试候选模型，直到一个候选产生首个可用输出增量。

        一旦向调用方产生正文或工具调用就不再切换候选，避免同一请求重复输出；只产生
        过 reasoning 的候选失败仍可切换，推理增量不触发任何调用方副作用。首 token
        超时包含下层 provider 的内部重试时间。要求正文时，推理增量会暂存到首段正文
        到达；只有推理或明确拒绝图片输入的候选不会抢占本轮成功位置。

        :param messages: OpenAI 兼容消息列表。
        :param temperature: 采样温度，默认 ``0.85``。
        :param max_tokens: 可选最大输出 token 数。
        :param signal: 可选取消事件，传递给底层 provider。
        :param response_format: 可选响应格式配置。
        :param tools: 可选的工具声明列表，透传给候选 provider。
        :param require_text: 是否要求候选至少产生一段非空正文；视觉描述应启用。
        :param response_validator: 可选完整正文校验器。结构化请求会先缓冲候选的完整
            输出，校验失败时不向调用方吐出坏正文，而是继续尝试下一候选。
        :param tool_call_validator: 可选工具调用校验器，接收一次响应里全部已拼装的
            工具调用。提供后同样先缓冲完整输出：校验抛出 ``ValueError`` 时按
            ``toolcall`` 错误切换下一候选，不向调用方吐出交白卷的工具调用。

        :yield: 底层 provider 返回的增量字典，顺序与实际模型流一致。

        :raises LlmError: 所有候选均失败、首 token 超时、模型响应异常或调用被中断。
        :raises asyncio.CancelledError: 调用方取消异步生成器时传播。

        副作用：
            记录内部请求、候选选择、失败尝试和慢响应观测；更新共享厂商健康状态，
            可能为候选创建缓存客户端并发起网络请求。

        性能：
            候选排序和健康判断与候选数量线性相关；模型请求耗时占主要成本。
        """
        record_internal_request(
            task=self.task,
            stage=current_stage_id(),
            turn_id=current_turn_id(),
            stream_id=current_stream_id(),
            messages=messages,
            temperature=temperature,
            max_tokens=max_tokens,
            response_format=response_format,
            render_params=current_render_params(),
        )
        # 分阶段调用记录的聚合状态。写在这里而不是各调用点，是因为路由层是所有
        # 模型任务的唯一必经出口：planner、replyer、表达选择、情景分析共用它，
        # 在这里落盘才能保证新增一级 Agent 时不必再记得补一次观测。
        exchange = _ExchangeRecord(task=self.task)
        try:
            candidates = self._stream_candidates(
                messages=messages,
                temperature=temperature,
                max_tokens=max_tokens,
                signal=signal,
                response_format=response_format,
                response_validator=response_validator,
                tool_call_validator=tool_call_validator,
                tools=tools,
                require_text=require_text,
                exchange=exchange,
            )
            # 上层会在动作头完整、图片截止或用户中断时提前关闭路由流；这里必须
            # 同步把关闭信号传给候选循环，不能等异步生成器被 GC 回收。
            async with aclosing(candidates) as candidate_stream:
                async for chunk in candidate_stream:
                    exchange.observe(chunk)
                    yield chunk
        except asyncio.CancelledError:
            budget = current_budget()
            if budget is not None and budget.timer.expired():
                exchange.fail('budget', '实时对话回合超时')
            elif (window := retrieval_limit()) is not None and window[0].expired():
                exchange.fail('retrieval', '实时辅助检索超时')
            else:
                exchange.fail('aborted', '任务已取消')
            raise
        except TurnBudgetExpired:
            exchange.fail('budget', '实时对话回合超时')
            raise
        except LlmError as exc:
            exchange.fail(exc.kind, str(exc))
            raise
        finally:
            exchange.write()

    async def _stream_candidates(self,
                                 *,
                                 messages: List[dict],
                                 temperature: float,
                                 max_tokens: int | None,
                                 signal: asyncio.Event | None,
                                 response_format: Dict[str, str] | None,
                                 response_validator: ResponseValidator | None,
                                 tool_call_validator: ToolCallValidator | None,
                                 tools: List[dict] | None,
                                 require_text: bool,
                                 exchange: '_ExchangeRecord',
                                 ) -> AsyncIterator[dict]:
        """按候选顺序实际发起请求，产生增量并在切换候选时更新记录状态。

        与 ``stream`` 拆开只为让收尾落盘有一个唯一出口：候选循环里有多处
        ``return`` 与 ``raise``，把 ``finally`` 放在这一层会随候选切换重复触发。

        :param exchange: 本次调用的记录聚合器；候选选定时回填模型与服务商。
        :yield: 底层 provider 返回的增量字典。
        :raises LlmError: 与 ``stream`` 相同。
        """
        order = self.order()
        # 同一任务可以同时配置文字和视觉候选。含图请求的每次尝试都必须能看图，
        # 否则切换厂商时可能把图片交给纯文字接口，连带触发整个厂商的冷却。
        if self.task in ('planner', 'replyer') and any(
            block.get('type') == 'image_url'
            for message in messages if isinstance(message.get('content'), list)
            for block in message['content']
        ):
            order = [candidate for candidate in order if candidate.visual]
            if not order:
                raise LlmError('model', f'{self.task} 的含图请求没有可用的视觉候选')
        if not order:
            raise self._no_candidate_error()

        last_error: LlmError | None = None
        # 同厂商同族已被判定为确定性失败的模型族：内容策略拒绝（blocked）或
        # 工具调用交白卷（toolcall）。
        #
        # - 现象：一次摘要请求连续切换 gemini-3.7-flash 与 gemini-3.6-flash，两次
        #   都以 blocked 失败，候选耗尽；同族相邻的 gemini 候选经同一网关做
        #   function calling 时同样接连交白卷（参数整段丢失）。
        # - 原因：输入侧内容分类器按模型族部署，同族不同版本共用同一套判定，
        #   同一段提示词在其中一个上被判 PROHIBITED_CONTENT，在另一个上必然同判；
        #   交白卷则是模型族与网关转换层的组合故障，同族同网关重发必然同样丢参数。
        # - 后果：不跳过则每个同族候选都要承担一次完整请求的延迟与费用，而候选
        #   列表整族同厂时，切换等于没有备份。
        blocked_scopes: set[tuple[str, str]] = set()
        exhausted: Set[str] = set()
        tried = 0
        for index, candidate in enumerate(order):
            if candidate.provider in exhausted:
                continue
            family = _model_family(candidate)
            scope = _policy_scope(candidate)
            if scope in blocked_scopes:
                logger.warning(
                    'model_skip_blocked_family',
                    task=self.task,
                    skipped_model=candidate.name,
                    skipped_provider=candidate.provider,
                    family=family,
                    reason='同族模型已出现确定性失败（内容策略拒绝或工具调用交白卷），重试必然同样失败',
                )
                continue
            # 是否已把不可重放的输出交给调用方。判据只认正文与工具调用：
            # reasoning 只进观测面板，此时切换候选不会造成重复台词或重复副作用。
            tried += 1
            yielded = False
            # 本次尝试的用量账在发起请求前创建，收尾统一在 finally 里落一次。结局
            # 默认记为被打断：调用方提前关流（GeneratorExit）与任务取消都不经过下面
            # 的 except 分支，只有正常返回与错误分支会改写它。
            attempt: UsageAttempt | None = None
            budget = current_budget()
            if budget is not None:
                budget.check()
            timing = AttemptTiming(candidate.name, candidate.provider, self._pool, candidate)
            if budget is not None:
                timing.data.update(budgetMs=budget.limit_ms, remainingMs=budget.remaining_ms())
            window = retrieval_limit()
            if window is not None:
                timing.data['retrievalMs'] = window[1]
            timing.has_alternative = _remaining(order, index, blocked_scopes, exhausted) > 0
            previous = begin_attempt(timing)
            exchange.route.append(timing.data)
            outcome: AttemptOutcome = 'interrupted'
            try:
                client = self.client(candidate)
                select_candidate(
                    model=candidate.name,
                    provider=candidate.provider,
                    kind=candidate.kind,
                )
                exchange.select(candidate.name, candidate.provider)
                options: Dict[str, Any] = {}
                if response_format is not None:
                    options['response_format'] = response_format
                if tools:
                    options['tools'] = tools
                effective_temperature = (
                    candidate.temperature
                    if candidate.temperature is not None
                    else temperature
                )
                effective_max_tokens = (
                    candidate.max_tokens
                    if candidate.max_tokens is not None
                    else max_tokens
                )
                attempt = UsageAttempt(self.task, candidate, current_plugin_origin())
                # 用量增量必须在首字判定、require_text 与结构化校验缓冲之前剥离，
                # 原因见 strip_usage 的说明。
                chunks = strip_usage(
                    client.stream(
                        messages,
                        effective_temperature,
                        effective_max_tokens,
                        signal,
                        **options,
                    ),
                    attempt,
                )
                # 候选切换、首字超时和上层提前结束都会离开本块；aclosing 保证
                # 当前 provider 的 HTTP 流在继续尝试或返回前已经释放。
                async with aclosing(chunks) as candidate_stream:
                    iterator = candidate_stream.__aiter__()
                    started = time.monotonic()
                    initial_chunks: list[dict] = []
                    initial_reasoning = ''
                    should_validate = (
                        response_format is not None
                        or response_validator is not None
                        or tool_call_validator is not None
                    )
                    try:
                        # 任务级首字窗口包含下层内部重试。视觉描述要求真正的正文，
                        # 不能让 reasoning 增量或空流被当作候选成功而阻断故障切换。
                        async with asyncio.timeout(self._first_token_timeout_ms / 1_000):
                            while True:
                                first_chunk = await anext(iterator)
                                initial_chunks.append(first_chunk)
                                reasoning = first_chunk.get('reasoning')
                                if reasoning:
                                    initial_reasoning += str(reasoning)
                                text = first_chunk.get('text')
                                if not require_text or (isinstance(text, str) and text):
                                    break
                    except StopAsyncIteration:
                        if tools and tool_call_validator is not None:
                            raise MissingToolCallError()
                        if not require_text and not should_validate:
                            # 非文本任务或兼容接口可能合法地返回空流，维持既有语义；
                            # 只有调用方显式要求正文时才把空流作为候选失败。
                            self._record_success(candidate)
                            outcome = 'ok'
                            return
                        raise LlmError(
                            'format' if should_validate else 'model',
                            '结构化输出为空' if should_validate else '模型流已结束，但没有返回正文',
                            initial_reasoning[-400:],
                        )
                    except TimeoutError as exc:
                        raise LlmError(
                            'timeout',
                            f'等待首字超过 {self._first_token_timeout_ms} 毫秒',
                        ) from exc

                    if require_text and 'unsupported image' in initial_reasoning.casefold():
                        raise LlmError(
                            'model',
                            '当前候选拒绝图片输入：Unsupported Image',
                            initial_reasoning[-400:],
                        )

                    elapsed_ms = int((time.monotonic() - started) * 1_000)
                    timing.data['firstTokenMs'] = elapsed_ms
                    exchange.first_token(elapsed_ms)
                    if self._slow_threshold_ms and elapsed_ms >= self._slow_threshold_ms:
                        emit(
                            'llm_slow',
                            task=self.task,
                            model=candidate.name,
                            provider=candidate.provider,
                            elapsedMs=elapsed_ms,
                        )
                    if should_validate:
                        # 一次性子任务本来就会聚合完整正文。这里在路由层先缓冲，才能
                        # 在任何内容交给调用方之前发现坏 JSON，并安全切到下一个候选。
                        buffered_chunks = list(initial_chunks)
                        # Planner 收到推理后仍需等完整工具调用。给决策留出第二个首字窗口，
                        # 总时长从请求开始算，持续推理或卡住的参数流都不能无限延期。
                        decision_stream = self.task == 'planner' and tools and tool_call_validator is not None
                        budget_ms = 2 * self._first_token_timeout_ms
                        remaining = budget_ms / 1_000 - (time.monotonic() - started)
                        deadline = asyncio.timeout(remaining if decision_stream else None)
                        try:
                            async with deadline:
                                async for chunk in iterator:
                                    buffered_chunks.append(chunk)
                        except TimeoutError as exc:
                            if not deadline.expired():
                                raise
                            raise LlmError(
                                'timeout', f'已有首个增量，但等待完整决策超过 {budget_ms} 毫秒',
                            ) from exc
                        text = ''.join(
                            str(chunk['text'])
                            for chunk in buffered_chunks
                            if isinstance(chunk.get('text'), str)
                        )
                        try:
                            if response_format == {'type': 'json_object'}:
                                payload = json.loads(text.strip())
                                if not isinstance(payload, dict):
                                    raise ValueError('结构化输出必须是 JSON 对象')
                            if response_validator is not None:
                                response_validator(text)
                            if tool_call_validator is not None:
                                # 工具调用在流末尾一次性产出，缓冲后逐片交给校验器，
                                # 才能在任何增量交给调用方之前发现交白卷。
                                # 先读完整条流，允许模型先给出文字再调用工具。
                                # 纯正文不能算成功，也不能交给上层或触发任何副作用。
                                if tools and not any(part.get('tool_calls') for part in buffered_chunks):
                                    raise MissingToolCallError()
                                for chunk in buffered_chunks:
                                    calls = chunk.get('tool_calls')
                                    if calls:
                                        try:
                                            tool_call_validator(calls)
                                        except ValueError as exc:
                                            raise LlmError(
                                                'toolcall',
                                                f'工具调用不合协议：{exc}',
                                            ) from exc
                        except (json.JSONDecodeError, ValueError) as exc:
                            raise LlmError(
                                'format',
                                f'结构化输出校验失败：{exc}',
                            ) from exc
                        # 缓冲路径在交给调用方之前已经读完整条流并通过校验，请求本身已正常结束：
                        # - 现象：决策读到工具调用、记忆抽取读到结果后就关流，此后路由层不再
                        #   被推进，结局停在默认的「被打断」，生产上决策调用全部记成中断；
                        # - 原因：关流发生在逐块交付期间，走不到循环末尾的正常返回；
                        # - 后果：「未返回用量」只统计正常结束的调用，误记为中断会把这类服务商
                        #   不返回用量的情况整片遮住，因此结局在交付前就定为正常。
                        outcome = 'ok'
                        for chunk in buffered_chunks:
                            if is_committing_chunk(chunk):
                                yielded = True
                            yield chunk
                    else:
                        for initial_chunk in initial_chunks:
                            if is_committing_chunk(initial_chunk):
                                yielded = True
                            yield initial_chunk
                        async for chunk in iterator:
                            if is_committing_chunk(chunk):
                                yielded = True
                            yield chunk
                    self._record_success(candidate)
                    outcome = 'ok'
                    return
            except LlmError as exc:
                timing.data['errorKind'] = exc.kind
                # 结构化校验失败的候选已经生成完整段输出，服务商照样计费，用量照记、
                # 结局为失败；用户打断单独记为被打断。
                outcome = 'interrupted' if exc.kind == 'aborted' else 'failed'
                # 终止事件以错误结束时 provider 把已结算的用量挂在异常上，见 openai.py。
                if attempt is not None and exc.usage is not None:
                    attempt.observe(exc.usage)
                # 用户主动打断不属于服务商故障，不记录为失败，也不切换到其它候选。
                if exc.kind != 'aborted':
                    record_attempt(
                        model=candidate.name,
                        provider=candidate.provider,
                        error_kind=exc.kind,
                        message=str(exc),
                    )
                if yielded or exc.kind == 'aborted':
                    raise
                last_error = exc
                self._record_failure(exc, timing, order, index, blocked_scopes, exhausted)
                logger.warning(
                    'model_switch',
                    failureScope=timing.data['failureScope'],
                    task=self.task,
                    failed_model=candidate.name,
                    failed_provider=candidate.provider,
                    errorKind=exc.kind,
                    hint=error_hint(exc.kind),
                    reason=str(exc),
                    remaining=_remaining(order, index, blocked_scopes, exhausted),
                )
            except Exception:
                outcome = 'failed'
                raise
            finally:
                if budget is not None and budget.timer.expired():
                    timing.data.update(errorKind='budget', failureScope='turn')
                elif window is not None and window[0].expired():
                    timing.data.update(errorKind='retrieval', failureScope='request')
                timing.finish(outcome)
                end_attempt(previous)
                if attempt is not None:
                    exchange.record_usage(attempt.usage)
                    attempt.settle(outcome)

        logger.error('model_all_failed', task=self.task, tried=tried)
        raise last_error if last_error else self._no_candidate_error()

    async def run(self, call: Callable[[ModelCandidate], Awaitable[T]]) -> T:
        """执行非流式任务，并按候选顺序返回第一个成功结果。

        :param call: 接收一个模型候选并异步返回任务结果的回调；回调异常触发下一候选。

        :return: 第一个成功候选产生的任务结果，类型由回调返回值决定。

        :raises LlmError: 未配置候选时抛出标准模型错误。
        :raises Exception: 所有候选均失败时重新抛出最后一次异常。

        副作用：
            记录内部请求和每次候选尝试，更新共享健康状态，并可能发起多次模型请求。
            每个候选尝试各落一笔用量：回调经 ``report_usage`` 上报过的按 token 计量，
            没上报的（如语音合成）只计次数与耗时。
        """
        record_internal_request(
            task=self.task,
            stage=current_stage_id(),
            turn_id=current_turn_id(),
            stream_id=current_stream_id(),
            messages=[],
            temperature=None,
            max_tokens=None,
            response_format=None,
            render_params=None,
        )
        exchange = _ExchangeRecord(self.task)
        try:
            return await self._run_candidates(call, exchange)
        except asyncio.CancelledError:
            budget = current_budget()
            if budget is not None and budget.timer.expired():
                exchange.fail('budget', '实时对话回合超时')
            elif (window := retrieval_limit()) is not None and window[0].expired():
                exchange.fail('retrieval', '实时辅助检索超时')
            else:
                exchange.fail('aborted', '任务已取消')
            raise
        except TurnBudgetExpired:
            exchange.fail('budget', '实时对话回合超时')
            raise
        except Exception as exc:
            exchange.fail(exc.kind if isinstance(exc, LlmError) else type(exc).__name__, '')
            raise
        finally:
            exchange.write(timings_only=True)

    async def _run_candidates(
        self, call: Callable[[ModelCandidate], Awaitable[T]], exchange: _ExchangeRecord,
    ) -> T:
        """按当前顺序尝试非流式候选，沿用流式路径的计时与故障作用域。"""
        order = self.order()
        if not order:
            raise self._no_candidate_error()

        last_error: Exception | None = None
        # 与流式路径同一条纪律：blocked 是确定性失败，同族候选不必再试。
        blocked_scopes: set[tuple[str, str]] = set()
        exhausted: Set[str] = set()
        tried = 0
        for index, candidate in enumerate(order):
            if candidate.provider in exhausted:
                continue
            family = _model_family(candidate)
            scope = _policy_scope(candidate)
            if scope in blocked_scopes:
                logger.warning(
                    'model_skip_blocked_family',
                    task=self.task,
                    skipped_model=candidate.name,
                    skipped_provider=candidate.provider,
                    family=family,
                    reason='同族模型已出现确定性失败（内容策略拒绝或工具调用交白卷），重试必然同样失败',
                )
                continue
            tried += 1
            attempt = UsageAttempt(self.task, candidate, current_plugin_origin())
            # 结局默认记为被打断：任务取消不经过 except Exception 分支。
            budget = current_budget()
            if budget is not None:
                budget.check()
            timing = AttemptTiming(candidate.name, candidate.provider, self._pool, candidate)
            if budget is not None:
                timing.data.update(budgetMs=budget.limit_ms, remainingMs=budget.remaining_ms())
            window = retrieval_limit()
            if window is not None:
                timing.data['retrievalMs'] = window[1]
            timing.has_alternative = _remaining(order, index, blocked_scopes, exhausted) > 0
            previous = begin_attempt(timing)
            exchange.route.append(timing.data)
            outcome: AttemptOutcome = 'interrupted'
            collector: UsageCollector | None = None
            try:
                select_candidate(
                    model=candidate.name,
                    provider=candidate.provider,
                    kind=candidate.kind,
                )
                exchange.select(candidate.name, candidate.provider)
                with collect_usage() as collector:
                    result = await call(candidate)
                self._record_success(candidate)
                outcome = 'ok'
                return result
            except TurnBudgetExpired:
                raise
            except Exception as exc:
                outcome = 'failed'
                last_error = exc
                # 非流式路径接的是任意异常，不只是 LlmError：豆包语音这类私有协议
                # 直接抛 RuntimeError，取 .kind 会在错误处理中触发属性异常，
                # 掩盖真正的失败原因。
                error_kind = exc.kind if isinstance(exc, LlmError) else type(exc).__name__
                timing.data['errorKind'] = error_kind
                if error_kind == 'aborted':
                    outcome = 'interrupted'
                    raise
                record_attempt(
                    model=candidate.name,
                    provider=candidate.provider,
                    error_kind=error_kind,
                    message=str(exc),
                )
                self._record_failure(exc, timing, order, index, blocked_scopes, exhausted)
                logger.warning(
                    'model_switch',
                    failureScope=timing.data['failureScope'],
                    task=self.task,
                    failed_model=candidate.name,
                    failed_provider=candidate.provider,
                    errorKind=error_kind,
                    hint=error_hint(error_kind),
                    reason=str(exc),
                    remaining=_remaining(order, index, blocked_scopes, exhausted),
                )
            finally:
                if budget is not None and budget.timer.expired():
                    timing.data.update(errorKind='budget', failureScope='turn')
                elif window is not None and window[0].expired():
                    timing.data.update(errorKind='retrieval', failureScope='request')
                timing.finish(outcome)
                end_attempt(previous)
                if collector is not None and collector.usage is not None:
                    attempt.observe(collector.usage)
                attempt.settle(outcome, metered=collector is not None and collector.metered)

        logger.error('model_all_failed', task=self.task, tried=tried)
        assert last_error is not None   # order 非空，循环至少跑过一次
        raise last_error

    def inspect(self) -> Dict[str, Any]:
        """生成不包含密钥的任务路由只读快照。

        :return: 包含任务名、选择策略、候选模型摘要和冷却状态的可序列化字典。

        副作用：
            仅读取路由和健康状态，不修改候选、客户端或认证信息。
        """
        return {
            'task': self.task,
            'strategy': self._strategy,
            'candidates': [
                {'model': c.name, 'provider': c.provider, 'identifier': c.identifier}
                for c in self._candidates
            ],
            'coolingDown': self._health.snapshot(),
            'modelTimeouts': self._timeouts.snapshot(),
        }


class ModelRouters:
    """为各类模型任务构造路由器，并共享一份厂商健康状态。"""

    def __init__(self, config: Any) -> None:
        """按任务构造全部模型路由，决策与表达各占一个独立槽。

        :param config: 含 `routing` 属性的配置对象。
        副作用：为每个任务各创建一个 `ModelRouter`，共享同一份 `ProviderHealth`，不发起模型请求。
        :raises AttributeError: 配置缺少路由字段时传播属性错误。
        """
        self.pool = ModelConnectionPool()
        self.health = ProviderHealth()
        routing = config.routing
        self.chat = self._build('chat', routing.chat)
        self.proactive = self._build('proactive', routing.proactive)
        self.summary = self._build('summary', routing.summary)
        self.schedule = self._build('schedule', routing.schedule)
        self.vision = self._build('vision', routing.vision)
        self.video = self._build('video', routing.video)
        self.expression = self._build('expression', routing.expression)
        self.planner = self._build('planner', routing.planner)
        self.replyer = self._build('replyer', routing.replyer)
        self.scene = self._build('scene', routing.scene)
        self.memory = self._build('memory', routing.memory)
        self.tts = self._build('tts', routing.tts)
        self.embedding = self._build('embedding', routing.embedding)
        self.multimodal_embedding = self._build('multimodal_embedding', routing.multimodal_embedding)
        self.rerank = self._build('rerank', routing.rerank)
        self._routers: Dict[str, ModelRouter] = {
            'chat': self.chat,
            'proactive': self.proactive,
            'summary': self.summary,
            'schedule': self.schedule,
            'vision': self.vision,
            'video': self.video,
            'expression': self.expression,
            'planner': self.planner,
            'replyer': self.replyer,
            'scene': self.scene,
            'memory': self.memory,
            'tts': self.tts,
            'embedding': self.embedding,
            'multimodal_embedding': self.multimodal_embedding,
            'rerank': self.rerank,
        }

    def _build(self, task: str, routing: Any) -> ModelRouter:
        """把单个配置路由转换为 `ModelRouter`。

        :param task: 任务名称。
        :param routing: 含 candidates、strategy 和超时字段的配置对象。
        :return: 使用共享健康状态的新路由器。
        副作用：不建立模型连接。
        """
        return ModelRouter(
            task,
            routing.candidates,
            routing.strategy,
            self.health,
            routing.first_token_timeout_ms,
            routing.slow_threshold_ms,
            self.pool,
        )

    async def aclose(self) -> None:
        """由运行时在各模型使用者退出后释放连接。"""
        await self.pool.aclose()

    def apply_config(self, config: Config) -> None:
        """热更新文字任务路由；媒体、向量和重排任务仍由各自的启动装配管理。

        :param config: 完整校验后的运行时配置。
        副作用：文字任务后续请求使用新候选和连接参数，保留路由对象及在途请求。
        """
        changed = False
        for router, routing in (
            (self.chat, config.routing.chat),
            (self.proactive, config.routing.proactive),
            (self.summary, config.routing.summary),
            (self.schedule, config.routing.schedule),
            (self.expression, config.routing.expression),
            (self.planner, config.routing.planner),
            (self.replyer, config.routing.replyer),
            (self.scene, config.routing.scene),
            (self.memory, config.routing.memory),
        ):
            changed = changed or router.candidates != list(routing.candidates)
            router.apply_config(routing)
        if changed:
            self.pool.retire()

    def all_candidates(self) -> List[ModelCandidate]:
        """返回全部任务路由里出现过的候选，同名模型只取第一次出现的那条。

        :return: 去重后的候选列表，供用量统计取当前单价。
        副作用：只读取路由配置。
        """
        seen: Dict[str, ModelCandidate] = {}
        for router in self._routers.values():
            for candidate in router.candidates:
                seen.setdefault(candidate.name, candidate)
        return list(seen.values())

    def inspect(self) -> Dict[str, Any]:
        """生成所有任务路由的只读观测快照。

        :return: 任务名称到各路由 `inspect()` 结果的字典。
        副作用：只读取路由状态，不修改候选或健康记录。
        """
        return {
            task: self.for_task(task).inspect()
            for task in self._routers
        }

    def for_task(self, task: str) -> ModelRouter:
        """按封闭任务名取得对应模型路由。

        :param task: chat、proactive、summary、schedule、vision、video、expression、tts
                或 embedding。
        :return: 对应的任务级模型路由。
        :raises ValueError: 任务名不在已声明的任务集合中。
        副作用：只读取路由映射，不创建客户端或发起模型请求。
        """
        try:
            return self._routers[task]
        except KeyError as exc:
            raise ValueError(f'未知模型任务：{task}') from exc


def create_routers(config: Any) -> ModelRouters:
    """从完整应用配置构造各模型任务路由器。

    :param config: 提供 ``routing`` 及各任务候选配置的配置对象。

    :return: 共享厂商健康状态的 ``ModelRouters`` 实例。

    :raises AttributeError: 配置缺少路由字段。
    :raises ValueError: 任一任务候选或路由参数校验失败。
    """
    return ModelRouters(config)
