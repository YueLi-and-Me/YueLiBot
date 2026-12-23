"""把聊天图片来源解析为中文客观描述，并缓存已识别结果。

服务在后台任务中按来源下载聊天图片；表情包先按 SHA-256 查询已有标签，未命中
才调用视觉模型，同一份普通图片也按内容哈希复用进程内描述。下载、解码或模型
调用失败时统一返回 ``None``，由调用方保留占位符，不得猜测图片内容。同步入站
路径只传来源引用，不在这里完成任何下载或模型调用。
"""

from __future__ import annotations

from contextlib import aclosing
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, AsyncIterator, Callable, List, Protocol, Sequence
from urllib.parse import unquote, urlsplit

import asyncio
import base64
import hashlib
import re
import ssl

import httpx

from src.core.config.schema import Config
from src.core.llm_models.openai import LlmError
from src.core.llm_models.snapshot import bind_render_params
from src.core.logging.logger import get_logger
from src.core.observe import events as trace
from src.core.prompts.registry import get_prompt, prompt_metadata

from .turn_images import PreviewCollector

logger = get_logger(__name__)

# 单张图片识别至少保留的总截止时间；实际值还必须覆盖视觉路由的首字窗口。
MIN_IMAGE_DESCRIPTION_DEADLINE_S = 8.0
# 首字到达后只需生成一段短描述，额外留出收尾时间，同时继续约束挂起的响应流。
IMAGE_DESCRIPTION_COMPLETION_GRACE_S = 5.0
# 图片来源下载截止时间；来源不可达时保留占位符，不让后台任务永久挂起。
# 它同时是 HTTP 客户端单次连接、读写的超时与整次下载的总截止：客户端超时只管
# 单步，逐块慢慢返回的来源能把下载拖得远长于它。
IMAGE_DOWNLOAD_TIMEOUT_S = 10.0
# 聊天图片通常远小于屏幕截图，但仍设置上限防止异常文件占满内存。
MAX_IMAGE_BYTES = 5 * 1024 * 1024
# 占位符保持稳定：描述成功时替换 [图片]，失败时原样保留。
IMAGE_PLACEHOLDER = '[图片]'
EMOJI_PLACEHOLDER = '[表情包]'
# 入站历史只展示足以传达情绪的前两个标签，完整标签仍保留在描述对象与 emoji 表中。
INBOUND_EMOJI_TAG_LIMIT = 2
# QQ 图片 CDN 的防盗链要求：缺少 Referer 时返回 400「download url has expired」，
# 实际链接并未过期；必须带上浏览器 UA 与同域 Referer 才能下载。
_BROWSER_USER_AGENT = (
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
    '(KHTML, like Gecko) Chrome/120.0 Safari/537.36'
)
_QQ_IMAGE_HOST_SUFFIX = 'qpic.cn'
# 视觉模型输出里成对出现的思考段；孤立的 think 标签由 _MODEL_MARKUP 删除。
_THINK_BLOCK = re.compile(r'<think>.*?</think>', re.DOTALL)
# 视觉模型输出里的控制符号：``<|...|>`` 形式的特殊记号与孤立的 think 标签。
_MODEL_MARKUP = re.compile(r'<\|[^|>]*\|>|</?think>')
# 表情包画面描述的长度上限（字符）：检索与面板展示用一行即可，超长截断。
EMOJI_CONTENT_MAX_CHARS = 120


@lru_cache(maxsize=1)
def shared_ssl_context() -> ssl.SSLContext:
    """返回进程内共享的 TLS 上下文，供图片下载与视频读时长的 HTTP 客户端复用。

    [WORKAROUND] httpx 每个客户端默认新建 TLS 上下文
    - 现象：Windows 上每新建一个 ``httpx.AsyncClient`` 同步阻塞事件循环约 1 秒；
      合并转发收到即识别时每张图片一个客户端，几十张图片会让整个进程停止响应几十秒。
    - 原因：未传 ``verify`` 时 httpx 为每个客户端新建 ``SSLContext`` 并加载证书，
      这一步是同步执行的。
    - 后果：复用同一个上下文后新建客户端约 2 毫秒；改回每次新建会让 Windows 部署
      在收到大的合并转发时失去响应。

    :return: 按 httpx 默认校验规则创建的 ``ssl.SSLContext``，首次调用时创建。
    """
    return httpx.create_ssl_context()


class ImageDescriptionProvider(Protocol):
    """聊天图片描述依赖的最小异步模型接口。"""

    model: str

    def stream(
        self,
        messages: list[dict[str, Any]],
        temperature: float = 0.85,
        max_tokens: int | None = None,
        signal: asyncio.Event | None = None,
        require_text: bool = False,
    ) -> AsyncIterator[dict[str, Any]]:
        """按增量块产生视觉模型响应。"""

        ...


@dataclass(frozen=True)
class DescribedEmoji:
    """一张已成功读取并获得情绪标签的表情包。"""

    content_hash: str
    emotion_tags: str
    image_bytes: bytes
    media_type: str


def merge_image_descriptions(
    text: str,
    descriptions: Sequence[str | None],
) -> str:
    """按顺序把图片描述合并回已含 ``[图片]`` 占位符的正文。

    :param text: 已由消息段转换得到的正文，普通图片位置为 ``[图片]``。
    :param descriptions: 与普通图片顺序一致的描述；``None`` 或空串表示保留
        对应占位符，并继续处理下一张图片。
    :return: 普通图片占位符按顺序升级为 ``[图片：<描述>]`` 后的正文。
    """
    merged = text
    position = 0
    placeholder = IMAGE_PLACEHOLDER
    for description in descriptions:
        index = merged.find(placeholder, position)
        if index < 0:
            break
        replacement = placeholder
        if description and description.strip():
            replacement = f'[图片：{description.strip()}]'
        merged = merged[:index] + replacement + merged[index + len(placeholder):]
        position = index + len(replacement)
    return merged


def merge_emoji_descriptions(
    text: str,
    descriptions: Sequence[DescribedEmoji | None],
) -> str:
    """按消息段顺序把表情包情绪标签合并回正文占位符。

    失败项保留 ``[表情包]``，绝不根据上下文猜测未识别图片表达的情绪。
    """

    merged = text
    position = 0
    for description in descriptions:
        index = merged.find(EMOJI_PLACEHOLDER, position)
        if index < 0:
            break
        replacement = EMOJI_PLACEHOLDER
        if description is not None:
            rendered_tags = [
                tag.strip()
                for tag in description.emotion_tags.split(',')
                if tag.strip()
            ][:INBOUND_EMOJI_TAG_LIMIT]
            if rendered_tags:
                replacement = f'[表情包：{",".join(rendered_tags)}]'
        merged = merged[:index] + replacement + merged[index + len(EMOJI_PLACEHOLDER):]
        position = index + len(replacement)
    return merged


class ChatImageDescriber:
    """按来源下载并描述聊天图片，在进程内按内容哈希缓存结果。"""

    def __init__(
        self,
        cfg: Config,
        provider: ImageDescriptionProvider | None,
        emoji_tag_lookup: Callable[[str], str | None] | None = None,
    ) -> None:
        """绑定视觉模型配置与提供者。

        :param cfg: 提供视觉开关和生成参数的运行时配置。
        :param provider: 可选的视觉模型提供者；为 ``None`` 时普通图片和未命中
            标签库的表情包不产生描述。
        :param emoji_tag_lookup: 按内容哈希读取既有表情标签的只读函数；命中时
            表情包描述不调用视觉模型。
        副作用：只保存配置和空缓存，不建立网络连接。
        """
        self._cfg = cfg
        self._provider = provider
        self._emoji_tag_lookup = emoji_tag_lookup
        # 视觉 Router 自己负责首字超时与候选切换；图片服务的总截止如果更短，
        # 会在 Router 形成 timeout 记录之前直接取消请求，使配置中的首字窗口失效。
        # 总截止至少覆盖一个完整首字窗口，再给短描述留出固定收尾时间。
        configured_first_token_s = cfg.routing.vision.first_token_timeout_ms / 1_000
        self._description_deadline_s = max(
            MIN_IMAGE_DESCRIPTION_DEADLINE_S,
            configured_first_token_s + IMAGE_DESCRIPTION_COMPLETION_GRACE_S,
        )
        self._cache: dict[tuple[str, str], str] = {}
        self._pending: dict[tuple[str, str], asyncio.Task[str | None]] = {}
        self._protocol_error: str | None = None

    def apply_config(self, cfg: Config) -> None:
        """把本对象持有的配置引用切到重载后的新对象上。

        配置热重载不重建服务，只把各持有方的引用换掉；引用一换，所有读取点
        下次读到的就是新值。进程内的描述缓存按内容哈希建立，与配置无关，因此不清空。

        :param cfg: 重载后的运行时配置。
        :return: ``None``。
        副作用：重绑配置引用；不清空缓存、不重建提供者。
        """

        self._cfg = cfg

    async def describe(
        self,
        image_bytes: bytes,
        media_type: str = 'image/jpeg',
        image_hash: str | None = None,
    ) -> str | None:
        """获取图片的中文客观描述，优先命中缓存。

        :param image_bytes: 图片原始字节；空字节视为无图片。
        :param media_type: 图片 MIME 类型，默认 ``image/jpeg``。
        :param image_hash: 可选的调用方预先计算的 SHA-256；省略时按字节计算。
        :return: 非空描述；功能禁用、字节无效、模型失败或空响应时返回 ``None``。
        """
        if not image_bytes or not self._cfg.vision.chat_image_enabled:
            return None
        if len(image_bytes) > MAX_IMAGE_BYTES:
            logger.warning(
                'chat_image_too_large',
                bytes=len(image_bytes),
                limit=MAX_IMAGE_BYTES,
            )
            return None
        digest = image_hash or hashlib.sha256(image_bytes).hexdigest()
        return await self._describe_with_prompt(
            image_bytes,
            media_type,
            digest,
            'image.description',
        )

    async def _describe_with_prompt(
        self,
        image_bytes: bytes,
        media_type: str,
        digest: str,
        prompt_id: str,
    ) -> str | None:
        """按提示词类型复用同一内容的描述缓存和并发任务。"""

        cache_key = (prompt_id, digest)
        cached = self._cache.get(cache_key)
        if cached is not None:
            trace.emit('image_description', result='cached', hash=digest, promptId=prompt_id)
            return cached
        pending = self._pending.get(cache_key)
        if pending is not None:
            return await pending

        task = asyncio.create_task(self._describe_uncached(
            digest,
            image_bytes,
            media_type,
            prompt_id,
        ))
        self._pending[cache_key] = task
        task.add_done_callback(
            lambda finished, key=cache_key: self._finalize_pending(key, finished)
        )
        return await task

    def _finalize_pending(
        self,
        key: tuple[str, str],
        task: asyncio.Task[str | None],
    ) -> None:
        """消化完成的图片描述任务并读取异常。"""
        self._pending.pop(key, None)
        if task.cancelled():
            return
        try:
            task.exception()
        except Exception:
            pass

    async def describe_attachments(
        self,
        attachments: Sequence[dict[str, Any]],
    ) -> list[str | None]:
        """批量描述入站附件中的图片。

        :param attachments: 每项包含 ``data``（Base64 图片字节）、可选 ``mime``
            与可选 ``sha256`` 的字典列表。
        :return: 与输入等长的描述列表，任一解码或识别失败项为 ``None``。
        """
        results: list[str | None] = []
        for attachment in attachments:
            data = str(attachment.get('data') or '')
            try:
                image_bytes = base64.b64decode(data, validate=True)
            except (ValueError, TypeError):
                results.append(None)
                continue
            results.append(await self.describe(
                image_bytes,
                media_type=str(attachment.get('mime') or 'image/jpeg'),
                image_hash=str(attachment.get('sha256') or '') or None,
            ))
        return results

    async def describe_sources(
        self,
        sources: Sequence[str],
        collector: PreviewCollector | None = None,
    ) -> List[str | None]:
        """并发下载并描述一组图片来源，结果顺序与输入一致。

        :param sources: 普通图片来源列表；支持 ``base64://``、``file://``、
            ``http(s)://`` 和本地路径，空字符串会作为失败项保留对齐顺序。
        :return: 与输入等长的描述列表；功能禁用、下载失败或识别失败项为 ``None``。
        副作用：仅在后台任务中被调用，下载和模型请求都并发执行；同一内容
            仍由 :meth:`describe` 按 SHA-256 去重。
        """
        if not sources or not self._cfg.vision.chat_image_enabled or self._provider is None:
            return [None for _ in sources]
        if self._protocol_error:
            return [None for _ in sources]

        async def _describe_one(index: int, source: str, http: httpx.AsyncClient) -> str | None:
            if not source:
                return None
            try:
                image_bytes = await _read_image_source(source, http)
                if not image_bytes:
                    return None
                if len(image_bytes) > MAX_IMAGE_BYTES:
                    logger.warning(
                        'chat_image_too_large',
                        bytes=len(image_bytes),
                        limit=MAX_IMAGE_BYTES,
                    )
                    return None
                if collector is not None:
                    await collector.capture(image_bytes, False, index)
                return await self.describe(
                    image_bytes,
                    media_type=_guess_media_type(image_bytes),
                )
            except Exception as exc:
                logger.warning('chat_image_source_failed', error=str(exc))
                return None

        # 一条消息内的多张图共用同一个短超时客户端并发下载，避免描述与下载
        # 截止时间串行累加，也不把连接挂在进程级客户端上影响其它请求。
        async with httpx.AsyncClient(
            timeout=IMAGE_DOWNLOAD_TIMEOUT_S, verify=shared_ssl_context(),
        ) as http:
            return list(await asyncio.gather(
                *(_describe_one(index, source, http) for index, source in enumerate(sources))
            ))

    async def describe_emoji_sources(
        self,
        sources: Sequence[str],
        collector: PreviewCollector | None = None,
    ) -> List[DescribedEmoji | None]:
        """并发读取表情包，并只生成最多五个情绪或语气标签。

        :param sources: 与正文 ``[表情包]`` 顺序一致的图片来源。
        :return: 成功项包含内容哈希、规范标签和原始字节；任一步骤失败为 ``None``。
        副作用：下载来源；标签库未命中时调用视觉模型，不写入表情包库。
        """

        if not sources:
            return [None for _ in sources]
        if (
            self._emoji_tag_lookup is None
            and (
                not self._cfg.vision.chat_image_enabled
                or self._provider is None
                or self._protocol_error
            )
        ):
            return [None for _ in sources]

        async def _describe_one(
            index: int,
            source: str,
            http: httpx.AsyncClient,
        ) -> DescribedEmoji | None:
            if not source:
                return None
            try:
                image_bytes = await _read_image_source(source, http)
                if not image_bytes or len(image_bytes) > MAX_IMAGE_BYTES:
                    if image_bytes:
                        logger.warning(
                            'chat_emoji_too_large',
                            bytes=len(image_bytes),
                            limit=MAX_IMAGE_BYTES,
                        )
                    return None
                if collector is not None:
                    await collector.capture(image_bytes, True, index)
                digest = hashlib.sha256(image_bytes).hexdigest()
                media_type = _guess_media_type(image_bytes)
                known_tags = (
                    self._emoji_tag_lookup(digest)
                    if self._emoji_tag_lookup is not None
                    else None
                )
                if known_tags:
                    trace.emit(
                        'emoji_description_reused',
                        hash=digest,
                        source='emoji_table',
                    )
                    return DescribedEmoji(
                        content_hash=digest,
                        emotion_tags=known_tags,
                        image_bytes=image_bytes,
                        media_type=media_type,
                    )
                if (
                    not self._cfg.vision.chat_image_enabled
                    or self._provider is None
                    or self._protocol_error
                ):
                    return None
                raw_tags = await self._describe_with_prompt(
                    image_bytes,
                    media_type,
                    digest,
                    'emoji.description',
                )
                tags = _normalize_emotion_tags(raw_tags)
                if tags is None:
                    return None
                return DescribedEmoji(
                    content_hash=digest,
                    emotion_tags=tags,
                    image_bytes=image_bytes,
                    media_type=media_type,
                )
            except Exception as exc:
                logger.warning('chat_emoji_source_failed', error=str(exc))
                return None

        async with httpx.AsyncClient(
            timeout=IMAGE_DOWNLOAD_TIMEOUT_S, verify=shared_ssl_context(),
        ) as http:
            return list(await asyncio.gather(
                *(_describe_one(index, source, http) for index, source in enumerate(sources))
            ))

    def can_describe_images(self) -> bool:
        """判断当前能否识别聊天图片：聊天图片识别开启、视觉模型可用且接口接受图片块。

        :return: 三项同时满足时为 ``True``；任一不满足时 :meth:`describe_sources`
            只会返回全 ``None``，调用方可据此提前说明原因，而不是逐张记失败。
        """
        return (
            self._cfg.vision.chat_image_enabled
            and self._provider is not None
            and self._protocol_error is None
        )

    def can_describe_emoji_content(self) -> bool:
        """判断当前能否生成表情包画面描述：聊天图片识别开启、视觉模型可用。"""
        return self.can_describe_images()

    def max_source_wait_s(self) -> float:
        """按来源识别一张普通图片最长要等多久：下载截止加识别截止。

        识别截止在构造时按视觉路由的首字窗口定下，:meth:`apply_config` 只换配置
        引用、不重算它，所以进程内这个值不变。同内容的在途任务比本次调用开始得早，
        等它不会超过这个上界。

        :return: 秒数。
        """
        return IMAGE_DOWNLOAD_TIMEOUT_S + self._description_deadline_s

    async def describe_emoji_content(
        self,
        image_bytes: bytes,
        media_type: str,
        digest: str,
    ) -> str | None:
        """为一张已入库的表情包生成画面描述，供按内容检索表情包。

        与情绪标签分开生成：标签服务按情绪选图，描述写角色、外观、物件与图上文字，
        服务对方点名要某张图的场景。

        :param image_bytes: 表情包原始字节。
        :param media_type: 图片 MIME 类型。
        :param digest: 内容哈希，用作描述缓存键。
        :return: 单行描述；聊天图片识别关闭、模型不可用或输出为空时返回 ``None``。
        副作用：未命中缓存时调用一次视觉模型。
        """
        if not self.can_describe_emoji_content():
            return None
        raw = await self._describe_with_prompt(image_bytes, media_type, digest, 'emoji.content')
        return _normalize_emoji_content(raw)

    async def _describe_uncached(
        self,
        digest: str,
        image_bytes: bytes,
        media_type: str,
        prompt_id: str,
    ) -> str | None:
        """执行一次未命中缓存的实际图片识别。"""
        if self._provider is None:
            return None
        if self._protocol_error:
            trace.emit('image_description', result='skipped', hash=digest, error=self._protocol_error)
            return None
        try:
            # 在当前图片任务内施加截止时间，避免 wait_for 再创建一层取消任务；
            # 超时会沿同一调用栈关闭路由与 HTTP 流。
            async with asyncio.timeout(self._description_deadline_s):
                description = await self._call_model(image_bytes, media_type, prompt_id)
        except TimeoutError:
            logger.warning(
                'chat_image_description_timeout',
                seconds=self._description_deadline_s,
                hash=digest,
            )
            trace.emit('image_description', result='timeout', hash=digest)
            return None
        if description:
            self._cache[(prompt_id, digest)] = description
            logger.info(
                'chat_image_description',
                chars=len(description),
                hash=digest,
                promptId=prompt_id,
            )
            trace.emit(
                'image_description',
                result='ok',
                hash=digest,
                text=description,
                promptId=prompt_id,
            )
            return description
        trace.emit('image_description', result='empty', hash=digest)
        return None

    async def _call_model(
        self,
        image_bytes: bytes,
        media_type: str,
        prompt_id: str,
    ) -> str | None:
        """构造多模态请求并消费视觉模型流式响应。"""
        try:
            encoded = base64.b64encode(image_bytes).decode('ascii')
            prompt = get_prompt(prompt_id).render()
            content = [
                {'type': 'text', 'text': prompt},
                {
                    'type': 'image_url',
                    'image_url': {'url': f'data:{media_type};base64,{encoded}', 'detail': 'low'},
                },
            ]
            generation = self._cfg.generation.vision
            trace.emit(
                'llm_request',
                messages=[{
                    'role': 'user',
                    'content': [
                        {'type': 'text', 'text': prompt},
                        {'type': 'image', 'bytes': len(image_bytes), 'detail': 'low'},
                    ],
                }],
                temperature=generation.temperature,
                maxTokens=generation.token_limit,
                renderParams={},
                **prompt_metadata(prompt_id, (prompt_id,)),
            )
            bind_render_params({})
            raw = ''
            stream = self._provider.stream(
                messages=[{'role': 'user', 'content': content}],
                temperature=generation.temperature,
                max_tokens=generation.token_limit,
                require_text=True,
            )
            async with aclosing(stream) as model_stream:
                async for chunk in model_stream:
                    if chunk.get('text'):
                        raw += chunk['text']
            description = raw.strip()
            if description:
                return description
            return None
        except LlmError as exc:
            message = str(exc)
            if 'unknown variant `image_url`' in message or 'expected `text`' in message:
                self._protocol_error = (
                    '当前视觉接口不接受图片消息块，请检查模型与接口协议'
                )
                logger.warning('chat_image_model_not_multimodal', error=self._protocol_error)
            else:
                logger.warning('chat_image_description_failed', error=message)
            return None
        except Exception as exc:
            logger.warning('chat_image_description_failed', error=str(exc))
            return None


def _image_download_headers(source: str) -> dict[str, str]:
    """为 QQ 图片 CDN 构造防盗链下载请求头。

    :param source: 图片来源 URL。
    :return: 仅当 host 属于 ``*.qpic.cn`` 时返回浏览器 UA、图片 Accept 与同域
        Referer；其他域名返回空字典，保持原有请求行为。
    副作用：只解析 URL，不发起网络请求。
    """
    parsed = urlsplit(source)
    host = (parsed.hostname or '').lower()
    if host != _QQ_IMAGE_HOST_SUFFIX and not host.endswith(f'.{_QQ_IMAGE_HOST_SUFFIX}'):
        return {}
    scheme = parsed.scheme or 'https'
    return {
        'User-Agent': _BROWSER_USER_AGENT,
        'Accept': 'image/avif,image/webp,image/apng,image/*,*/*;q=0.8',
        'Referer': f'{scheme}://{host}/',
    }


async def _read_image_source(
    source: str,
    http: httpx.AsyncClient | None = None,
) -> bytes:
    """读取 base64、本地文件或 HTTP 图片来源的原始字节。

    :param source: OneBot 图片段的 ``url`` / ``file`` 值；也兼容裸本地路径。
    :param http: 可复用的短超时 HTTP 客户端；为 ``None`` 且来源是 HTTP 时
        创建一个临时客户端。
    :return: 图片原始字节；无法读取或内容为空时返回 ``b''``。
    :raises Exception: 网络失败、状态码错误、HTTP 下载超过
        :data:`IMAGE_DOWNLOAD_TIMEOUT_S` 或文件读取失败时向上传播，由调用方决定
        按占位符处理；本函数不猜测内容。
    副作用：HTTP 来源使用调用方提供的客户端，或按下载超时创建独立客户端。
    """
    if source.startswith('base64://'):
        decoded = base64.b64decode(source[len('base64://'):])
        return decoded if isinstance(decoded, bytes) else b''
    if source.startswith('file://'):
        # Path.as_uri() 会把空格等字符转成百分号编码；先解码再交给文件系统，
        # 否则带空格的 QQ 数据目录路径无法命中本地图片。
        raw_path = unquote(source[len('file://'):])
        # OneBot 在 Windows 上常给出 file:///C:/... 形式；去掉第三根斜杠
        # 才能被 pathlib 识别为盘符路径，而不是当前盘下的 C: 目录。
        if len(raw_path) >= 3 and raw_path[0] == '/' and raw_path[2] == ':':
            raw_path = raw_path[1:]
        return Path(raw_path).read_bytes()
    if source.startswith(('http://', 'https://')):
        # qpic.cn 裸请求会被防盗链拒绝并伪报链接过期；请求头仅在 QQ CDN 域名生效，
        # 不改变其他图片源的下载行为。
        headers = _image_download_headers(source)
        try:
            # 整次下载受总截止约束，「单项最长等待」才是确定的上界：插件按它推算
            # 工具执行超时，下载拖过它会让整次工具调用被执行层截断。
            async with asyncio.timeout(IMAGE_DOWNLOAD_TIMEOUT_S):
                if http is not None:
                    response = await http.get(source, headers=headers)
                    response.raise_for_status()
                    return response.content
                async with httpx.AsyncClient(
                    timeout=IMAGE_DOWNLOAD_TIMEOUT_S, verify=shared_ssl_context(),
                ) as client:
                    response = await client.get(source, headers=headers)
                    response.raise_for_status()
                    return response.content
        except TimeoutError as exc:
            # 截止触发的 TimeoutError 不带消息，调用方的失败日志会只剩一个空串。
            raise TimeoutError(f'图片下载超过 {IMAGE_DOWNLOAD_TIMEOUT_S:g} 秒') from exc
    return Path(source).read_bytes()


def _guess_media_type(image_bytes: bytes) -> str:
    """按文件签名判断常见聊天图片 MIME，无法识别时按 JPEG 处理。

    :param image_bytes: 图片文件头至少 12 字节；空字节仍返回 ``image/jpeg``。
    :return: ``image/png``、``image/gif``、``image/webp`` 或默认 ``image/jpeg``。
    """
    if image_bytes.startswith(bytes([0x89]) + b"PNG"):
        return 'image/png'
    if image_bytes.startswith(b"GIF8"):
        return 'image/gif'
    if image_bytes.startswith(b"RIFF") and image_bytes[8:12] == b"WEBP":
        return 'image/webp'
    return 'image/jpeg'


def strip_model_markup(raw: str) -> str:
    """去掉视觉模型混进正文的思考段与控制符号。

    - 现象：部分视觉模型把 ``<|end_of_box|>``、``</think>`` 等控制符号直接写在输出
      末尾，生产库曾有 99 张表情包的标签带着这类后缀入库。
    - 原因：标签只按分隔符切分、按长度过滤，``幽默<|end_of_box|>`` 不超长即被保留。
    - 后果：带符号的标签进入向量输入与面板展示，检索词与标签不再对得上。
    """
    without_thinking = _THINK_BLOCK.sub('', raw)
    return _MODEL_MARKUP.sub('', without_thinking)


def _normalize_emoji_content(raw: str | None) -> str | None:
    """把视觉模型的画面描述收成一行，去掉控制符号并按上限截断。

    :param raw: 视觉模型原始输出；``None`` 表示调用失败。
    :return: 单行描述；去掉符号后为空时返回 ``None``。模型回答「无法判断」时原样
        保留，使该行不再被反复送去识别。
    """
    if raw is None:
        return None
    text = ' '.join(strip_model_markup(raw).split())
    if not text:
        return None
    return text[:EMOJI_CONTENT_MAX_CHARS]


def _normalize_emotion_tags(raw: str | None) -> str | None:
    """把视觉模型输出收窄为最多五个短情绪标签。"""

    if raw is None:
        return None
    normalized = strip_model_markup(raw).strip()
    if any(
        marker in normalized
        for marker in ('无法判断', '内容不清晰', '看不清', '不确定')
    ):
        return None
    parts = re.split(r'[,，、;；\n]+', normalized)
    tags: list[str] = []
    for part in parts:
        tag = part.strip().strip('[]【】。.！!？?：:')
        if not tag or len(tag) > 16 or tag in tags:
            continue
        tags.append(tag)
        if len(tags) == 5:
            break
    return ','.join(tags) if tags else None
