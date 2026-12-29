"""实现 OpenAI 兼容协议的异步流式对话客户端。

方舟、DeepSeek、Qwen、月之暗面、智谱、Ollama、OpenAI 本身都提供
`POST {baseUrl}/chat/completions`，一个实现即可覆盖全部厂商。

客户端负责鉴权参数组装、SSE 增量解析、HTTP 200 诊断正文识别、思考字段/标签
分流和请求级重试；在已经向上游产生正文或工具调用后不重放请求，以避免重复输出
和副作用，仅产生过 reasoning 的失败仍可重试。

服务商在流末尾返回的用量经 ``usage.normalize_usage`` 标准化后，作为一个
``{'usage': TokenUsage}`` 增量在流结束时产出，由路由层收走，调用方看不到它。
"""

from __future__ import annotations

from contextlib import aclosing
from typing import Any, AsyncIterator, Dict, List, Literal
from urllib.parse import urlencode

import asyncio
import json
import re

import httpx

from .protocol import ResponseValidator, is_committing_chunk
from .snapshot import current_candidate, record_provider_request
from .connections import model_client
from .timing import current_attempt, has_alternative
from .usage import TokenUsage, normalize_usage

from src.core.logging.logger import get_logger

logger = get_logger(__name__)

ReasoningParseMode = Literal['field', 'tag', 'none']


class LlmError(Exception):
    """表示模型请求失败及其可供路由层判断的错误类别。

    :ivar kind: 错误类别，例如 `auth`、`billing`、`quota`、`network`、`timeout`
        、`format`、`toolcall` 或 `aborted`。
    :ivar detail: 可选的原始错误详情，默认值为空字符串。
    :ivar usage: 服务商在终止事件里已经结算、随本错误一起交给路由层的用量；
        没有时为 ``None``。
    """

    def __init__(self, kind: str, message: str, detail: str = '', *, code: str = '') -> None:
        """创建带分类和原始详情的模型错误。

        :param kind: 供重试和候选切换判断的错误类别。
        :param message: 面向日志或用户的错误消息。
        :param detail: 可选的服务端原始响应片段，默认值为空字符串。
        :param code: 厂商原始错误码，区分账户余额与单个模型的配额限制。
        副作用：初始化异常属性，不执行网络操作。
        """
        super().__init__(message)
        self.kind = kind   # auth | billing | quota | model | network | timeout | blocked | format | toolcall | aborted | unknown
        self.detail = detail
        self.code = code
        self.usage: TokenUsage | None = None

    @property
    def account_exhausted(self) -> bool:
        """仅明确的账户级拒绝可以跳过同账户其他模型，限流和单模型免费额度仍独立。"""
        return self.code.casefold() == 'insufficient_user_quota'


class MissingToolCallError(LlmError):
    """模型未返回任何动作。先换候选，候选耗尽后由会话层纠错。"""

    def __init__(self) -> None:
        # 单次漏调并不意味着同一厂商的其他模型也不支持工具调用。
        super().__init__('format', '工具调用模式下模型未返回任何工具调用')


async def _next_or_abort(
    stream: AsyncIterator[Dict[str, Any]],
    signal: asyncio.Event | None,
) -> Dict[str, Any]:
    """等待下一个请求增量或取消信号，取消时先收掉读取任务。

    单次读取涵盖连接建立、错误正文和 SSE 行等待；取消读取任务后，
    内层 ``aclosing`` 与 HTTP 上下文会按原有顺序关闭响应。

    :param stream: provider 的流式增量迭代器。
    :param signal: 取消信号；``None`` 表示不监听取消。
    :return: 下一个流式增量字典。
    :raises LlmError: 信号已置位时抛 ``aborted``；流结束由迭代器自行抛出。
    副作用：创建并回收两个任务；取消时中断读取任务。
    """
    if signal is None:
        return await anext(stream)
    if signal.is_set():
        raise LlmError('aborted', '生成已中断')

    read_task = asyncio.create_task(anext(stream))
    cancel_task = asyncio.create_task(signal.wait())
    try:
        done, _ = await asyncio.wait(
            {read_task, cancel_task},
            return_when=asyncio.FIRST_COMPLETED,
        )
        # 同一轮同时完成时优先取消，避免把作废回合的增量交给上层。
        if cancel_task in done or signal.is_set():
            raise LlmError('aborted', '生成已中断')
        chunk = await read_task
        if signal.is_set():
            raise LlmError('aborted', '生成已中断')
        return chunk
    finally:
        if not read_task.done():
            read_task.cancel()
        if not cancel_task.done():
            cancel_task.cancel()
        await asyncio.gather(read_task, cancel_task, return_exceptions=True)


# 错误类别到「这意味着什么、通常该动哪里」的说明。
#
# 类别本身（auth / quota / …）是给路由层判断要不要重试用的，对人没有信息量：
# 看到 quota 还是得去猜是余额、免费额度还是限流。这张表把类别翻成一句能直接
# 照着做的话，日志与失败面板共用同一份措辞，避免两处各写一套说法。
LLM_ERROR_HINTS: dict[str, str] = {
    'auth': '鉴权没过：API Key 无效或过期，也可能是这个 Key 没有该模型的权限',
    'billing': '账户余额不足或免费额度用尽：请检查余额与仅用免费额度设置，或移除对应候选模型',
    'quota': '额度或频率受限：余额不足、免费额度用尽，或撞上服务商限流',
    'model': '模型不可用：模型名在该服务商不存在，或渠道没开通',
    'network': '网络不通：连不上服务商，先看代理和 base_url',
    'timeout': '请求超时，请检查连接、模型响应时间和任务等待窗口',
    'blocked': '内容被拦截：服务商的安全策略拒了这次请求',
    'format': '输出不合格：返回内容不符合本任务要求的格式（结构化输出、向量维度或类型）',
    'toolcall': '工具调用交白卷：服务商只返回了函数名，参数整段丢失',
    'aborted': '调用被主动中断',
    'unknown': '未归类的失败，看底层错误原文',
}


def error_hint(kind: str) -> str:
    """把错误类别翻成一句可照做的说明。

    :param kind: ``LlmError.kind``。
    :return: 对应说明；未知类别回退到 ``unknown`` 那条，不返回空串——失败面板上
        留一行空白比标注「未归类」更难理解。
    """
    return LLM_ERROR_HINTS.get(kind, LLM_ERROR_HINTS['unknown'])


_PRESETS: dict[str, dict[str, Any]] = {
    'ark': {'base_url': 'https://ark.cn-beijing.volces.com/api/v3', 'default_model': None},
    'deepseek': {'base_url': 'https://api.deepseek.com/v1', 'default_model': 'deepseek-chat'},
    'dashscope': {'base_url': 'https://dashscope.aliyuncs.com/compatible-mode/v1', 'default_model': 'qwen-plus'},
    'moonshot': {'base_url': 'https://api.moonshot.cn/v1', 'default_model': 'moonshot-v1-8k'},
    'openai': {'base_url': 'https://api.openai.com/v1', 'default_model': 'gpt-4o-mini'},
    'ollama': {'base_url': 'http://127.0.0.1:11434/v1', 'default_model': None},
}


def _classify_status(status: int) -> str:
    """根据 HTTP 状态码归类模型请求错误。

    :param status: 模型接口返回的 HTTP 状态码。
    :return: `auth`、`billing`、`quota`、`model`、`network` 或 `unknown` 类别。
    副作用：不访问网络。
    """
    if status in (401, 403): return 'auth'
    if status == 402: return 'billing'
    if status == 429: return 'quota'
    if status == 404: return 'model'
    if status >= 500: return 'network'
    return 'unknown'


def _classify_code(code: str) -> str:
    """根据服务端错误码文本归类模型请求错误。

    :param code: 服务端返回的 code 或 type 文本。
    :return: `blocked`、`billing`、`quota`、`auth`、`model` 或 `unknown` 类别。
    副作用：不修改输入文本。
    """
    # `prompt_blocked` 是兼容网关转发 Gemini 输入侧拦截时用的 code/type，正文形如
    # `request blocked by Gemini API: PROHIBITED_CONTENT`。缺了它这类失败会落到
    # `unknown`，路由层就不会按内容策略跳过同族候选，只能把整族依次撞一遍。
    if re.search(r'SensitiveContent|Sensitive|Risk|Policy|content_filter|prompt_blocked|prohibited',
                 code, re.I):
        return 'blocked'
    # 免费额度用尽且禁止付费调用时，重复请求无法恢复；必须先于泛化 Quota
    # 匹配识别，否则重试等待会耗尽首字窗口，把账务拒绝覆盖成超时。
    if code.casefold() in ('allocationquota.freetieronly', 'insufficient_user_quota'):
        return 'billing'
    if re.search(r'Quota|RateLimit|TPM|RPM|Throttl|insufficient', code, re.I): return 'quota'
    if re.search(r'Auth|ApiKey|Credential|Permission|invalid_api_key', code, re.I): return 'auth'
    if code.casefold() == 'get_channel_failed':
        return 'model'
    if re.search(r'Model|Endpoint|model_not_found', code, re.I): return 'model'
    return 'unknown'


def _extract_status_error(payload: Any) -> tuple[str, str]:
    """从兼容接口错误响应中提取错误码与消息。

    OpenAI 风格使用 ``{"error": {"code" | "type", "message"}}``；SiliconFlow
    等网关使用顶层 ``{"code", "message"}``。两种形态都必须进入日志，否则调用方
    只能看到笼统的 HTTP 400，无法定位真实拒绝原因。

    :param payload: 已解析的 JSON 响应；非映射时返回空元组。
    :return: ``(code, message)``；缺失字段以空字符串占位。
    副作用：只读取输入映射，不修改数据。
    """
    if not isinstance(payload, dict):
        return '', ''
    error = payload.get('error')
    if isinstance(error, dict):
        code = error.get('code') or error.get('type') or ''
        message = error.get('message') or ''
        return str(code), str(message)
    code = payload.get('code') or payload.get('type') or ''
    message = payload.get('message') or payload.get('msg') or ''
    if code or message:
        return str(code), str(message)
    return '', ''


_POLICY_NOTICE_LEAD = 'the prompt could not be submitted.'
_POLICY_NOTICE_MARKERS = (
    'the prompt contains sensitive words',
    'generative ai prohibited use policy',
)
_POLICY_NOTICE_BUFFER_LIMIT = 2_048


def _normalize_policy_notice(text: str) -> str:
    """折叠供应商诊断文本中的空白，保留可稳定核对的英文签名。

    :param text: 已累计的原始模型正文。
    :return: 去除首尾空白、连续空白折叠并转为小写的文本。
    副作用：不修改输入文本。
    """

    return ' '.join(text.split()).casefold()


class _StreamPolicyNoticeGuard:
    """在首个正文块外泄前识别被兼容网关包装成 HTTP 200 的安全拦截。

    只暂存与现场固定英文签名仍可能匹配的起始块。普通 ``<say>``、JSON 或其他
    文本在第一个块即可排除并原序释放，不给正常请求增加整段缓冲；命中时则在
    ``ModelRouter`` 看到任何正文前抛出 ``blocked``，保留切换候选的机会。
    """

    def __init__(self) -> None:
        """创建尚未暂存任何候选诊断块的守卫。"""

        self._chunks: List[Dict] = []
        self._text = ''
        self._resolved = False

    def push(self, chunk: Dict) -> List[Dict]:
        """检查一个模型增量，返回当前可以安全向上游释放的块。

        :param chunk: OpenAI 兼容 provider 已解析的增量字典。
        :return: 可以立即释放的原始增量；候选诊断仍未判定时返回空列表。
        :raises LlmError: 累计正文命中已知安全拦截签名。
        副作用：候选签名未排除时暂存原始增量以保持分片顺序。
        """

        if self._resolved:
            return [chunk]
        text = chunk.get('text')
        if not isinstance(text, str):
            if not self._chunks:
                return [chunk]
            if chunk.get('tool_calls'):
                return self._release_with(chunk)
            self._chunks.append(chunk)
            return []

        self._chunks.append(chunk)
        self._text += text
        normalized = _normalize_policy_notice(self._text)
        if self._is_blocked(normalized):
            raise LlmError(
                'blocked',
                '模型接口以 HTTP 200 正文返回内容拦截提示',
                self._text[:400],
            )
        if self._could_still_match(normalized):
            return []
        return self._release(resolved=True)

    def flush(self) -> List[Dict]:
        """流结束时释放未构成完整拦截签名的暂存块。"""

        return self._release()

    @staticmethod
    def _is_blocked(normalized: str) -> bool:
        """判断折叠后的正文是否包含完整且特异的 Google 拦截签名。

        :param normalized: 折叠空白后的正文前缀。
        :return: 命中全部拦截签名要素时为 ``True``。
        副作用：无。
        """

        return (
            normalized.startswith(_POLICY_NOTICE_LEAD)
            and all(marker in normalized for marker in _POLICY_NOTICE_MARKERS)
        )

    @staticmethod
    def _could_still_match(normalized: str) -> bool:
        """判断当前前缀是否仍可能成长为已知拦截签名。

        :param normalized: 折叠空白后的正文前缀。
        :return: 仍可能匹配时为 ``True``，此时继续暂存而不放行。
        副作用：无。
        """

        if len(normalized) > _POLICY_NOTICE_BUFFER_LIMIT:
            return False
        return (
            not normalized
            or _POLICY_NOTICE_LEAD.startswith(normalized)
            or normalized.startswith(_POLICY_NOTICE_LEAD)
        )

    def _release_with(self, chunk: Dict) -> List[Dict]:
        """把一个非文本终局块追加到暂存序列后统一释放。

        :param chunk: 非文本增量块（工具调用等）。
        :return: 按原顺序排列的全部暂存块。
        副作用：清空守卫的暂存缓冲并置已解决标记。
        """

        self._chunks.append(chunk)
        return self._release(resolved=True)

    def _release(self, *, resolved: bool = False) -> List[Dict]:
        """按原顺序取走全部暂存块并清空守卫状态。

        :param resolved: 暂存块是否已确认不属于拦截签名；确认后不再暂存
            后续文本。
        :return: 按原顺序排列的全部暂存块。
        副作用：清空暂存缓冲并更新已解决标记。
        """

        chunks = self._chunks
        self._chunks = []
        self._text = ''
        self._resolved = resolved
        return chunks


class _ReasoningTagParser:
    """增量拆分 `<think>` 标签中的推理文本和正文。

    标签可能跨越多个网络分片；解析器保留未完成标记的后缀，直到下一次追加或
    `flush` 才决定其归属。
    """
    _OPEN = '<think>'
    _CLOSE = '</think>'

    def __init__(self) -> None:
        """创建处于正文状态的空标签解析器。

        副作用：初始化缓冲区和标签嵌套状态，不执行 I/O。
        """
        self._inside = False
        self._buffer = ''

    def push(self, text: str) -> list[dict[str, str]]:
        """追加文本分片并输出当前可确定的正文/推理块。

        :param text: 新收到的文本分片。
        :return: 每项含 `text` 或 `reasoning` 键的增量块列表。
        副作用：修改内部缓冲区和 `<think>` 状态。
        :performance: 处理量与已消费分片长度线性相关。
        """
        self._buffer += text
        chunks: list[dict[str, str]] = []
        while self._buffer:
            marker = self._CLOSE if self._inside else self._OPEN
            index = self._buffer.find(marker)
            if index >= 0:
                self._append(chunks, self._buffer[:index])
                self._buffer = self._buffer[index + len(marker):]
                self._inside = not self._inside
                continue

            pending = self._pending_suffix(marker)
            ready_length = len(self._buffer) - pending
            if ready_length:
                self._append(chunks, self._buffer[:ready_length])
                self._buffer = self._buffer[ready_length:]
            break
        return chunks

    def flush(self) -> list[dict[str, str]]:
        """结束流并把剩余缓冲区作为当前状态的文本块输出。

        :return: 未完成标签之外的剩余增量块。
        副作用：清空内部缓冲区，不重置实例的 `_inside` 标志。
        """
        chunks: list[dict[str, str]] = []
        self._append(chunks, self._buffer)
        self._buffer = ''
        return chunks

    def _append(self, chunks: list[dict[str, str]], value: str) -> None:
        """按当前标签状态把非空片段追加到输出列表。

        :param chunks: 当前输出块列表。
        :param value: 待追加文本。
        副作用：仅在 `value` 非空时修改 `chunks`。
        """
        if value:
            key = 'reasoning' if self._inside else 'text'
            chunks.append({key: value})

    def _pending_suffix(self, marker: str) -> int:
        """计算可能是未完整标签标记的缓冲区后缀长度。

        :param marker: 当前期待的 `<think>` 或 `</think>` 标记。
        :return: 应保留等待下个分片的后缀字符数。
        副作用：不修改缓冲区。
        """
        maximum = min(len(self._buffer), len(marker) - 1)
        for size in range(maximum, 0, -1):
            if marker.startswith(self._buffer[-size:]):
                return size
        return 0


class OpenAiChatProvider:
    """调用 OpenAI 兼容 `/chat/completions` 端点的异步流式 provider。

    实例保存请求级配置和鉴权方式；同一 provider 的重试仅发生在尚未产出内容时，
    具体的跨厂商切换由上层 `ModelRouter` 负责。
    """

    def __init__(self, base_url: str, api_key: str, model: str,
                 headers: dict | None = None, extra_body: dict | None = None,
                 auth_type: Literal['bearer', 'header', 'query', 'none'] = 'bearer',
                 auth_name: str = '',
                 query: dict | None = None,
                 reasoning_parse_mode: ReasoningParseMode = 'field',
                 timeout_ms: int = 120_000, max_retries: int = 2,
                 retry_interval_ms: int = 800, api_format: str = 'openai',
                 require_tool_call: bool = False) -> None:
        """创建一个模型接口客户端。

        :param base_url: 兼容接口根地址，不应以 `/` 结尾。
        :param api_key: 鉴权凭据；`none` 鉴权类型可为空。
        :param model: 非空模型 ID。
        :param headers: 每次请求附加的请求头，默认值为 `None`。
        :param extra_body: 每次请求附加的 JSON 字段，默认值为 `None`。
        :param auth_type: `bearer`、`header`、`query` 或 `none`，默认值为 `bearer`。
        :param auth_name: header/query 鉴权使用的字段名，默认值为空字符串。
        :param query: 每次请求固定附加的查询参数，默认值为空。
        :param reasoning_parse_mode: 推理字段解析模式，默认值为 `field`。
        :param timeout_ms: 单次 HTTP 超时毫秒数，默认值为 120000。
        :param max_retries: 尚未产出内容时的内部重试次数，默认值为 2。
        :param retry_interval_ms: 重试间隔毫秒数，默认值为 800。
        :param api_format: 对话线格式 openai 或 responses，默认 openai。
        :param require_tool_call: 决策请求携带工具时默认要求调用，兼容设置以渠道配置为准。
        :raises LlmError: `model` 为空。
        副作用：保存配置，不在构造阶段建立 HTTP 连接。
        """
        # 连接延迟到首次 stream 调用，允许路由器在启动期先完成候选装配。
        if not model.strip():
            raise LlmError('model', '未指定模型 ID，请检查 models.toml')
        self.api_format = api_format
        self._require_tool_call = require_tool_call
        self.model = model.strip()
        self.base_url = base_url.rstrip('/')
        self.api_key = api_key.strip()
        self._auth_type = auth_type
        self._auth_name = auth_name.strip()
        self._headers = headers or {}
        self._query = query or {}
        self._extra_body = extra_body or {}
        self._reasoning_parse_mode = reasoning_parse_mode
        self._timeout = timeout_ms / 1000
        self._max_retries = max_retries
        self._retry_interval = retry_interval_ms / 1000

    async def stream(self, messages: list[dict], temperature: float = 0.85,
                     max_tokens: int | None = None,
                     signal: asyncio.Event | None = None,
                     response_format: dict[str, str] | None = None,
                     tools: list[dict] | None = None,
                     response_validator: ResponseValidator | None = None,
                     ) -> AsyncIterator[dict]:
        """发起流式请求，并仅在尚未输出内容时重试可恢复错误。

        流已经交给上层后再重放请求会产生重复文本和重复副作用，因此无论错误
        类型如何，一旦 yield 过内容就立即向上抛出。

        :param messages: OpenAI 兼容消息列表。
        :param temperature: 采样温度，默认 ``0.85``。
        :param max_tokens: 可选最大输出 token 数。
        :param signal: 可选取消事件；网络等待或重试期间触发时抛出 ``aborted``。
        :param response_format: 可选结构化响应格式；当前支持 JSON object 格式。
        :param tools: 可选的 OpenAI 工具声明列表。提供后模型可以返回工具调用，
            拼装完成的调用作为单个 ``{'tool_calls': [...]}`` 增量在流末尾产出，
            调用方不必自己处理分片。
        :param response_validator: 可选完整正文校验器。提供后先缓冲完整正文并校验，
            校验通过才向上游产生增量，避免坏结果阻断候选切换。

        :yield: 解析后的增量字典，顺序与服务端流式响应一致。

        :raises LlmError: 网络、配额、HTTP、协议或主动取消错误；正文或工具调用产生后
            不再重试。
        :raises asyncio.CancelledError: 调用方取消异步生成器时传播。

        副作用：
            发起一次或多次 HTTP 流式请求，记录请求快照和重试日志；正文或工具调用产生后
            失败不会重放。
        """
        for attempt in range(self._max_retries + 1):
            yielded_content = False
            try:
                # 结构化输出和普通文本共用 HTTP/SSE 解析，仅在请求体中切换 response_format。
                if response_format is None:
                    chunks = self._stream_once(
                        messages, temperature, max_tokens, signal, tools,
                    )
                else:
                    chunks = self._stream_once_structured(
                        messages,
                        temperature,
                        max_tokens,
                        signal,
                        response_format,
                        tools,
                    )
                # 路由层可能在动作已定或任务截止时提前关闭本层；显式持有内部
                # 单次请求流，确保关闭能一路传到 httpx 响应。
                policy_guard = _StreamPolicyNoticeGuard()
                buffered_chunks: list[dict] = []
                buffered_text: list[str] = []
                async with aclosing(chunks) as request_stream:
                    while True:
                        try:
                            chunk = await _next_or_abort(request_stream, signal)
                        except StopAsyncIteration:
                            break
                        for guarded_chunk in policy_guard.push(chunk):
                            if response_validator is None:
                                if is_committing_chunk(guarded_chunk):
                                    yielded_content = True
                                yield guarded_chunk
                            else:
                                buffered_chunks.append(guarded_chunk)
                                text = guarded_chunk.get('text')
                                if isinstance(text, str):
                                    buffered_text.append(text)
                    for guarded_chunk in policy_guard.flush():
                        if response_validator is None:
                            if is_committing_chunk(guarded_chunk):
                                yielded_content = True
                            yield guarded_chunk
                        else:
                            buffered_chunks.append(guarded_chunk)
                            text = guarded_chunk.get('text')
                            if isinstance(text, str):
                                buffered_text.append(text)
                if response_validator is not None:
                    try:
                        response_validator(''.join(buffered_text))
                    except ValueError as exc:
                        raise LlmError(
                            'format',
                            f'结构化输出校验失败：{exc}',
                        ) from exc
                    for buffered_chunk in buffered_chunks:
                        if is_committing_chunk(buffered_chunk):
                            yielded_content = True
                        yield buffered_chunk
                return
            except LlmError as exc:
                retryable = exc.kind in ('network', 'quota') and not has_alternative()
                # 已产生正文或工具调用后禁止重放，否则上层会收到重复文本和重复副作用；
                # 只产生过 reasoning 的失败没有对外副作用，重试预算照常可用。
                if yielded_content or not retryable or attempt >= self._max_retries:
                    raise
                logger.warning(
                    'llm_request_retry',
                    attempt=attempt + 1,
                    max_retries=self._max_retries,
                    reason=str(exc),
                )
                if self._retry_interval:
                    if signal is None:
                        await asyncio.sleep(self._retry_interval)
                    else:
                        try:
                            await asyncio.wait_for(
                                signal.wait(), timeout=self._retry_interval,
                            )
                        except asyncio.TimeoutError:
                            pass
                if signal and signal.is_set():
                    raise LlmError('aborted', '生成已中断')

    async def _stream_once(
        self,
        messages: list[dict],
        temperature: float,
        max_tokens: int | None,
        signal: asyncio.Event | None,
        tools: list[dict] | None = None,
    ) -> AsyncIterator[dict]:
        """以普通文本模式执行一次 HTTP 流式请求。

        :param messages: OpenAI 消息列表。
        :param temperature: 采样温度。
        :param max_tokens: 可选最大输出 token 数。
        :param signal: 可选取消事件。
        :return: 下游 SSE 解析得到的增量字典。
        :raises LlmError: 网络、HTTP、服务端或取消错误。
        副作用：发起一次 HTTP 流式请求。
        """
        stream = self._stream_http(
            messages,
            temperature,
            max_tokens,
            signal,
            None,
            tools,
        )
        async with aclosing(stream) as http_stream:
            async for chunk in http_stream:
                yield chunk

    async def _stream_once_structured(
        self,
        messages: list[dict],
        temperature: float,
        max_tokens: int | None,
        signal: asyncio.Event | None,
        response_format: dict[str, str],
        tools: list[dict] | None = None,
    ) -> AsyncIterator[dict]:
        """以 JSON object 响应格式执行一次 HTTP 流式请求。

        :param messages: OpenAI 消息列表。
        :param temperature: 采样温度。
        :param max_tokens: 可选最大输出 token 数。
        :param signal: 可选取消事件。
        :param response_format: 当前只接受 `{'type': 'json_object'}`。
        :return: 下游 SSE 解析得到的增量字典。
        :raises ValueError: response_format 不是支持的 JSON object 结构。
        :raises LlmError: 网络、HTTP、服务端或取消错误。
        副作用：发起一次 HTTP 流式请求。
        """
        if response_format != {'type': 'json_object'}:
            raise ValueError(f'不支持的结构化输出格式：{response_format!r}')
        stream = self._stream_http(
            messages,
            temperature,
            max_tokens,
            signal,
            response_format,
            tools,
        )
        async with aclosing(stream) as http_stream:
            async for chunk in http_stream:
                yield chunk

    def request_headers(self) -> Dict[str, str]:
        """返回鉴权与自定义请求头，供对话和向量传输共用。"""
        # 认证类型只影响 URL/header 组装，其他请求字段保持同一协议结构。
        auth_headers: dict[str, str] = {}
        if self._auth_type == 'bearer':
            auth_headers['Authorization'] = f'Bearer {self.api_key}'
        elif self._auth_type == 'header':
            auth_headers[self._auth_name] = self.api_key
        return {
            'Content-Type': 'application/json',
            **auth_headers,
            **self._headers,
        }

    def request_url(self, path: str) -> str:
        """拼接端点与查询鉴权；path 为以斜线开头的协议路径。

        :param path: 以 ``/`` 开头的端点路径。
        :return: 完整请求 URL；query 鉴权时已附加含密钥的查询参数。
        副作用：无。
        """
        url = f'{self.base_url}{path}'
        query_params = dict(self._query)
        if self._auth_type == 'query':
            query_params[self._auth_name] = self.api_key
        if query_params:
            url = f'{url}?{urlencode(query_params)}'
        return url

    def record_request(self, url: str, headers: Dict, body: Dict) -> None:
        """记录实际请求参数，按当前鉴权方式遮盖凭据。

        :param url: 完整请求 URL。
        :param headers: 实际发送的请求头。
        :param body: 实际发送的请求体。
        副作用：向观测快照链路写入一条脱敏请求记录。
        """
        record_provider_request(
            url,
            headers,
            body,
            candidate=current_candidate(),
            secret_header_name=self._auth_name if self._auth_type == 'header' else '',
            secret_query_name=self._auth_name if self._auth_type == 'query' else '',
        )

    async def check_response(self, resp: httpx.Response) -> None:
        """分类非 200 响应并抛出 LlmError；成功响应不读取正文。

        :param resp: 已收到的 HTTP 响应。
        :return: 无返回值；200 时直接返回。
        :raises LlmError: 非 200 响应，类别优先取错误码分类，
            其次按 HTTP 状态分类；detail 保留响应正文前 400 字符。
        副作用：读取错误响应的有限正文。
        """
        if resp.status_code == 200:
            return
        # 错误响应只读取有限正文用于分类和诊断，不把完整响应缓存到内存。
        text = await resp.aread()
        body_text = text.decode('utf-8', errors='replace')
        code = ''
        msg = ''
        try:
            payload = json.loads(body_text)
            code, msg = _extract_status_error(payload)
        except Exception:
            pass
        if self.api_format == 'responses':
            from .responses import classify_error
            code_kind = classify_error(code, msg)
        else:
            code_kind = _classify_code(code) if code else 'unknown'
        kind = (
            _classify_status(resp.status_code)
            if code_kind == 'unknown'
            else code_kind
        )
        # 错误正文进入 message 供路由日志直接展示；原始响应仍保留在
        # LlmError.detail 中，避免日志脱敏后丢失诊断信息。
        if code and msg:
            suffix = f'：{code} {msg}'
        elif msg:
            suffix = f'：{msg}'
        elif code:
            suffix = f'：code={code}'
        else:
            suffix = ''
        raise LlmError(kind, f'模型接口返回 HTTP {resp.status_code}{suffix}', body_text[:400], code=code)

    def _chat_body(
        self, messages: List[Dict], temperature: float, max_tokens: int | None,
        response_format: Dict[str, str] | None, tools: List[Dict] | None,
    ) -> Dict[str, Any]:
        """保留 Chat 请求字段的原始插入与覆盖顺序，不改变序列化结果。

        ``stream_options.include_usage`` 一律带上：按 OpenAI 规范，流式请求不声明它时
        服务商不会在流末尾发用量，用量统计就只剩「未返回」。它放在 extra_body 合并之前，
        用户在 extra_body 里写了 ``stream_options`` 时以用户的为准。

        :param messages: OpenAI 兼容消息列表。
        :param temperature: 采样温度。
        :param max_tokens: 可选最大输出 token 数；``None`` 不下发该字段。
        :param response_format: 可选结构化响应格式。
        :param tools: 可选工具声明列表。
        :return: Chat Completions 协议请求体，extra_body 在基础字段之后合并。
        副作用：无。
        """
        body: dict[str, Any] = {
            'model': self.model, 'messages': messages, 'stream': True,
            'stream_options': {'include_usage': True},
            'temperature': temperature,
            **self._extra_body,
        }
        if max_tokens is not None:
            body['max_tokens'] = max_tokens
        if response_format is not None:
            body['response_format'] = response_format
        if tools:
            body['tools'] = tools
        return body

    async def _stream_http(
        self,
        messages: list[dict],
        temperature: float,
        max_tokens: int | None,
        signal: asyncio.Event | None,
        response_format: dict[str, str] | None,
        tools: list[dict] | None = None,
    ) -> AsyncIterator[dict]:
        """组装鉴权请求并解析兼容接口的 SSE 流。

        :param messages: OpenAI 消息列表。
        :param temperature: 采样温度。
        :param max_tokens: 可选最大输出 token 数。
        :param signal: 可选取消事件；设置后中断生成。
        :param response_format: 可选响应格式字段。
        :return: 文本、推理或结束标记前的增量字典；流正常结束且服务商返回了可识别
            的用量时，最后一个增量是 ``{'usage': TokenUsage}``。
        :raises LlmError: HTTP 状态错误、服务端错误、超时、网络错误或主动中断。
        副作用：记录脱敏请求快照并建立一次 HTTP 流式连接。
        :performance: 流式消费响应，不缓存完整模型输出。
        """
        headers = self.request_headers()
        responses_parser = None
        if self.api_format == 'responses':
            from .responses import ResponsesParser, build_body
            body = build_body(self.model, messages, temperature, max_tokens, response_format, tools, self._extra_body)
            responses_parser = ResponsesParser()
        else:
            body = self._chat_body(messages, temperature, max_tokens, response_format, tools)
        # 只约束决策请求。保留渠道显式指定的兼容设置，返回值仍由路由严格校验。
        if tools and self._require_tool_call:
            body.setdefault('tool_choice', 'required')
        # 记录脱敏请求后再建立连接，保证失败快照包含实际发送的任务参数。
        url = self.request_url('/responses' if responses_parser is not None else '/chat/completions')
        self.record_request(url, headers, body)
        tag_parser = (
            _ReasoningTagParser()
            if self._reasoning_parse_mode == 'tag'
            else None
        )
        # 只在声明了工具时累积；没有工具的调用路径连一个空对象都不该多建。
        tool_calls = responses_parser if responses_parser is not None else (_ToolCallAccumulator() if tools else None)
        # Chat 流里最后一次出现的用量原值。有的网关每块都带累计值，以最后一次为准；
        # Responses 的用量由解析器从完成事件里取。
        chat_usage: Any = None

        async with model_client(self._timeout) as client:
            try:
                async with client.stream('POST', url, headers=headers, json=body) as resp:
                    if resp.status_code != 200:
                        await self.check_response(resp)

                    lines = resp.aiter_lines()
                    async for line in lines:
                        if signal and signal.is_set():
                            raise LlmError('aborted', '生成已中断')
                        # SSE 解析器同时识别文本、推理字段和 [DONE] 标记。
                        if responses_parser is not None:
                            try:
                                chunk = responses_parser.parse(line)
                            except LlmError as exc:
                                # Responses 的终止事件以错误结束时，用量随异常交给路由层：
                                # - 现象：思考耗尽输出上限、输出被内容策略截断或请求失败时，
                                #   解析器直接抛错，流末尾的用量增量不会产出；
                                # - 原因：这些终止事件里服务商已经结算并附上了 usage，
                                #   解析器先记下用量再判定失败；
                                # - 后果：不随异常交出，这类调用会照常计费却记为零 token，
                                #   而思考耗尽恰恰是单次最贵的情形。
                                exc.usage = normalize_usage(responses_parser.usage)
                                raise
                        else:
                            chunk = _parse_sse_line(line, self._reasoning_parse_mode)
                        if chunk == 'done':
                            # SSE 结束标记可能早于 HTTP 消息结束。只在共享连接时短暂读取尾部，
                            # 避免正常的完整请求被当作半途关闭，挂住的尾流则随响应关闭回收。
                            attempt = current_attempt()
                            if attempt is not None and attempt.pool is not None:
                                try:
                                    async with asyncio.timeout(0.15):
                                        async for _ in lines:
                                            pass
                                except (TimeoutError, httpx.TransportError) as exc:
                                    logger.debug('模型流已完成，尾部连接未复用', reason=type(exc).__name__)
                            if responses_parser is not None and responses_parser.final_text:
                                if tag_parser is None:
                                    yield {'text': responses_parser.final_text}
                                else:
                                    for parsed in tag_parser.push(responses_parser.final_text):
                                        yield parsed
                            if tag_parser is not None:
                                for parsed in tag_parser.flush():
                                    yield parsed
                            # 工具调用在流末尾一次性产出：它是一个完整决策，
                            # 分片放给上层只会让每个调用方各拼一遍状态机。
                            if tool_calls is not None:
                                drained = tool_calls.drain()
                                if drained:
                                    yield {'tool_calls': drained}
                            usage = normalize_usage(
                                responses_parser.usage if responses_parser is not None else chat_usage
                            )
                            if usage is not None:
                                yield {'usage': usage}
                            return
                        if isinstance(chunk, dict) and 'usage' in chunk:
                            chat_usage = chunk.pop('usage')
                        if chunk:
                            if tool_calls is not None and chunk.get('tool_call_deltas'):
                                tool_calls.push(chunk['tool_call_deltas'])
                            if tag_parser is None:
                                # 纯工具调用分片不带 text，透传空增量会被上层
                                # 当成一次无内容输出，这里直接跳过。
                                if chunk.get('text') is not None or chunk.get('reasoning') is not None:
                                    yield {
                                        key: value for key, value in chunk.items()
                                        if key != 'tool_call_deltas'
                                    }
                            elif responses_parser is not None and chunk.get('reasoning') is not None:
                                yield chunk
                            elif chunk.get('text') is not None:
                                for parsed in tag_parser.push(chunk['text']):
                                    yield parsed
                    if responses_parser is not None:
                        responses_parser.finish()
                    if tag_parser is not None:
                        for parsed in tag_parser.flush():
                            yield parsed
                    if tool_calls is not None:
                        drained = tool_calls.drain()
                        if drained:
                            yield {'tool_calls': drained}
                    # 没有 [DONE] 直接断开的 Chat 流同样交出已收到的用量；Responses 缺
                    # 完成事件时 finish() 已经按断流抛错，走不到这里。
                    usage = normalize_usage(
                        responses_parser.usage if responses_parser is not None else chat_usage
                    )
                    if usage is not None:
                        yield {'usage': usage}
            except httpx.TimeoutException as exc:
                raise LlmError('timeout', f'请求超时（{self._timeout}s）') from exc
            except httpx.RequestError as exc:
                raise LlmError('network', f'连不上 {self.base_url}', str(exc))


class _ToolCallAccumulator:
    """把分片下发的 tool_calls 按 index 拼成完整调用。

    OpenAI 兼容接口的工具调用是流式拼出来的：``function.name`` 通常只在该 index
    的首片出现，``arguments`` 则逐片追加成一段 JSON 文本。上层要的是「模型决定
    调哪个工具、参数是什么」这一个完整事实，因此拼接放在 provider 内部，别让每
    个调用方各写一遍状态机。
    """

    def __init__(self) -> None:
        """创建空拼接状态。

        副作用：仅初始化进程内状态。
        """
        self._calls: dict[int, dict[str, str]] = {}

    def push(self, deltas: list[dict]) -> None:
        """累积一批工具调用分片。

        :param deltas: SSE delta 里的 ``tool_calls`` 数组。
        副作用：按 index 就地累积 id、name 与参数文本。
        """
        for delta in deltas:
            if not isinstance(delta, dict):
                continue
            index = delta.get('index', 0)
            if not isinstance(index, int):
                continue
            call = self._calls.setdefault(index, {'id': '', 'name': '', 'arguments': ''})
            call_id = delta.get('id')
            if call_id:
                call['id'] = str(call_id)
            function = delta.get('function') or {}
            name = function.get('name')
            if name:
                call['name'] = str(name)
            arguments = function.get('arguments')
            if arguments:
                call['arguments'] += str(arguments)

    def drain(self) -> list[dict[str, str]]:
        """取出已拼完的工具调用，按 index 升序。

        :return: 每项含 ``id`` / ``name`` / ``arguments``（未解析的 JSON 文本）；
            没有工具调用时为空列表。调用后内部状态清空，避免重试路径重复产出。
        """
        ordered = [self._calls[index] for index in sorted(self._calls)]
        self._calls.clear()
        # 没有名字的分片是协议噪声，留着会让下游得到一个无法调用的工具定义。
        return [call for call in ordered if call['name']]


def _parse_sse_line(
    line: str,
    reasoning_parse_mode: ReasoningParseMode = 'field',
) -> dict | str | None:
    """解析一行 SSE `data:` 负载。

    :param line: 原始 SSE 文本行。
    :param reasoning_parse_mode: 推理字段解析模式，默认值为 `field`。
    :return: 增量字典、字符串 `done` 或不可处理行对应的 `None`。携带用量时字典里
        多一个 ``usage`` 键（原值，未标准化），可能单独出现。
    :raises LlmError: 负载包含模型服务端错误。
    副作用：不修改输入行或 provider 状态。
    """
    line = line.strip()
    # 注释行、空行和非 data 行不产生模型事件，保持 SSE 心跳透明。
    if not line or line.startswith(':') or not line.startswith('data:'):
        return None
    payload = line[5:].strip()
    if payload == '[DONE]':
        return 'done'
    try:
        j = json.loads(payload)
    except Exception:
        return None
    if j.get('error'):
        # 服务端错误必须转换为统一 LlmError，路由器才能按类别决定是否重试。
        code = j['error'].get('code', '') or j['error'].get('type', '')
        msg = j['error'].get('message', '未知')
        raise LlmError(_classify_code(str(code)), f'模型返回错误：{msg}', code=str(code))
    choice = (j.get('choices') or [{}])[0]
    # 声明 include_usage 后，规范形状是末块 choices 为空、顶层带 usage；部分网关把
    # 用量放在 choices[0] 里。中间块的 usage 为 null，按没有处理。
    usage = j.get('usage')
    if usage is None:
        usage = choice.get('usage')
    delta = choice.get('delta', {})
    if not delta:
        return {'usage': usage} if usage is not None else None
    text = delta.get('content')
    reasoning = None
    if reasoning_parse_mode == 'field':
        reasoning = delta.get('reasoning_content')
        if reasoning is None:
            reasoning = delta.get('reasoning')
    # 工具调用按 index 分片下发：name 通常只在首片出现，arguments 逐片拼接。
    # 这里只做原样透传，拼接交给 _stream_http，解析器保持无状态。
    tool_deltas = delta.get('tool_calls')
    # 角色首帧可能带空 content。空串不能启动诊断正文缓冲，否则后续推理也会
    # 被扣到工具参数全部收齐，路由把整段生成误算成首字等待。保留同帧有效字段。
    if not text and not reasoning and not tool_deltas:
        return {'usage': usage} if usage is not None else None
    result: dict[str, Any] = {}
    if text:
        result['text'] = text
    if reasoning:
        result['reasoning'] = reasoning
    if tool_deltas:
        result['tool_call_deltas'] = tool_deltas
    if usage is not None:
        result['usage'] = usage
    return result


def resolve_base_url(kind: str, base_url: str) -> str:
    """解析模型提供者的请求基地址，并在配置不完整时立即报告原因。

    :param kind: 提供者类型名称，用于查找内置基地址。
    :param base_url: 配置中的显式基地址；去除首尾空白后非空时优先使用。

    :return: 可用于拼接模型接口路径的非空基地址。

    :raises LlmError: ``base_url`` 为空且 ``kind`` 没有对应内置地址。

    副作用：
        不执行网络请求，不修改提供者配置。
    """
    explicit = base_url.strip()
    if explicit:
        return explicit
    preset_url = _PRESETS.get(kind.strip().lower(), {}).get('base_url', '')
    if not preset_url:
        raise LlmError(
            'unknown',
            f'厂商 kind={kind} 没有内置官方地址，请在 providers.toml 里填 base_url',
        )
    return preset_url
