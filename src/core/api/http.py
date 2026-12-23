"""提供主体后端的 HTTP API 路由和请求模型。

路由覆盖登录会话、桌面及平台入站消息、聊天控制、前台活动、截图、日记、
观测面板和运行追踪；鉴权依赖来自 `src.core.api.auth`，业务状态通过模块级
`app_state` 连接到聊天、注册表、感知和语音服务。
"""

from __future__ import annotations

from ipaddress import ip_address
from typing import Any, Dict, List, Literal

from fastapi import APIRouter, Cookie, Depends, Header, HTTPException, Query, Request, Response, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

import asyncio
import sqlite3

from .auth import (
    SESSION_COOKIE_NAME,
    create_session,
    extract_bearer,
    require_token,
    revoke_session,
    verify_session,
    verify_token,
)
from .state import app_state   # 全局服务状态

from src.core.agent.action_protocol import ActionDecisionEvent, GateInputFacts
from src.core.agent.conversation_gate import GateRequest, decide_disposition, mentions_bot_name
from src.core.agent.expression import MIN_POOL_CANDIDATES
from src.core.agent.jargon import jargon_use_enabled, set_jargon_use
from src.core.agent.jargon_mine import COMPLETE_SIGHTINGS
from src.core.runtime.clock import now as current_time
from src.core.logging.console_layout import print_box
from src.core.db.connection import get_db, run_in_thread
from src.core.logging.logger import get_logger
from src.core.llm_models.usage import usage_ledger
from src.core.llm_models.usage_stats import model_prices, summarize_usage
from src.core.commands import dispatch_developer_command, registered_commands
from src.core.config.loader import ConfigApplicationError, get_config, reload_config
from src.core.memory.association import EDGE_HALF_LIFE_HOURS, HOPS, SPREAD_LIMIT, spread
from src.core.memory import tuning
from src.core.memory import import_center
from src.core.memory import curate
from src.core.memory.decay import retention
from src.core.observe import events as trace
from src.core.observe.events import enter_stage
from src.core.observe.source import source_label
from src.core.observe.stages import GATED, RECEIVED
from src.core.observe.store import current_stages, event_store, search_events
from src.core.platform_io.forward import forward_tree_from_payload
from src.core.platform_io.group_history import SharedGroupHistory
from src.core.platform_io.types import InboundMessage, OutboundMessage, VideoSource
from src.core.prompts.registry import (
    delete_prompt_override,
    list_prompts,
    prompt_detail,
    prompt_history,
    update_prompt,
)
from src.core.services.media.chat_image import merge_image_descriptions
from src.core.services.dev.prompt_records import (
    RecordsDisabled,
    list_records as list_prompt_records,
    list_tasks as list_record_tasks,
    read_record as read_prompt_record,
)
from src.core.services.dev.replay import replay_event, replay_task_for_seq
from src.core.services.console.trace_console import render_action_decision

logger = get_logger(__name__)
router = APIRouter()


class VideoSourceBody(BaseModel):
    """一个视频段的下载来源；``url`` 或 ``file`` 缺失时留空串以对齐 [视频] 占位。"""

    model_config = ConfigDict(extra='forbid')

    url: str = ''
    file: str = ''


def _video_source_tuple(body: 'PlatformInboundBody') -> tuple[VideoSource, ...]:
    """把入站报文里的视频来源规范成 ``VideoSource`` 序列，空项保留以对齐占位。

    :param body: 平台适配器提交的入站消息体。
    :return: 与 ``video_sources`` 等长的来源序列，逐项去除首尾空白。
    副作用：无。
    """
    return tuple(
        VideoSource(url=source.url.strip(), file=source.file.strip())
        for source in body.video_sources
    )


class PlatformInboundBody(BaseModel):
    """平台适配器提交的一条完整入站消息。"""

    model_config = ConfigDict(extra='forbid')

    platform: str
    stream_kind: Literal['direct', 'group'] = Field(alias='streamKind')
    stream_external_id: str = Field(alias='streamExternalId')
    sender_external_id: str = Field(alias='senderExternalId')
    sender_nickname: str = Field(alias='senderNickname')
    sender_group_card: str = Field(alias='senderGroupCard')
    bot_name: str | None = Field(default=None, alias='botName')
    text: str
    # 正文中用户亲手输入的部分。适配器会把引用摘要、提及显示名、卡片与转发预览
    # 渲染进 text，这些转述里的 Bot 名字不是用户喊出的称呼，名字匹配只读本字段；
    # 未提交表示 text 里没有合成内容，名字匹配读 text。
    bot_account: str = Field(default='', alias='botAccount')
    authored_text: str | None = Field(default=None, alias='authoredText')
    mentioned_me: bool = Field(alias='mentionedMe')
    # 平台消息编号。允许为空：戳一戳这类 notice 通道在协议上就没有消息编号，
    # 下游引用逻辑已按「不带编号的通道」处理，不会拿内部 ID 冒充平台编号发出去。
    external_message_id: str = Field(alias='externalMessageId')
    # 本条是「有人戳了 Bot」。戳一戳没有正文也没有 @，正文里没有任何门控能识别的
    # 信号，因此由适配器把这件事作为独立事实提交，门控据此抬入 DELIBERATE。
    poked_me: bool = Field(default=False, alias='pokedMe')
    # 本条是「有人给 Bot 发的消息贴了表情回应」。与戳一戳同口径：只抬入
    # DELIBERATE，绝不 FORCE——群里贴表情非常频繁，每次都唤醒会造成大量
    # 无意义回合。
    emoji_liked_me: bool = Field(default=False, alias='emojiLikedMe')
    # 本条是「有人回复了 Bot 自己发的消息」。被引用消息的发送者是不是 Bot
    # 由适配器查询后给出；与 @、叫名字同口径，抬入 DELIBERATE 且不受回复
    # 频率硬上限约束。
    replied_to_me: bool = Field(default=False, alias='repliedToMe')
    quoted_ids: List[str] = Field(default_factory=list, alias='quotedIds')
    image_sources: List[str] = Field(default_factory=list, alias='imageSources')
    emoji_sources: List[str] = Field(default_factory=list, alias='emojiSources')
    emoji_sub_types: List[int] = Field(default_factory=list, alias='emojiSubTypes')
    # 视频段来源；元素为 {url, file}，顺序与正文 [视频] 占位符一致，空列表不发送。
    video_sources: List['VideoSourceBody'] = Field(default_factory=list, alias='videoSources')
    forward_messages: List[Dict[str, Any]] = Field(
        default_factory=list,
        alias='forwardMessages',
    )
    shared_group_history: SharedGroupHistory | None = Field(default=None, alias='sharedGroupHistory')
    # 旧协议字段：已下载的 Base64 附件；新适配器只应提交 imageSources。
    images: List[InboundImageBody] = Field(default_factory=list, alias='imageSegments')

    @field_validator('image_sources', 'emoji_sources')
    @classmethod
    def _normalize_image_sources(cls, values: List[str]) -> List[str]:
        """规范图片来源字符串，空项保留以对齐正文占位符。

        :param values: 适配器提交的来源串列表。
        :return: 逐项转字符串并去除首尾空白后的列表。
        """
        return [str(value).strip() for value in values]

    @field_validator('emoji_sub_types')
    @classmethod
    def _validate_emoji_sub_types(cls, values: List[int]) -> List[int]:
        """拒绝普通图片子类型，保证后续登记内容都可作为表情包发送。

        :param values: 适配器提交的表情包子类型整数列表。
        :return: 原样返回；含布尔、负数或普通图片子类型（0/4/9）时抛错。
        :raises ValueError: 任一元素不是合法的表情包子类型。
        """

        if any(
            isinstance(value, bool) or value < 0 or value in {0, 4, 9}
            for value in values
        ):
            raise ValueError('emojiSubTypes 必须只包含表情包子类型整数')
        return values

    @field_validator('forward_messages')
    @classmethod
    def _validate_forward_messages(
        cls,
        values: List[Dict[str, Any]],
    ) -> List[Dict[str, Any]]:
        """在进入业务副作用前严格验证每棵合并转发消息树。

        :param values: 适配器提交的合并转发消息载荷列表。
        :return: 原样返回；任一棵树结构非法时整批拒绝。
        :raises ValueError: 非法载荷的下标与原因。
        """
        for index, payload in enumerate(values):
            try:
                forward_tree_from_payload(payload)
            except ValueError as exc:
                raise ValueError(
                    f'forwardMessages[{index}] 结构非法：{exc}'
                ) from exc
        return values

    @model_validator(mode='after')
    def _validate_emoji_metadata_alignment(self) -> 'PlatformInboundBody':
        """保证每个表情包来源都携带同位置的 ``sub_type``。"""

        if len(self.emoji_sources) != len(self.emoji_sub_types):
            raise ValueError('emojiSources 与 emojiSubTypes 数量必须一致')
        return self

    @field_validator(
        'platform',
        'stream_external_id',
        'sender_external_id',
        'sender_nickname',
        'text',
    )
    @classmethod
    def _require_text(cls, value: str) -> str:
        """去除字符串首尾空白并拒绝空字符串字段。

        :param value: Pydantic 待校验的字符串字段。
        :return: 去除首尾空白后的非空字符串。
        :raises ValueError: 规范化结果为空。
        副作用：不修改原字符串或模型状态。
        """
        value = value.strip()
        if not value:
            raise ValueError('字符串字段不能为空')
        return value

    @field_validator('sender_group_card')
    @classmethod
    def _normalize_group_card(cls, value: str) -> str:
        """规范化群名片，允许其为空。

        :param value: 原始群名片字符串。
        :return: 去除首尾空白后的字符串。
        副作用：不执行外部查询。
        """
        return value.strip()

    @field_validator('bot_name')
    @classmethod
    def _require_optional_bot_name(cls, value: str | None) -> str | None:
        """校验可选的 Bot 名称，区分缺失和空白配置。

        :param value: 入站请求中的 Bot 名称，可以为 `None`。
        :return: `None` 或去除首尾空白后的非空名称。
        :raises ValueError: 显式提供但只包含空白的名称。
        副作用：不修改请求对象。
        """
        if value is None:
            return None
        normalized = value.strip()
        if not normalized:
            raise ValueError('botName 不能为空字符串')
        return normalized


class InboundImageBody(BaseModel):
    """平台适配器随入站消息提交的普通图片附件。"""

    model_config = ConfigDict(extra='forbid')

    sha256: str = ''
    data: str = ''
    mime: str = 'image/jpeg'

    @field_validator('mime')
    @classmethod
    def _normalize_mime(cls, value: str) -> str:
        """规范化图片 MIME 类型，空白值回退默认 JPEG。

        :param value: 适配器提交的 MIME 字符串。
        :return: 去除首尾空白后的 MIME；空白时返回 ``image/jpeg``。
        """
        value = value.strip()
        return value or 'image/jpeg'


class PlatformIdentityLinkBody(BaseModel):
    """平台适配器启动时，把已声明的 owner 身份绑定到既有 person。"""

    model_config = ConfigDict(extra='forbid')

    platform: Literal['qq']
    external_id: str = Field(alias='externalId')
    display_name: str = Field(alias='displayName')

    @field_validator('external_id')
    @classmethod
    def _require_qq(cls, value: str) -> str:
        """规范化并校验 owner 的 QQ identity 外部 ID。

        :param value: 平台提交的外部身份标识。
        :return: 去除首尾空白后的数字字符串。
        :raises ValueError: 标识为空或含非数字字符。
        副作用：不查询平台，也不修改模型外的身份数据。
        """
        value = value.strip()
        if not value or not value.isdigit():
            raise ValueError('QQ identity 必须是非空数字')
        return value

    @field_validator('display_name')
    @classmethod
    def _require_display_name(cls, value: str) -> str:
        """规范化 owner identity 的显示名称。

        :param value: 平台提交的显示名称。
        :return: 去除首尾空白后的非空字符串。
        :raises ValueError: 名称为空或只包含空白。
        副作用：不执行身份写入。
        """
        value = value.strip()
        if not value:
            raise ValueError('字符串字段不能为空')
        return value


class WebLoginBody(BaseModel):
    """浏览器登录页提交的一次性后端 token。"""

    model_config = ConfigDict(extra='forbid')

    token: str

    @field_validator('token')
    @classmethod
    def _require_token(cls, value: str) -> str:
        """去除登录 token 首尾空白并拒绝空值。

        :param value: 浏览器登录请求中的 token。
        :return: 去除首尾空白后的 token。
        :raises ValueError: token 为空。
        副作用：不执行 token 比较。
        """
        value = value.strip()
        if not value:
            raise ValueError('token 不能为空')
        return value


class PromptWriteBody(BaseModel):
    """提示词编辑器提交的完整模板文本。"""

    model_config = ConfigDict(extra='forbid')

    content: str


class ReplayBody(BaseModel):
    """单次隔离重放请求。"""

    model_config = ConfigDict(extra='forbid')

    seq: int = Field(ge=1)


def _require_loopback(request: Request) -> None:
    """拒绝来自非回环地址的提示词写请求。

    :param request: FastAPI 请求对象。
    :raises fastapi.HTTPException: 客户端地址缺失、非法或不是回环地址时返回 403。
    副作用：仅读取连接地址。
    """
    host = request.client.host if request.client is not None else ''
    try:
        loopback = ip_address(host).is_loopback
    except ValueError:
        loopback = False
    if not loopback:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail='提示词编辑仅允许从本机回环地址访问',
        )


def _auth(
    authorization: str | None = Header(default=None),
    session_token: str | None = Cookie(default=None, alias=SESSION_COOKIE_NAME),
) -> None:
    """作为 FastAPI 依赖校验 Bearer 或 HttpOnly Cookie 鉴权。

    :param authorization: 可选 Authorization 请求头，由 FastAPI 注入。
    :param session_token: 可选会话 Cookie，由 FastAPI 注入。
    :return: 鉴权通过时返回 `None`。
    :raises fastapi.HTTPException: 两种凭据都无法通过校验时返回 401。
    副作用：只读取请求凭据，不修改会话状态。
    """
    require_token(authorization, session_token)


@router.get("/health")
async def health() -> dict:
    """返回不需要鉴权的进程存活探针。

    :return: 固定返回 `{'ok': True}` 的 JSON 可序列化字典。
    副作用：不访问服务状态或外部系统。
    """
    return {"ok": True}


def _panel_capabilities() -> dict:
    """仅在登录成功后返回本机启用的可选页面，普通实例维持原响应。"""
    return {'developerCommands': True} if app_state.developer_config.enabled else {}


@router.post('/auth/auto', dependencies=[Depends(_require_loopback)])
async def web_auto_login(response: Response) -> dict:
    """本机浏览器免手输 token：回环地址直接创建登录会话。

    :param response: FastAPI 注入的响应对象，用于写入会话 Cookie。
    :return: 登录结果及已启用的可选页面。
    副作用：在响应上设置 HttpOnly 会话 Cookie 并禁用缓存。
    """
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=create_session(),
        httponly=True,
        samesite='strict',
        path='/',
    )
    response.headers['Cache-Control'] = 'no-store'
    return {'ok': True, **_panel_capabilities()}


@router.post('/runtime/shutdown', dependencies=[Depends(_auth), Depends(_require_loopback)])
async def runtime_shutdown() -> JSONResponse:
    """请求后端进程优雅退出；无 server 句柄（测试挂载场景）时返回 503。

    置位 ``should_exit`` 后 uvicorn 走与 SIGINT 完全相同的优雅路径：停监听、
    对在飞请求只关 keep-alive 并等其完成、跑 lifespan 逆序关闭链后以 0 退出。
    因此本响应仍能正常发出，调用方只需等待进程退出。

    本进程是应用入口：退出前会先收走 QQ 适配器与桌面外壳，整套应用一起结束。
    """
    server = app_state.uvicorn_server
    if server is None:
        return JSONResponse({'detail': '关机句柄未注入'}, status_code=503)
    logger.info('shutdown_requested')
    server.should_exit = True
    return JSONResponse({'ok': True})


@router.post('/system/restart', dependencies=[Depends(_auth), Depends(_require_loopback)])
async def system_restart() -> dict:
    """重启当前 Python 后端进程；退出后由入口重新执行自己。

    与 ``/runtime/shutdown`` 同一条优雅路径，差别只在多置位一个标记：入口反转后
    没有外部监护者会重新拉起进程，``src.main`` 在服务器退出后读这个标记决定是关机
    还是重新执行。QQ 适配器与桌面外壳随本进程一起收走，并由新进程重新拉起。
    """
    server = app_state.uvicorn_server
    if server is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail='关机句柄未注入',
        )
    logger.info('restart_requested')
    app_state.restart_requested = True
    server.should_exit = True
    return {'ok': True}


@router.post('/auth/login')
async def web_login(body: WebLoginBody, response: Response) -> dict:
    """校验浏览器提交的 token，并写入 HttpOnly 会话 Cookie。

    :param body: 包含用户输入认证 token 的请求模型。
    :param response: FastAPI 响应对象，用于设置会话 Cookie 和禁止缓存。

    :return: 登录结果及已启用的可选页面。

    :raises fastapi.HTTPException: token 不匹配当前进程 token 时返回 401。

    副作用：
        在响应中写入 ``yueli_session`` HttpOnly、Strict Cookie；浏览器脚本无法读取
        Cookie，响应同时设置 ``Cache-Control: no-store``。
    """
    if not verify_token(body.token):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail='token 不正确')
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=create_session(),
        httponly=True,
        samesite='strict',
        path='/',
    )
    response.headers['Cache-Control'] = 'no-store'
    return {'ok': True, **_panel_capabilities()}


@router.post('/auth/logout')
async def web_logout(
    response: Response,
    session_token: str | None = Cookie(default=None, alias=SESSION_COOKIE_NAME),
) -> dict:
    """作废当前浏览器会话并清除会话 Cookie。

    :param response: FastAPI 响应对象，用于清除会话 Cookie。
    :param session_token: 当前浏览器提交的会话凭据。
    :return: ``{'ok': True}``。
    :raises fastapi.HTTPException: Cookie 缺失或会话已经失效时返回 401。
    副作用：仅撤销当前会话，不影响其他浏览器会话或后端主 token。
    """
    if not revoke_session(session_token or ''):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail='认证失败')
    response.delete_cookie(key=SESSION_COOKIE_NAME, path='/', samesite='strict')
    response.headers['Cache-Control'] = 'no-store'
    return {'ok': True}


@router.get('/auth/session')
async def web_session(
    authorization: str | None = Header(default=None),
    session_token: str | None = Cookie(default=None, alias=SESSION_COOKIE_NAME),
) -> dict:
    """返回当前请求是否已通过 Bearer 或会话 Cookie 鉴权。

    :param authorization: 可选 Authorization 请求头，由 FastAPI 注入。
    :param session_token: 可选 HttpOnly 会话 Cookie，由 FastAPI 注入。

    :return: 包含 ``authenticated`` 布尔字段的字典；不返回 token 或观察数据。

    副作用：
        仅读取请求凭据，不修改会话状态。
    """
    authenticated = (
        verify_token(extract_bearer(authorization))
        or verify_session(session_token or '')
    )
    if not authenticated:
        return {'authenticated': False}
    return {'authenticated': True, **_panel_capabilities()}


@router.get('/runtime/health', dependencies=[Depends(_auth)])
async def runtime_health() -> dict:
    """在 Electron 连接独立后端前确认认证链路和进程实例可达。

    :return: 固定返回 ``{'ok': True}``。

    :raises fastapi.HTTPException: 鉴权依赖未通过时由 ``_auth`` 返回 401。

    副作用：
        不读取业务状态，不执行外部 I/O；路由级鉴权已先验证当前 token。
    """
    return {'ok': True}


@router.get('/api/developer/commands', dependencies=[Depends(_auth)])
async def developer_commands() -> dict:
    """返回开发者命令通道状态与只读注册目录。

    :return: 当前开关、统一 owner 要求和注册命令的展示字段。
    副作用：不执行命令，不读取命令输出，不修改注册表或配置。
    """
    if not app_state.developer_config.enabled:
        raise HTTPException(status_code=404, detail='页面不存在')
    return {
        'enabled': True,
        'ownerRequired': True,
        'commands': [
            {
                'name': item.name,
                'pattern': item.pattern,
                'description': item.description,
                'ownerRequired': item.owner_required,
            }
            for item in registered_commands()
        ],
    }


@router.post("/chat/send", dependencies=[Depends(_auth)])
async def chat_send(request: Request) -> JSONResponse:
    """接收桌面端聊天文本并把它提交给当前桌面 stream。

    :param request: FastAPI 请求对象；JSON body 需要包含字符串字段 `text`。
    :return: 明确表示消息是否进入缓冲的 JSON 响应。
    :raises Exception: 请求体不是合法 JSON，或聊天服务发送失败时传播原始异常。
    副作用：读取注册表桌面上下文并将非空消息放入聊天缓冲区。
    """
    body = await request.json()
    text = str(body.get("text", "")).strip()
    if not text or app_state.chat is None or app_state.registry is None:
        return JSONResponse({'accepted': False})
    context = app_state.registry.desktop_context()
    await app_state.chat.send(InboundMessage(text=text, context=context))
    return JSONResponse({'accepted': True})


@router.post('/platform/inbound', dependencies=[Depends(_auth)])
async def platform_inbound(body: PlatformInboundBody) -> JSONResponse:
    """接收平台入站消息，完成 stream/person 归属解析和回复门控后提交聊天服务。

    :param body: 已通过 Pydantic 校验的平台入站消息，包含平台、会话、发送者和正文信息。

    :return: JSON 响应；服务未初始化时返回 503，门控拒绝时返回 ``accepted=False``，
        接受时返回 stream ID 与门控原因；消息入缓冲时尚未创建回合。

    :raises fastapi.HTTPException: 路由鉴权失败时由依赖项返回 401。
    :raises ValueError: 注册表归属解析、记忆查询或聊天服务发现输入不一致时抛出。
    :raises Exception: 聊天轮次创建或持久化失败且未被服务层处理时传播。

    副作用：
        可能创建或更新人物、身份和 stream，写入接收/门控观测事件，记录被拒消息，
        或启动一轮聊天生成；接受的消息如带 ``imageSources``，只先以 ``[图片]``
        占位符落库并创建后台描述任务，不在此请求内下载图片。
    """
    # 服务未完成装配时返回 503，避免把平台消息误判为已处理。
    if app_state.chat is None or app_state.registry is None:
        return JSONResponse(
            {'detail': '对话服务未初始化'},
            status_code=503,
        )

    now = current_time()
    # 归属解析必须先于门控，后续 trace、记忆和出站路由都依赖稳定 stream/person 引用。
    context = app_state.registry.resolve_inbound(
        platform=body.platform,
        stream_kind=body.stream_kind,
        stream_external_id=body.stream_external_id,
        sender_external_id=body.sender_external_id,
        sender_nickname=body.sender_nickname,
        sender_group_card=body.sender_group_card,
        first_seen_at=now,
    )
    if app_state.register_platform_stream is not None:
        app_state.register_platform_stream(context.stream)
    # 命令在归属解析之后、任何回复门控与管线观测之前截断。命中后直接走平台
    # broker，不进聊天缓冲、不发 user_input、不创建回合；成功回复仅补入历史。
    command = await dispatch_developer_command(
        enabled=app_state.developer_config.enabled,
        text=body.text,
        context=context,
        registry=app_state.registry,
    )
    if command is not None:
        if app_state.broker is None:
            raise RuntimeError('开发者命令通道缺少平台出站 broker')
        await app_state.broker.dispatch(OutboundMessage(
            stream=context.stream,
            segments=[command.text],
            image_refs=command.image_refs,
        ))
        if command.succeeded:
            # 投递失败会在上方抛出，处理器错误提示也不记入历史。两条普通角色消息
            # 只在成功直投后顺序落库，让后续对话、抽取与摘要都能看到先问后答。
            user_message_id = app_state.chat.memory.append_message(
                stream_id=context.stream.id,
                sender_person_id=context.person.id,
                role='user',
                content=body.text,
                now=now,
                external_message_id=body.external_message_id,
                source=context,
            )
            assistant_message_id = app_state.chat.memory.append_message(
                stream_id=context.stream.id,
                sender_person_id=None,
                role='assistant',
                content=command.text,
                now=max(now, current_time()),
            )
            logger.info(
                'developer_command_executed',
                command=command.command,
                stream_id=context.stream.id,
                user_message_id=user_message_id,
                assistant_message_id=assistant_message_id,
            )
        return JSONResponse({
            'streamId': context.stream.id,
            'accepted': True,
            'reason': 'developer_command',
            'command': command.command,
        })

    forward_messages = tuple(
        forward_tree_from_payload(payload) for payload in body.forward_messages
    )
    stream_name = source_label(
        context.stream,
        direct_name=context.identity.display_name if context.identity is not None else '',
    )
    enter_stage(
        RECEIVED, context.stream.id, stream_name, body.text[:40],
    )
    group_chat = app_state.group_chat_config
    reply_count = 0
    last_bot_reply_elapsed_ms: int | None = None
    current_topic_available = False
    if context.stream.kind == 'group':
        # 频率窗口只统计当前 group stream 的助手消息，不跨群或跨平台共享配额。
        reply_count = app_state.chat.memory.assistant_reply_count_since(
            context.stream.id,
            now - group_chat.reply_window_minutes * 60_000,
        )
        last_bot_reply_at = app_state.chat.memory.last_assistant_reply_at(context.stream.id)
        if last_bot_reply_at is not None:
            last_bot_reply_elapsed_ms = now - last_bot_reply_at
            current_topic_available = app_state.chat.topic_still_hers(
                context.stream.id, last_bot_reply_at,
            )
    # 文本称呼只读取 bot.toml；协议登录昵称仅用于上下文展示，不能旁路配置触发回合。
    bot_names = app_state.chat.bot_names()
    sleep = app_state.chat.current_sleep()
    asleep = sleep.asleep
    # poke 正文由适配器合成，里面的 Bot 名字不是用户说出的点名信号，不能参与匹配。
    # 引用摘要「[回复 月璃：…]」同理：摘要带着被引用者名字与原文，只能匹配用户
    # 亲手写的部分，否则引用她的消息一律算叫了名字，引用第三人一句带她名字的话
    # 也会越过回复频率上限。
    # 名称匹配也只在群聊门控中有意义；直接对话不读取名称，避免空名称配置报错。
    name_mentioned = (
        mentions_bot_name(
            body.text if body.authored_text is None else body.authored_text,
            bot_names,
        )
        if context.stream.kind == 'group' and not body.poked_me
        else False
    )
    pokes_in_window = (
        app_state.chat.record_poke_arrival(context.stream.id, now)
        if body.poked_me
        else 0
    )
    # 跟进窗口只对她最近一次生效回合回应过的人放行，与批次门控读同一份事实。
    from_recent_partner = app_state.chat.is_recent_partner(
        context.stream.id, context.person.id,
    )
    regex_rule_matched = (
        not body.poked_me and app_state.chat.regex_rule_matches(context, body.text)
    )
    follow_up_allowed = app_state.chat.group_follow_up_allowed(
        context.stream.id, body.text, reply_count, last_bot_reply_elapsed_ms,
    )
    gate_result = decide_disposition(GateRequest(
        stream_kind=context.stream.kind,
        mentioned_me=body.mentioned_me,
        name_mentioned=name_mentioned,
        sleep_level=sleep.level,
        at_mention_must_reply=app_state.chat.at_mention_must_reply,
        replies_in_window=reply_count,
        max_replies_in_window=group_chat.max_replies_in_window,
        last_bot_reply_elapsed_ms=last_bot_reply_elapsed_ms,
        current_topic_available=current_topic_available,
        poked_me=body.poked_me,
        pokes_in_window=pokes_in_window,
        emoji_liked_me=body.emoji_liked_me,
        reply_to_bot=body.replied_to_me,
        # 入口与批次两个门控必须读同一份跟进事实，否则 reply_gate 审计事件报告的
        # 门控态会与真正生效的批次判定不一致，现场无法据事件还原真实路径。
        follow_up_declined=app_state.chat.follow_up_declined(context.stream.id),
        from_recent_partner=from_recent_partner,
        follow_up_allowed=follow_up_allowed,
        regex_rule_matched=regex_rule_matched,
    ))
    plain_group_deferred = (
        context.stream.kind == 'group'
        and gate_result.disposition == 'drop'
        and gate_result.reason_codes == ('attention_filtered',)
        and app_state.chat.conversation_trigger_mode != 'signal'
        and app_state.chat.extended_trigger_enabled(context)
    )
    trace.emit(
        'reply_gate',
        streamId=context.stream.id,
        personId=context.person.id,
        text=body.text,
        botNames=list(bot_names),
        accepted=gate_result.disposition != 'drop' or plain_group_deferred,
        reason=(
            'deferred_to_trigger_mode'
            if plain_group_deferred
            else gate_result.reason_codes[0]
        ),
        asleep=asleep,
        sleepLevel=sleep.level,
        mentionedMe=body.mentioned_me,
        nameMentioned=name_mentioned,
        regexRuleMatched=regex_rule_matched,
        pokedMe=body.poked_me,
        pokesInWindow=pokes_in_window,
        replyToBot=body.replied_to_me,
        repliesInWindow=reply_count,
        maxRepliesInWindow=group_chat.max_replies_in_window,
        naturalReplyElapsedMs=last_bot_reply_elapsed_ms,
        fromRecentPartner=from_recent_partner,
        followUpAllowed=follow_up_allowed,
        **gate_result.as_trace(),
    )
    if gate_result.disposition == 'drop' and not plain_group_deferred:
        reason = gate_result.reason_codes[0]
        # 静默消息仍写入历史和观察事件，确保下一轮上下文知道该消息已经出现。
        enter_stage(
            GATED, context.stream.id, stream_name,
            f'未回复：{reason}',
        )
        message_id = await app_state.chat.record_silent_inbound(
            InboundMessage(
                text=body.text,
                context=context,
                mentioned_me=body.mentioned_me,
                external_message_id=body.external_message_id,
                bot_name=body.bot_name,
                image_sources=tuple(body.image_sources),
                emoji_sources=tuple(body.emoji_sources),
                emoji_sub_types=tuple(body.emoji_sub_types),
                video_sources=_video_source_tuple(body),
                forward_messages=forward_messages,
                replied_to_me=body.replied_to_me,
                quoted_ids=tuple(body.quoted_ids),
                name_mentioned=name_mentioned,
            ),
            reason,
        )
        # DROP 不调用模型，但必须落一条可审计行动事件，回答「代码根本没让 Bot 考虑」。
        gate_event = ActionDecisionEvent(
            turn_id=None,
            snapshot_id=f'gate-{message_id}',
            turn_message_watermark=message_id,
            gate_inputs=GateInputFacts(
                stream_kind=context.stream.kind,
                mentioned_me=body.mentioned_me,
                name_mentioned=name_mentioned,
                must_reply=False,
                asleep=asleep,
                rate_limited=reason == 'rate_limited',
                recent_bot_replies=reply_count,
                candidate_message_ids=(message_id,),
                selectable_message_ids=(),
                reply_to_bot=body.replied_to_me,
                regex_rule_matched=regex_rule_matched,
            ),
            gate_disposition=gate_result.disposition,
            gate_reason_codes=gate_result.reason_codes,
            available_actions=(),
            decision=None,
            event_status='gate_dropped',
        )
        trace.emit('action_decision', **gate_event.to_dict())
        if reason == 'deep_sleep':
            await app_state.chat.send_deep_sleep_notice(context)
        return JSONResponse({
            'streamId': context.stream.id,
            'accepted': False,
            'reason': reason,
        })

    # 浅睡只被直接冲着她来的交互唤醒，真实 @ 不受 @必回开关影响。
    # 深睡已在上游 DROP，名字命中或戳一戳不能旁路该边界。
    if sleep.level == 'light' and gate_result.disposition != 'drop':
        app_state.chat.wake_from_inbound(now)

    image_sources = tuple(body.image_sources)
    emoji_sources = tuple(body.emoji_sources)
    emoji_sub_types = tuple(body.emoji_sub_types)
    legacy_attachments = [image.model_dump() for image in body.images]
    if legacy_attachments and not image_sources:
        # 兼容旧协议：已带 Base64 的入站消息只能同步描述，新适配器不再走此分支。
        descriptions = await app_state.chat.describe_inbound_images(legacy_attachments)
        outbound_text = merge_image_descriptions(body.text, descriptions)
    else:
        # 新协议：先以 [图片] 占位符接收落库并返回，下载和 VLM 描述
        # 由聊天服务的后台任务完成，不阻塞 NapCat 的串行入站循环。
        outbound_text = body.text

    await app_state.chat.send(InboundMessage(
        text=outbound_text,
        context=context,
        mentioned_me=body.mentioned_me,
        external_message_id=body.external_message_id,
        bot_name=body.bot_name,
        image_sources=image_sources if not legacy_attachments else (),
        emoji_sources=emoji_sources,
        emoji_sub_types=emoji_sub_types,
        video_sources=_video_source_tuple(body),
        forward_messages=forward_messages,
        poked_me=body.poked_me,
        pokes_in_window=pokes_in_window,
        replied_to_me=body.replied_to_me,
        quoted_ids=tuple(body.quoted_ids),
        name_mentioned=name_mentioned,
        authored_text=body.authored_text,
        bot_account=body.bot_account,
        shared_group_history=body.shared_group_history,
    ))
    return JSONResponse({
        'streamId': context.stream.id,
        'accepted': True,
        'reason': (
            'deferred_to_trigger_mode'
            if plain_group_deferred
            else gate_result.reason_codes[0]
        ),
    })


class GroupBackfillMessageBody(BaseModel):
    """一条只观察不回复的群历史消息。"""

    model_config = ConfigDict(extra='forbid')

    external_message_id: str = Field(alias='externalMessageId')
    message_seq: int = Field(default=0, alias='messageSeq')
    created_at: int = Field(default=0, alias='createdAt')
    sender_external_id: str = Field(alias='senderExternalId')
    sender_nickname: str = Field(alias='senderNickname')
    sender_group_card: str = Field(default='', alias='senderGroupCard')
    text: str
    mentioned_me: bool = Field(default=False, alias='mentionedMe')


class GroupBackfillBody(BaseModel):
    """NapCat 启动/重连后提交的群历史回填批次。"""

    model_config = ConfigDict(extra='forbid')

    platform: str
    stream_external_id: str = Field(alias='streamExternalId')
    messages: List[GroupBackfillMessageBody]


class PlatformTypingBody(BaseModel):
    """平台适配器上报的一条「对方正在输入」通知。"""

    model_config = ConfigDict(extra='forbid')

    platform: str
    stream_kind: Literal['direct', 'group'] = Field(alias='streamKind')
    stream_external_id: str = Field(alias='streamExternalId')
    sender_external_id: str = Field(alias='senderExternalId')


class PlatformCapabilitiesBody(BaseModel):
    """平台适配器在每次连接成功后上报的协议端实测能力。

    每连接一次上报一次、整体替换：协议端的能力会随其自身状态变化（例如发包组件
    与客户端版本不匹配时戳一戳整体失效），沿用上一次连接的结论会让已经失效的动作
    继续进入动作集，现场表现为她反复选中一个执行不了的动作。
    """

    model_config = ConfigDict(extra='forbid')

    platform: str
    # 上报者的插件标识，只用于落账与排障，不参与能力判定。
    adapter_id: str = Field(alias='adapterId')
    capabilities: List[str]


class PlatformGroupDisplayNameBody(BaseModel):
    """QQ 适配器拉到群信息后回传的一条 stream 可读名称。"""

    model_config = ConfigDict(extra='forbid')

    platform: Literal['qq']
    stream_external_id: str = Field(alias='streamExternalId')
    display_name: str = Field(alias='displayName')

    @field_validator('stream_external_id', 'display_name')
    @classmethod
    def _require_text(cls, value: str) -> str:
        """去除首尾空白并拒绝无法落库或展示的空值。

        :param value: Pydantic 待校验的字符串字段。
        :return: 去除首尾空白后的非空字符串。
        :raises ValueError: 规范化结果为空。
        """

        normalized = value.strip()
        if not normalized:
            raise ValueError('群标识与群名称不能为空')
        return normalized


class PlatformSendResultBody(BaseModel):
    """只接收协议执行结果，正文由主体按本地原始分段还原。"""

    model_config = ConfigDict(extra='forbid')

    stream_id: int = Field(alias='streamId', gt=0)
    turn_id: int = Field(alias='turnId', gt=0)
    receipt_id: str = Field(alias='receiptId', pattern=r'^[0-9a-f]{32}$')
    sent: int = Field(ge=0, strict=True)
    error: str = ''


@router.post('/platform/delivery/result', dependencies=[Depends(_auth)])
async def platform_send_result(body: PlatformSendResultBody) -> JSONResponse:
    """拒绝迟到、重复或会话不匹配的回执，永不据此重新发送。"""
    if app_state.chat is None or not app_state.chat.confirm_send(
        body.stream_id, body.turn_id, body.receipt_id, body.sent, body.error,
    ):
        raise HTTPException(status_code=409, detail='找不到对应的待确认投递或回执无效')
    return JSONResponse({'accepted': True})


class PlatformDeliveryFailureBody(BaseModel):
    """平台适配器上报的一次出站动作在协议端的失败。

    主体的投递回执只证明出站报文送到了适配器，真正的平台调用在适配器进程里才
    发出。没有这条回报时，协议端拒绝只留在适配器日志里，主体侧照常记
    outbound_delivered，控制台显示动作成功——现场表现为「她做了动作但对方什么
    都没收到」，且无法从账本查出。
    """

    model_config = ConfigDict(extra='forbid')

    platform: str
    stream_id: int = Field(alias='streamId')
    # 发起该投递的回合编号；0 表示投递没有回合上下文（如后台补发）。
    turn_id: int = Field(default=0, alias='turnId')
    action: Literal['send', 'react', 'poke']
    # 目标平台标识（QQ 号或消息编号）；发消息一类没有单独目标时为空串。
    target: str = ''
    error: str


@router.post('/platform/typing', dependencies=[Depends(_auth)])
async def platform_typing(body: PlatformTypingBody) -> JSONResponse:
    """接收对方正在输入的通知，交由聊天服务判断是否据此开口。

    协议端在对方打字期间会反复推送该通知，因此本路由必须保持廉价：只做归属
    解析并交给聊天服务，是否开口、开口说什么全部由服务层与模型决定。

    :param body: 已通过 Pydantic 校验的输入状态通知。
    :return: JSON 响应；服务未初始化时返回 503，其余情况返回是否触发了发言。
    :raises fastapi.HTTPException: 路由鉴权失败时由依赖项返回 401。
    :raises ValueError: 注册表归属解析输入不一致时抛出。
    副作用：可能触发一次主动消息的模型调用与平台投递。
    """
    if app_state.chat is None or app_state.registry is None:
        return JSONResponse({'detail': '对话服务未初始化'}, status_code=503)

    context = app_state.registry.resolve_existing_context(
        platform=body.platform,
        stream_kind=body.stream_kind,
        stream_external_id=body.stream_external_id,
        sender_external_id=body.sender_external_id,
    )
    if context is None:
        # 输入状态没有昵称等建档信息；必须先由一条真实私聊建立归属，不能凭瞬时
        # 通知创建空身份。正常会话里该分支只会出现在适配器先于消息恢复连接时。
        return JSONResponse({
            'accepted': False,
            'spoke': False,
            'reason': '会话或发送者身份尚未建立',
        })
    # 后端重启后 broker 是空的；输入状态可以在新的普通消息到达前命中一条已有
    # 私聊。此时必须像 platform_inbound 一样恢复 stream -> QQ driver 绑定，
    # 否则决策器即使选择 reply，也会在最终投递时因没有出站 driver 返回 500。
    if app_state.register_platform_stream is not None:
        app_state.register_platform_stream(context.stream)
    spoke = await app_state.chat.note_peer_typing(context)
    return JSONResponse({'accepted': True, 'spoke': spoke})


@router.post('/platform/group/display-name', dependencies=[Depends(_auth)])
async def platform_group_display_name(
    body: PlatformGroupDisplayNameBody,
) -> JSONResponse:
    """接收适配器拉到的群名称，并写回对应 group stream。

    启动刷新发生在首条群消息之前，因此这里允许创建尚不存在的 stream；独立接口
    只承载元数据，不伪造用户入站，也不会触发门控或对话回合。

    :param body: 已校验的平台、群外部标识与可读群名称。
    :return: 写入成功标记及稳定 stream ID；注册表未就绪时返回 503。
    :raises fastapi.HTTPException: 鉴权失败时由依赖项返回 401。
    :raises ValueError: 注册表拒绝空字段时传播。
    副作用：可能创建 QQ 群 stream，更新展示名，并注册其出站驱动。
    """

    if app_state.registry is None:
        return JSONResponse({'detail': '归属注册表未初始化'}, status_code=503)
    stream = app_state.registry.set_group_display_name(
        body.platform,
        body.stream_external_id,
        body.display_name,
    )
    if app_state.register_platform_stream is not None:
        app_state.register_platform_stream(stream)
    return JSONResponse({'ok': True, 'streamId': stream.id})


@router.post('/platform/capabilities', dependencies=[Depends(_auth)])
async def platform_capabilities(body: PlatformCapabilitiesBody) -> JSONResponse:
    """接收适配器上报的协议端能力，据此收窄后续回合的动作集。

    能力只描述「协议端能不能做」，与用户的开关是与的关系：开关关着不会因为上报
    而打开，能力不可用则开关开着也不进动作集。

    :param body: 已通过 Pydantic 校验的能力上报。
    :return: JSON 响应；聊天服务未初始化时返回 503。
    :raises fastapi.HTTPException: 路由鉴权失败时由依赖项返回 401。
    副作用：替换该平台的能力集合，并写入一条观察事件供控制台与面板查看。
    """
    if app_state.chat is None:
        return JSONResponse({'detail': '对话服务未初始化'}, status_code=503)

    app_state.chat.set_platform_capabilities(body.platform, body.capabilities)
    trace.emit(
        'platform_capabilities',
        platform=body.platform,
        adapterId=body.adapter_id,
        capabilities=sorted(body.capabilities),
    )
    return JSONResponse({'accepted': True})


@router.post('/platform/delivery/failed', dependencies=[Depends(_auth)])
async def platform_delivery_failed(body: PlatformDeliveryFailureBody) -> JSONResponse:
    """接收适配器回报的出站动作失败，写入观察账本并渲染到控制台。

    只落账与展示，不做任何补偿投递：这类失败的原因基本都在平台侧（发包能力不可
    用、目标失效、频率限制），自动重发只会把一次可见失败变成对用户的反复骚扰。

    :param body: 已通过 Pydantic 校验的投递失败回报。
    :return: JSON 响应，恒为已接收。
    :raises fastapi.HTTPException: 路由鉴权失败时由依赖项返回 401。
    副作用：写入一条 delivery_failed 观察事件，并渲染一行控制台决策摘要。
    """
    trace.emit(
        'delivery_failed',
        turnId=body.turn_id,
        platform=body.platform,
        streamId=body.stream_id,
        action=body.action,
        target=body.target,
        detail=body.error,
    )
    if body.action == 'send' and body.turn_id > 0 and app_state.chat is not None:
        app_state.chat.note_delivery_failure(body.stream_id, body.turn_id)
    render_action_decision(
        turn=body.turn_id,
        agent_scope='live',
        event_status='delivery_failed',
        detail=body.error,
        action=body.action,
    )
    return JSONResponse({'accepted': True})


@router.post('/platform/group/backfill', dependencies=[Depends(_auth)])
async def platform_group_backfill(body: GroupBackfillBody) -> JSONResponse:
    """接收停机期间错过的群历史，只写观察上下文不触发回复。

    :param body: 已通过 Pydantic 校验的群 ID 与历史消息列表。
    :return: 实际写入条数的 JSON 响应；服务未初始化时返回 503。
    """
    if app_state.chat is None or app_state.registry is None:
        return JSONResponse({'detail': '对话服务未初始化'}, status_code=503)
    if not body.messages:
        return JSONResponse({'written': 0})
    first = body.messages[0]
    context = app_state.registry.resolve_inbound(
        platform=body.platform,
        stream_kind='group',
        stream_external_id=body.stream_external_id,
        sender_external_id=first.sender_external_id,
        sender_nickname=first.sender_nickname,
        sender_group_card=first.sender_group_card,
        first_seen_at=first.created_at or current_time(),
    )
    written = app_state.chat.record_group_backfill(
        context,
        [message.model_dump(by_alias=True) for message in body.messages],
    )
    return JSONResponse({'written': written})


@router.post('/platform/identity/link', dependencies=[Depends(_auth)])
async def platform_identity_link(body: PlatformIdentityLinkBody) -> dict:
    """在平台消息进入归属解析前绑定适配器声明的 owner 外部身份。

    :param body: 包含平台、owner 外部 ID 和显示名的已校验请求模型。

    :return: 绑定成功时返回 ``ok=True`` 和 owner person ID；注册表未初始化时返回失败详情。

    :raises fastapi.HTTPException: 路由鉴权失败时由依赖项返回 401。
    :raises ValueError: 外部身份已由注册表校验为非法时抛出。

    副作用：
        修改 owner person 的指定平台唯一身份绑定；同平台旧绑定会被解除。
    """
    if app_state.registry is None:
        return {'ok': False, 'detail': '身份注册表未初始化'}

    owner = app_state.registry.owner_person()
    # owner.qq 是单值配置项，换号时旧号要解绑，不能越攒越多
    app_state.registry.set_sole_identity(
        owner,
        body.platform,
        body.external_id,
        body.display_name,
    )
    return {'ok': True, 'personId': owner.id}


@router.post("/chat/interrupt", dependencies=[Depends(_auth)])
async def chat_interrupt() -> dict:
    """中断当前桌面 stream 上正在生成的聊天轮次。

    :return: 固定返回 `{'ok': True}`。
    副作用：若聊天和注册表已初始化，向桌面 stream 的 ChatService 发出中断请求。
    """
    if app_state.chat and app_state.registry:
        app_state.chat.interrupt(app_state.registry.desktop_stream().id)
    return {"ok": True}


@router.post("/platform/foreground", dependencies=[Depends(_auth)])
async def platform_foreground(request: Request) -> dict:
    """接收 Electron 主进程定期上报的前台进程信息。

    :param request: 已通过鉴权的 FastAPI 请求；请求体应为可解析的 JSON 对象。

    :return: 固定返回 ``{'ok': True}``。

    :raises json.JSONDecodeError: 请求体不是合法 JSON 时由框架请求解析逻辑抛出。
    :raises Exception: 前台活动回调处理请求体失败时传播原始异常。

    副作用：
        若已注册前台活动回调，则将请求体交给回调更新当前前台上下文。
    """
    body = await request.json()
    if app_state.foreground_callback:
        app_state.foreground_callback(body)
    return {"ok": True}


@router.post("/platform/screenshot/chat", dependencies=[Depends(_auth)])
async def platform_screenshot_chat(request: Request) -> dict:
    """接收聊天上下文所需的单帧 JPEG，并在请求内完成视觉描述更新。

    :param request: 已通过认证的 HTTP 请求；请求体应为 JPEG 二进制数据，空请求体
            表示本轮不更新视觉缓存。

    :return: ``{"ok": True}``；视觉功能未就绪时也返回成功，以保持前台采集端协议稳定。

    :raises RuntimeError: 感知服务或视觉提供者在处理图片时报告运行时错误。
    :raises StarletteHTTPException: 请求体读取失败时由框架传播。

    副作用：
        可能调用视觉模型并更新当前会话的最新描述。函数等待描述完成后才返回，
        确保随后发送的聊天请求能够读取本帧结果；不保存窗口标题或原始截图。
    """
    if not get_config().vision.ready or not app_state.awareness or not app_state.awareness.vision:
        return {"ok": True}
    jpeg_bytes = await request.body()
    if jpeg_bytes:
        # 前台程序名作为低敏感度上下文补充视觉提示，窗口标题不进入模型请求。
        await app_state.awareness.vision.glance(jpeg_bytes, app=app_state.awareness.current_app())
    return {"ok": True}


@router.get("/diary", dependencies=[Depends(_auth)])
async def diary() -> JSONResponse:
    """返回聊天服务生成的日记面板数据。

    :return: 聊天服务的日记 JSON；服务未初始化时返回 `{'_stub': True}`。
    副作用：只读取当前聊天服务状态，不触发模型调用。
    """
    if app_state.chat is None:
        return JSONResponse({"_stub": True})
    return JSONResponse(app_state.chat.diary_payload())


@router.get("/observability", dependencies=[Depends(_auth)])
async def observability(stream_id: int = Query(alias='streamId')) -> JSONResponse:
    """返回指定 stream 的观测快照及可选感知、语音状态。

    :param stream_id: 查询参数 `streamId`，目标 stream 的正整数数据库 ID。
    :return: 可序列化的观测快照 JSON。
    :raises fastapi.HTTPException: 服务未初始化时返回 503，stream 不存在时返回 404。
    副作用：读取注册表、聊天、感知和 TTS 服务状态，不修改业务数据。
    """
    if app_state.chat is None:
        return JSONResponse({"_stub": True})
    if app_state.registry is None:
        return JSONResponse({'detail': 'stream 注册表未初始化'}, status_code=503)
    try:
        app_state.registry.stream(stream_id)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    payload = app_state.chat.observability_snapshot(stream_id)
    if app_state.awareness:
        payload.update(app_state.awareness.observability_fields())
    if app_state.tts:
        payload["voice"] = app_state.tts.inspect()
    return JSONResponse(payload)


@router.get('/stages', dependencies=[Depends(_auth)])
async def stages() -> dict:
    """返回每条 stream 当前观测阶段，供观察面板轮询。

    :return: 包含 ``stages`` 字段的可序列化阶段快照。

    副作用：
        仅读取阶段看板，不触发业务处理或模型调用。
    """
    return {'stages': current_stages()}


@router.get('/events', dependencies=[Depends(_auth)])
async def event_history(
    stream_id: int | None = Query(default=None, alias='streamId', ge=1),
    turn_id: int | None = Query(default=None, alias='turnId', ge=1),
    kind: List[str] | None = Query(default=None),
    since: int | None = Query(default=None, ge=0),
    until: int | None = Query(default=None, ge=0),
    limit: int = Query(default=200, ge=1, le=1_000),
    cursor: int | None = Query(default=None, ge=1),
) -> dict:
    """按组合条件检索持久化管线事件。

    返回结果按 ``seq`` 倒序；``nextCursor`` 非空时可继续向前翻页。时间区间
    使用左闭右开语义，重复 ``kind`` 参数表示多选。

    :param stream_id: 限定目标 stream 的数据库 ID，从 1 起。
    :param turn_id: 限定目标回合 ID，从 1 起。
    :param kind: 事件类型多选，可重复传参。
    :param since: 时间区间起点（毫秒时间戳），含端点。
    :param until: 时间区间终点（毫秒时间戳），不含端点。
    :param limit: 单页条数上限，1 到 1000，默认 200。
    :param cursor: 上一页返回的 ``nextCursor``，从 1 起。
    :return: 含 ``events`` 与 ``nextCursor`` 的分页结果。
    :raises fastapi.HTTPException: 组合条件非法时返回 400。
    """
    try:
        page = search_events(
            stream_id=stream_id,
            turn_id=turn_id,
            kinds=kind,
            since_at=since,
            until_at=until,
            limit=limit,
            cursor=cursor,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    return {'events': page.events, 'nextCursor': page.next_cursor}


@router.get('/prompts', dependencies=[Depends(_auth)])
async def prompts() -> dict:
    """列出全部提示词模板的来源、哈希与占位符。"""
    return {'prompts': list_prompts()}


@router.get('/prompts/{prompt_id}', dependencies=[Depends(_auth)])
async def prompt(prompt_id: str) -> dict:
    """返回一份提示词的生效文本与内置文本。

    :param prompt_id: 路径参数，提示词模板 ID。
    :return: 含生效文本与内置文本的详情字典。
    :raises fastapi.HTTPException: 模板 ID 不存在时返回 404。
    """
    try:
        return prompt_detail(prompt_id)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.put(
    '/prompts/{prompt_id}',
    dependencies=[Depends(_auth), Depends(_require_loopback)],
)
async def put_prompt(prompt_id: str, body: PromptWriteBody) -> dict:
    """校验、写入并热重载一份提示词覆盖。

    :param prompt_id: 路径参数，提示词模板 ID。
    :param body: 请求体，携带新的模板正文。
    :return: 更新后的提示词详情。
    :raises fastapi.HTTPException: 模板只读返回 403，ID 不存在返回 404，
        内容校验失败返回 400，热重载所需注册表未就绪返回 503。
    """
    try:
        return update_prompt(prompt_id, body.content)
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc


@router.delete(
    '/prompts/{prompt_id}',
    dependencies=[Depends(_auth), Depends(_require_loopback)],
)
async def delete_prompt(prompt_id: str) -> dict:
    """删除一份提示词覆盖并热重载内置版本。

    :param prompt_id: 路径参数，提示词模板 ID。
    :return: 删除后的提示词详情。
    :raises fastapi.HTTPException: 模板只读返回 403，ID 不存在返回 404，
        热重载所需注册表未就绪返回 503。
    """
    try:
        return delete_prompt_override(prompt_id)
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc


@router.get('/prompts/{prompt_id}/history', dependencies=[Depends(_auth)])
async def prompt_versions(prompt_id: str) -> dict:
    """列出一份提示词的有限历史归档。

    :param prompt_id: 路径参数，提示词模板 ID。
    :return: 含 ``history`` 归档列表的字典，按时间倒序。
    :raises fastapi.HTTPException: 模板 ID 不存在时返回 404。
    """
    try:
        return {'history': prompt_history(prompt_id)}
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.post('/replay', dependencies=[Depends(_auth)])
async def replay(body: ReplayBody) -> dict:
    """使用当前模板隔离重放一条历史模型请求。

    :param body: 请求体，携带目标事件的 ``seq``。
    :return: 重放的模型响应结果。
    :raises fastapi.HTTPException: 序号不存在返回 404，序号对应事件不是
        模型请求返回 400，模型路由未就绪返回 503。
    """
    try:
        task = replay_task_for_seq(event_store, body.seq)
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    if app_state.routers is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f'{task} 模型路由尚未就绪',
        )
    provider = app_state.routers.for_task(task)
    if not provider.ready:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f'{task} 模型路由尚未就绪',
        )
    try:
        return await replay_event(event_store, provider, body.seq)
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.get('/api/usage', dependencies=[Depends(_auth)])
async def usage_summary(
    start: int = Query(ge=0),
    end: int = Query(gt=0),
    tz_offset: int = Query(default=0, alias='tzOffset', ge=-14 * 60, le=14 * 60),
) -> dict:
    """返回一个时间范围内的模型用量统计，供 WebUI 用量统计页使用。

    统计口径与报告文件、控制台汇总相同，都由 ``summarize_usage`` 算出。

    :param start: 范围起点 Unix 毫秒。
    :param end: 范围止点 Unix 毫秒，不含。
    :param tz_offset: 东区为正的时区偏移分钟数，用于按天归并；取浏览器所在时区。
    :return: 汇总字典，结构见 ``summarize_usage``。
    :raises fastapi.HTTPException: 止点不晚于起点返回 400；账本未就绪返回 503。
    副作用：只读，查询在线程池里执行。
    """
    if end <= start:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail='统计范围的止点必须晚于起点')
    if not usage_ledger.configured or app_state.routers is None:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail='用量账本尚未就绪')
    prices = model_prices(app_state.routers.all_candidates())
    now = current_time()
    return await run_in_thread(usage_ledger.read, lambda connection: summarize_usage(
        connection, start_ms=start, end_ms=end, tz_offset_minutes=tz_offset, now_ms=now, prices=prices,
    ))


@router.get('/prompt-records', dependencies=[Depends(_auth)])
async def prompt_records(
    task: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=500),
) -> dict:
    """列出分阶段调用记录的摘要，最近的在前。

    记录按模型任务分目录，多级 Agent 下同一回合会产生多份；``tasks`` 一并返回
    当前有记录的任务名，供面板做筛选而不必再发一次请求。

    :param task: 只看某个任务；省略时合并全部任务按时间排序。
    :param limit: 摘要条数上限，默认 50。
    :return: 含 ``records``、``tasks`` 与 ``enabled`` 的字典。
    """
    try:
        return {
            'enabled': True,
            'tasks': list_record_tasks(),
            'records': list_prompt_records(task, limit),
        }
    except RecordsDisabled:
        # 未启用与「启用但还没有记录」对使用者含义不同，用 enabled 区分开，
        # 不要都回空列表让人对着空面板等。
        return {'enabled': False, 'tasks': [], 'records': []}
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.get('/prompt-records/{task}/{name}', dependencies=[Depends(_auth)])
async def prompt_record(task: str, name: str) -> dict:
    """读取单份调用记录的完整内容，含全部请求消息与模型产出。

    :param task: 路径参数，模型任务名。
    :param name: 路径参数，记录文件名（不含扩展名）。
    :return: 该条记录的完整内容字典。
    :raises fastapi.HTTPException: 记录功能未启用返回 503，记录不存在
        返回 404。
    """
    try:
        return read_prompt_record(task, name)
    except RecordsDisabled as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc),
        ) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.get('/streams', dependencies=[Depends(_auth)])
async def streams() -> dict:
    """列出只读观察面板可选择的全部 stream。

    :return: 包含每个 stream 的数据库 ID、平台、会话类型、外部 ID 与可读展示名
        的字典；展示名群聊为群名、私聊为对方昵称，未知时为空串。注册表未就绪时
        返回空列表。

    副作用：
        仅读取注册表，不创建 stream 或修改业务数据。
    """
    registry = app_state.registry
    if registry is None:
        return {'streams': []}
    return {
        'streams': [
            {
                'id': stream.id,
                'platform': stream.platform,
                'kind': stream.kind,
                'externalId': stream.external_id,
                'displayName': registry.stream_readable_name(stream),
            }
            for stream in registry.list_streams()
        ]
    }


@router.get('/api/persons', dependencies=[Depends(_auth)])
async def persons() -> dict:
    """列出人物画像入口，不将人物关系详情嵌入会话观测快照。

    :return: 包含人物画像摘要列表的 ``persons`` 字段。

    :raises fastapi.HTTPException: 聊天服务未初始化时返回 503。

    副作用：
        仅读取聊天服务状态，不触发模型调用或人物数据写入。
    """
    if app_state.chat is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail='人物画像服务未初始化',
        )
    return {'persons': app_state.chat.list_person_profiles()}


@router.get('/api/persons/{person_id}', dependencies=[Depends(_auth)])
async def person_detail(person_id: int) -> dict:
    """按数据库 ID 读取单个人物画像，禁止将无效 ID 回退到 owner。

    :param person_id: 路径参数中的人物数据库 ID；必须为正整数。

    :return: 指定人物的可序列化画像数据。

    :raises fastapi.HTTPException: 服务未初始化时返回 503，人物 ID 不存在时返回 404。
    :raises ValueError: 聊天服务将人物 ID 判定为非法时转换为 404。

    副作用：
        仅读取人物画像，不创建人物或更新关系状态。
    """
    if app_state.chat is None or app_state.registry is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail='人物画像服务未初始化',
        )
    try:
        return app_state.chat.person_profile(person_id)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


# ------------------------------------------------- 黑话与表达方式（浏览与人工复核）
# 两张表的条目有两个来源：一次性历史迁移，以及后台学习任务的持续增补（黑话见
# agent/jargon_mine.py，表达方式见 agent/expression_learn.py）。运行时的消费在
# agent/jargon.py 的查表命中与 services/chat.py 的候选池抽样，两条链路都会回写
# 使用计数。表达方式行因此同时返回 use_count 与 last_used_at：前者是累计量（含
# 迁移带来的历史值），只有后者能区分「这条在本部署真的被用过」和「这条只是迁移
# 数据里频次高」。
# 除只读列表外，这一段还提供人工复核的写路由：逐条与批量各一套，语义完全一致，
# 批量只省往返。
# SQL 为完全静态文本：全部筛选值一律参数绑定，可选条件用 ``? IS NULL``
# 参数开关表达；LIKE 关键词先转义 %、_ 与 \，排序子句取自下面的字面量表、
# 键先经 Literal 校验，杜绝任何外部输入进 SQL 文本。

#: 列表页排序口径的对外取值，三个词表共用一套排序名，前端一套控件通吃。
#: 两个排序依据各带一个方向。界面上只有两个按钮，方向不占按钮——点已激活的
#: 按钮即翻方向，四种口径都到得了。
ListOrder = Literal['time_desc', 'time_asc', 'use_desc', 'use_asc']

# 排序名到 ORDER BY 子句的映射。默认口径是 time_desc（后进入的排在最前）——
# 人来这些页面基本是为了看「刚学到什么」，按使用次数排会把新条目埋在末页。
# 每档都以主键收尾：同值行之间次序稳定，翻页才不会重复或漏行。
_JARGON_ORDER_CLAUSES: dict[str, str] = {
    'time_desc': 'created_at DESC, id DESC',
    'time_asc': 'created_at ASC, id ASC',
    # 黑话没有 use_count，与它同位的是 hits（查表命中数）。
    'use_desc': 'hits DESC, id DESC',
    'use_asc': 'hits ASC, id ASC',
}

_EXPRESSION_ORDER_CLAUSES: dict[str, str] = {
    'time_desc': 'created_at DESC, id DESC',
    'time_asc': 'created_at ASC, id ASC',
    'use_desc': 'use_count DESC, id DESC',
    'use_asc': 'use_count ASC, id ASC',
}


def _like_keyword(keyword: str) -> str:
    """把用户关键词转成转义后的 LIKE 模式。

    :param keyword: 原始关键词，调用方已去空白。
    :return: ``%关键词%`` 模式，其中 ``%``、``_``、``\\`` 已按 ESCAPE 子句转义。
    """
    escaped = (
        keyword
        .replace('\\', '\\\\')
        .replace('%', r'\%')
        .replace('_', r'\_')
    )
    return f'%{escaped}%'


def _list_jargon_rows(
    db: sqlite3.Connection,
    entry_status: str,
    stream_id: int | None,
    global_only: bool,
    keyword: str | None,
    order: str,
    limit: int,
    offset: int,
) -> tuple[list[dict], int]:
    """同步查询黑话词条一页与符合条件的总数。

    :param db: 进程级 SQLite 连接，由路由层取得后传入。
    :param entry_status: 只取该状态的词条（confirmed / pending / rejected）。
    :param stream_id: 只取该会话专属词条；``None`` 表示不限。
    :param global_only: 为真时只取全局词条（``stream_id IS NULL``）。
    :param keyword: 关键词，同时匹配词与含义；``None`` 表示不过滤。
    :param order: 排序口径，键取自 :data:`_JARGON_ORDER_CLAUSES`。
    :param limit: 页大小。
    :param offset: 偏移量。
    :return: ``(词条字典列表, 总数)``。
    :raises KeyError: 排序名不在 :data:`_JARGON_ORDER_CLAUSES` 内；路由层的
        Literal 校验挡在前面，走到这里说明两处取值集合已经失配。
    :raises sqlite3.Error: 查询失败时抛出，由路由层转换。
    """
    order_clause = _JARGON_ORDER_CLAUSES[order]
    # 与查询文本占位符一一对应的绑定参数：NULL / 0 即关闭对应可选条件。
    keyword_pattern = _like_keyword(keyword) if keyword else None
    filters = [
        entry_status,               # status = ?
        stream_id, stream_id,       # ? IS NULL OR stream_id = ?
        1 if global_only else 0,    # ? = 0 OR stream_id IS NULL
        keyword_pattern, keyword_pattern, keyword_pattern,  # LIKE 开关与两个模式
    ]
    total = int(db.execute(
        '''SELECT COUNT(*) FROM jargon
           WHERE status = ?
             AND (? IS NULL OR stream_id = ?)
             AND (? = 0 OR stream_id IS NULL)
             AND (? IS NULL OR term LIKE ? ESCAPE '\\' OR meaning LIKE ? ESCAPE '\\')''',
        filters,
    ).fetchone()[0])
    rows = db.execute(
        f'''SELECT id, term, meaning, stream_id, status, hits, source, created_at,
                  sightings, inferred_at_sightings
           FROM jargon
           WHERE status = ?
             AND (? IS NULL OR stream_id = ?)
             AND (? = 0 OR stream_id IS NULL)
             AND (? IS NULL OR term LIKE ? ESCAPE '\\' OR meaning LIKE ? ESCAPE '\\')
           ORDER BY {order_clause}
           LIMIT ? OFFSET ?''',
        [*filters, limit, offset],
    ).fetchall()
    entries = [
        {
            'id': row['id'],
            'term': row['term'],
            'meaning': row['meaning'],
            'streamId': row['stream_id'],
            'status': row['status'],
            'hits': row['hits'],
            'source': row['source'],
            'createdAt': row['created_at'],
            'sightings': row['sightings'],
            'inferredAtSightings': row['inferred_at_sightings'],
        }
        for row in rows
    ]
    return entries, total


def _list_expression_rows(
    db: sqlite3.Connection,
    stream_id: int | None,
    checked: int | None,
    order: str,
    limit: int,
    offset: int,
) -> tuple[list[dict], int]:
    """同步查询表达方式一页与总数，排序口径由 ``order`` 决定、id 作稳定次序。

    :param db: 进程级 SQLite 连接，由路由层取得后传入。
    :param stream_id: 只取该会话的表达；``None`` 表示不限。
    :param checked: 只取该复核状态的表达（0 未复核 / 1 已确认 / -1 已驳回）；
        ``None`` 表示不限。
    :param order: 排序口径，键取自 :data:`_EXPRESSION_ORDER_CLAUSES`。
    :param limit: 页大小。
    :param offset: 偏移量。
    :return: ``(表达字典列表, 总数)``；每行含 ``useCount`` 累计被选中次数、
        ``lastUsedAt`` 最近一次被选中的毫秒时间戳（从未被选中时为 ``None``）、
        ``learnCount`` 被学到的次数、``quote`` 学到的原话、``reading`` 指代说明，
        以及 ``checked`` 复核状态。``quote`` 与 ``reading`` 对迁移存量与
        旧版本学到的条目为空串，由审核页自行决定不展示。
    :raises KeyError: 排序名不在 :data:`_EXPRESSION_ORDER_CLAUSES` 内；路由层的
        Literal 校验挡在前面，走到这里说明两处取值集合已经失配。
    :raises sqlite3.Error: 查询失败时抛出，由路由层转换。
    """
    order_clause = _EXPRESSION_ORDER_CLAUSES[order]
    # ? IS NULL 参数开关：传 NULL 即关闭对应过滤，SQL 文本保持完全静态。
    filters = [stream_id, stream_id, checked, checked]
    total = int(db.execute(
        'SELECT COUNT(*) FROM expressions'
        ' WHERE (? IS NULL OR stream_id = ?) AND (? IS NULL OR checked = ?)',
        filters,
    ).fetchone()[0])
    rows = db.execute(
        f'''SELECT id, situation, style, reading, quote, stream_id, use_count,
                   learn_count, source, created_at, last_used_at, checked
            FROM expressions
            WHERE (? IS NULL OR stream_id = ?) AND (? IS NULL OR checked = ?)
            ORDER BY {order_clause}
            LIMIT ? OFFSET ?''',
        [*filters, limit, offset],
    ).fetchall()
    entries = [
        {
            'id': row['id'],
            'situation': row['situation'],
            'style': row['style'],
            'reading': row['reading'],
            'quote': row['quote'],
            'streamId': row['stream_id'],
            'useCount': row['use_count'],
            'learnCount': row['learn_count'],
            'source': row['source'],
            'createdAt': row['created_at'],
            'lastUsedAt': row['last_used_at'],
            'checked': row['checked'],
        }
        for row in rows
    ]
    return entries, total


def _unreadable_db() -> HTTPException:
    """构造数据库未初始化的 503 异常，供两条只读路由复用。"""
    return HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail='数据库未初始化',
    )


def _read_db_or_503() -> sqlite3.Connection:
    """取进程级数据库连接，把「未初始化」精确圈定在 get_db 这一步。

    RuntimeError 在查询路径里还可能有别的来源，那些不属于「未初始化」；
    因此只有这里捕获转换，路由层的其余异常一律按查询失败记录并返回 500。

    :return: 进程级 SQLite 连接。
    :raises fastapi.HTTPException: 尚未调用 ``open_db`` 时 503。
    """
    try:
        return get_db()
    except RuntimeError as exc:
        raise _unreadable_db() from exc


@router.get('/api/jargon', dependencies=[Depends(_auth)])
async def jargon_entries(
    entry_status: Literal['confirmed', 'pending', 'rejected'] = Query(
        default='confirmed', alias='status',
    ),
    stream_id: int | None = Query(default=None, alias='streamId', ge=1),
    global_only: bool = Query(default=False, alias='globalOnly'),
    keyword: str | None = Query(default=None, max_length=64),
    order: ListOrder = Query(default='time_desc'),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> dict:
    """分页浏览黑话词表，只读。

    ``streamId`` 选中某会话的专属词条，``globalOnly`` 只看全局词条，两者都不传
    则全部返回——词条响应里的 ``streamId`` 为 ``null`` 即全局，前端据此区分
    「全局通用」与「只在某个群成立」。默认只给已确认词条，待定候选与人工驳回
    的条目需显式传 ``status=pending`` 或 ``status=rejected``。

    :param entry_status: 词条状态过滤，默认 ``confirmed``。
    :param stream_id: 会话 ID 过滤；``None`` 表示不限。
    :param global_only: 为真时只返回全局词条。
    :param keyword: 关键词，同时匹配词条与含义。
    :param order: 排序口径，默认 ``time_desc``（后入库的排在最前）；
        ``use_*`` 两档按查表命中数 ``hits`` 排。
    :param limit: 页大小，1 到 200，默认 50。
    :param offset: 偏移量，从 0 起。

    :return: ``entries`` 词条列表与 ``total`` 符合条件总数。
    :raises fastapi.HTTPException: 数据库未初始化时 503；查询失败时 500，
        完整 traceback 以 ``jargon_query_failed`` 事件落日志。

    副作用：
        仅读取 jargon 表，不写任何列，不影响运行时的提示词注入路径。
    """
    cleaned_keyword = keyword.strip() if keyword else None
    if cleaned_keyword == '':
        cleaned_keyword = None
    db = _read_db_or_503()
    try:
        entries, total = await run_in_thread(
            _list_jargon_rows,
            db, entry_status, stream_id, global_only, cleaned_keyword,
            order, limit, offset,
        )
    except Exception as exc:
        logger.exception('jargon_query_failed')
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f'黑话词表查询失败：{exc}',
        ) from exc
    return {'entries': entries, 'total': total, 'limit': limit, 'offset': offset}


class JargonStatusBody(BaseModel):
    """黑话词条人工复核的写入体（逐条）。"""

    model_config = ConfigDict(extra='forbid')

    status: Literal['confirmed', 'pending', 'rejected']


class JargonBatchStatusBody(BaseModel):
    """黑话词条人工复核的写入体（批量）。"""

    model_config = ConfigDict(extra='forbid')

    ids: List[int] = Field(min_length=1, max_length=200)
    status: Literal['confirmed', 'pending', 'rejected']


class JargonBatchDeleteBody(BaseModel):
    """批量删除黑话词条的请求体。"""

    model_config = ConfigDict(extra='forbid')

    ids: List[int] = Field(min_length=1, max_length=200)


def _set_jargon_status(
    db: sqlite3.Connection,
    ids: List[int],
    entry_status: str,
) -> int:
    """同步写若干条黑话词条的复核状态，并连带改写推断阶梯。

    只改 ``status`` 是不够的，推断任务会把人工判定覆盖掉：

    - 现象：人工驳回的词条过一阵子又变回 ``confirmed``，重新出现在注入里。
    - 原因：``select_inference_targets`` 只看 ``sightings`` 与
      ``inferred_at_sightings`` 两列、不看 ``status``，证据继续增长就会重判，
      判定结果直接覆写 ``status``。
    - 后果：不锁定则人工复核形同虚设，只能靠反复驳回同一个词。

    锁定手段复用既有的阶梯机制（与 ``jargon_mine`` 里的名字守卫同一条路）：把
    ``inferred_at_sightings`` 推到 ``COMPLETE_SIGHTINGS``，推断目标查询的
    ``inferred_at_sightings < 100`` 条件即把它排除，不另加过滤层。

    三个目标状态的口径：

    - ``rejected``：判定「这不是黑话」，退出注入并锁定；行保留着，
      ``UNIQUE(term, stream_id)`` 会挡住重新插入，学习器再遇到它只累加证据。
    - ``confirmed``：判定「这是黑话」，进入注入并同样锁定——人的结论优先于
      模型的三步比较。
    - ``pending``：交回自动判定，同时把 ``inferred_at_sightings`` 清零解锁，
      证据够了会被重新推断。

    :param db: 进程级 SQLite 连接，由路由层取得后传入。
    :param ids: 词条行 ID 列表；不存在的 ID 静默跳过。
    :param entry_status: 目标状态。
    :return: 实际写入的行数。
    :raises sqlite3.Error: 写入失败时抛出，由路由层转换。
    副作用：写 jargon 的 ``status`` 与 ``inferred_at_sightings`` 两列并提交；
        下一次召回与下一轮推断即生效。
    """
    # 占位符由 '?' 拼成、数量取自列表长度，参数仍走绑定，不存在注入面。
    marks = ','.join('?' * len(ids))
    lock = 0 if entry_status == 'pending' else COMPLETE_SIGHTINGS
    with db:
        cursor = db.execute(
            'UPDATE jargon SET status = ?, inferred_at_sightings = ?'
            f' WHERE id IN ({marks})',
            [entry_status, lock, *ids],
        )
    return cursor.rowcount


def _delete_jargon_rows(db: sqlite3.Connection, ids: List[int]) -> int:
    """同步删除若干条黑话词条。

    与驳回的分工：驳回保留行并锁住推断，是「判过了」的记号，学习器再学到同一个
    词会撞上 ``UNIQUE(term, stream_id)`` 而只累加证据；删除不可逆，同一个词日后
    会作为全新候选重新入库、从 ``pending`` 重走一遍判定。清理误抽取的噪声用
    删除，压制一个真实存在但不该注入的词用驳回。

    :param db: 进程级 SQLite 连接，由路由层取得后传入。
    :param ids: 词条行 ID 列表；不存在的 ID 静默跳过。
    :return: 实际删除的行数。
    :raises sqlite3.Error: 删除失败时抛出，由路由层转换。
    副作用：从 jargon 表删除若干行并提交。
    """
    marks = ','.join('?' * len(ids))
    with db:
        cursor = db.execute(f'DELETE FROM jargon WHERE id IN ({marks})', ids)
    return cursor.rowcount


@router.put('/api/jargon/{jargon_id}/status', dependencies=[Depends(_auth)])
async def jargon_status_update(jargon_id: int, body: JargonStatusBody) -> dict:
    """人工复核一条黑话词条。

    语义与锁定机制见 :func:`_set_jargon_status`。

    :param jargon_id: 词条行 ID。
    :param body: 目标状态。
    :return: 写入后的 ``id`` 与 ``status``。
    :raises fastapi.HTTPException: 数据库未初始化时 503；行不存在时 404；
        写入失败时 500，完整 traceback 以 ``jargon_status_write_failed``
        事件落日志。
    副作用：见 :func:`_set_jargon_status`。
    """
    db = _read_db_or_503()
    try:
        written = await run_in_thread(_set_jargon_status, db, [jargon_id], body.status)
    except Exception as exc:
        logger.exception('jargon_status_write_failed')
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f'黑话复核写入失败：{exc}',
        ) from exc
    if written == 0:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail='黑话词条不存在',
        )
    return {'id': jargon_id, 'status': body.status}


@router.post('/api/jargon/batch-status', dependencies=[Depends(_auth)])
async def jargon_batch_status(body: JargonBatchStatusBody) -> dict:
    """批量人工复核黑话词条，语义与逐条完全一致。

    单次上限 200 条，与列表路由的 ``limit`` 上限同值。界面的选择集跨页累积、
    没有条数上限，因此由前端按这个值分批发出；上限留在这里是给单次请求的 SQL
    占位符数量封顶，不作为业务约束。

    :param body: 含 ``ids`` 与目标 ``status`` 的请求体；ID 不存在时静默跳过、
        不报 404——批量场景下并发删除造成的部分失效属正常。
    :return: ``updated`` 实际写入行数、``requested`` 请求条数与目标 ``status``。
    :raises fastapi.HTTPException: 数据库未初始化时 503；写入失败时 500，完整
        traceback 以 ``jargon_batch_status_failed`` 事件落日志。
    副作用：见 :func:`_set_jargon_status`。
    """
    db = _read_db_or_503()
    try:
        updated = await run_in_thread(_set_jargon_status, db, body.ids, body.status)
    except Exception as exc:
        logger.exception('jargon_batch_status_failed')
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f'黑话批量复核失败：{exc}',
        ) from exc
    logger.info(
        'jargon_batch_status_written',
        updated=updated, requested=len(body.ids), target=body.status,
    )
    return {'updated': updated, 'requested': len(body.ids), 'status': body.status}


@router.delete('/api/jargon/{jargon_id}', dependencies=[Depends(_auth)])
async def jargon_delete(jargon_id: int) -> dict:
    """删除一条黑话词条。

    与驳回的分工见 :func:`_delete_jargon_rows`。

    :param jargon_id: 词条行 ID。
    :return: 被删除的 ``id``。
    :raises fastapi.HTTPException: 数据库未初始化时 503；行不存在时 404；
        删除失败时 500，完整 traceback 以 ``jargon_delete_failed`` 事件落日志。
    副作用：从 jargon 表删除一行；下一次召回即生效。
    """
    db = _read_db_or_503()
    try:
        deleted = await run_in_thread(_delete_jargon_rows, db, [jargon_id])
    except Exception as exc:
        logger.exception('jargon_delete_failed')
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f'黑话词条删除失败：{exc}',
        ) from exc
    if deleted == 0:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail='黑话词条不存在',
        )
    return {'id': jargon_id}


@router.post('/api/jargon/batch-delete', dependencies=[Depends(_auth)])
async def jargon_batch_delete(body: JargonBatchDeleteBody) -> dict:
    """批量删除黑话词条，语义与逐条一致。

    :param body: 含 ``ids`` 的请求体；ID 不存在时静默跳过，不报 404。
    :return: ``deleted`` 实际删除行数与 ``requested`` 请求条数。
    :raises fastapi.HTTPException: 数据库未初始化时 503；删除失败时 500，完整
        traceback 以 ``jargon_batch_delete_failed`` 事件落日志。
    副作用：从 jargon 表删除若干行；下一次召回即生效。
    """
    db = _read_db_or_503()
    try:
        deleted = await run_in_thread(_delete_jargon_rows, db, body.ids)
    except Exception as exc:
        logger.exception('jargon_batch_delete_failed')
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f'黑话批量删除失败：{exc}',
        ) from exc
    logger.info('jargon_batch_deleted', deleted=deleted, requested=len(body.ids))
    return {'deleted': deleted, 'requested': len(body.ids)}


class JargonUseBody(BaseModel):
    """会话级黑话 use 开关的写入体。"""

    enabled: bool


@router.get('/api/streams/{stream_id}/jargon/use', dependencies=[Depends(_auth)])
async def jargon_use_status(stream_id: int) -> dict:
    """读取一个会话的黑话 use 开关。

    :param stream_id: 会话 ID。
    :return: ``enabled`` 布尔状态；缺省为开。
    :raises fastapi.HTTPException: 数据库未初始化时 503。
    副作用：只读 ``meta`` 表。
    """
    db = _read_db_or_503()
    enabled = await run_in_thread(jargon_use_enabled, db, stream_id)
    return {'streamId': stream_id, 'enabled': enabled}


@router.put('/api/streams/{stream_id}/jargon/use', dependencies=[Depends(_auth)])
async def jargon_use_update(stream_id: int, body: JargonUseBody) -> dict:
    """写一个会话的黑话 use 开关。

    :param stream_id: 会话 ID。
    :param body: 目标状态。
    :return: 写入后的 ``enabled`` 实际状态。
    :raises fastapi.HTTPException: 数据库未初始化时 503；写入失败时 500，
        完整 traceback 以 ``jargon_use_write_failed`` 事件落日志。
    副作用：写 ``meta`` 表的 ``jargon:use:{stream_id}`` 键；下一回合的
        召回立即生效。
    """
    db = _read_db_or_503()
    try:
        enabled = await run_in_thread(set_jargon_use, db, stream_id, body.enabled)
    except Exception as exc:
        logger.exception('jargon_use_write_failed')
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f'黑话开关写入失败：{exc}',
        ) from exc
    return {'streamId': stream_id, 'enabled': enabled}


@router.get('/api/expressions', dependencies=[Depends(_auth)])
async def expression_entries(
    stream_id: int | None = Query(default=None, alias='streamId', ge=1),
    checked: int | None = Query(default=None, ge=-1, le=1),
    order: ListOrder = Query(default='time_desc'),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> dict:
    """分页浏览表达方式词表，只读。

    表达方式已接入回复生成（候选池抽样 → 选择模型），词表由回合收尾处的
    后台学习任务增补（source 为「本机学习」），人工复核只负责剔除与保护：
    确认（checked=1）的永不自动淘汰，驳回（checked=-1）的退出候选池。

    :param stream_id: 会话 ID 过滤；``None`` 表示不限。
    :param checked: 复核状态过滤；``None`` 表示不限。
    :param order: 排序口径，默认 ``time_desc``（后学到的排在最前）；
        ``use_*`` 两档按 ``use_count`` 排。
    :param limit: 页大小，1 到 200，默认 50。
    :param offset: 偏移量，从 0 起。

    :return: ``entries`` 表达列表与 ``total`` 符合条件总数。
    :raises fastapi.HTTPException: 数据库未初始化时 503；查询失败时 500，
        完整 traceback 以 ``expression_query_failed`` 事件落日志。

    副作用：
        仅读取 expressions 表，不写任何列。
    """
    db = _read_db_or_503()
    try:
        entries, total = await run_in_thread(
            _list_expression_rows,
            db, stream_id, checked, order, limit, offset,
        )
    except Exception as exc:
        logger.exception('expression_query_failed')
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f'表达方式查询失败：{exc}',
        ) from exc
    return {'entries': entries, 'total': total, 'limit': limit, 'offset': offset}


class ExpressionCheckedBody(BaseModel):
    """表达方式人工复核写入体。"""

    model_config = ConfigDict(extra='forbid')

    checked: Literal[-1, 0, 1]


def _set_expression_checked(
    db: sqlite3.Connection,
    expression_id: int,
    checked: int,
) -> bool:
    """同步写一条表达方式的复核状态，只动 ``checked`` 一列。

    :param db: 进程级 SQLite 连接，由路由层取得后传入。
    :param expression_id: 表达方式行 ID。
    :param checked: 目标复核状态（0 未复核 / 1 已确认 / -1 已驳回）。
    :return: 目标行存在且已写入为 ``True``；行不存在为 ``False``。
    :raises sqlite3.Error: 写入失败时抛出，由路由层转换。
    """
    cursor = db.execute(
        'UPDATE expressions SET checked = ? WHERE id = ?',
        (checked, expression_id),
    )
    db.commit()
    return cursor.rowcount > 0


@router.put('/api/expressions/{expression_id}/checked', dependencies=[Depends(_auth)])
async def expression_checked_update(expression_id: int, body: ExpressionCheckedBody) -> dict:
    """人工复核一条表达方式，只写 ``checked``。

    复核不是使用的前置条件（未复核照常进候选池），它的职责是剔除与保护：
    确认（1）的永不参与自动淘汰，驳回（-1）的立刻退出候选池但不删除——
    删掉的表达学习器下次可能又学回来，-1 是「这条判过了」的记号。

    :param expression_id: 表达方式行 ID。
    :param body: 目标复核状态。
    :return: 写入后的 ``id`` 与 ``checked`` 实际状态。
    :raises fastapi.HTTPException: 数据库未初始化时 503；行不存在时 404；
        写入失败时 500，完整 traceback 以 ``expression_checked_write_failed``
        事件落日志。
    副作用：写 expressions 一行的 ``checked`` 列；候选池下一次取池即生效。
    """
    db = _read_db_or_503()
    try:
        found = await run_in_thread(
            _set_expression_checked, db, expression_id, body.checked,
        )
    except Exception as exc:
        logger.exception('expression_checked_write_failed')
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f'表达方式复核写入失败：{exc}',
        ) from exc
    if not found:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail='表达方式不存在',
        )
    return {'id': expression_id, 'checked': body.checked}


def _delete_expression(db: sqlite3.Connection, expression_id: int) -> bool:
    """同步删除一条表达方式。

    删除只由人在界面上发起。后台淘汰任务的范围被限定在本机学习产出上
    （见 ``agent/expression_learn.py`` 的 ``eliminate_stale``），迁移带来的存量
    一条都不自动删——存量里有整个会话的行从未被本机选中过，自动清理会让该
    会话候选池归零、表达选择停摆。存量的取舍因此走这条人工路径。

    :param db: 进程级 SQLite 连接，由路由层取得后传入。
    :param expression_id: 表达方式行 ID。
    :return: 目标行存在且已删除为 ``True``；行不存在为 ``False``。
    :raises sqlite3.Error: 删除失败时抛出，由路由层转换。
    """
    cursor = db.execute('DELETE FROM expressions WHERE id = ?', (expression_id,))
    db.commit()
    return cursor.rowcount > 0


@router.delete('/api/expressions/{expression_id}', dependencies=[Depends(_auth)])
async def expression_delete(expression_id: int) -> dict:
    """删除一条表达方式。

    与复核（``checked = -1``）的区别：驳回是可逆的记号，行还在、只是退出候选池，
    学习器再学到同样的说法时 ``UNIQUE`` 约束会撞上它、不会重复插入；删除是不可逆
    的，同样的说法以后可以被重新学回来。清理迁移存量用删除，压制某条说法用驳回。

    :param expression_id: 表达方式行 ID。
    :return: 被删除的 ``id``。
    :raises fastapi.HTTPException: 数据库未初始化时 503；行不存在时 404；
        删除失败时 500，完整 traceback 以 ``expression_delete_failed``
        事件落日志。
    副作用：从 expressions 表删除一行；候选池下一次取池即生效。
    """
    db = _read_db_or_503()
    try:
        found = await run_in_thread(_delete_expression, db, expression_id)
    except Exception as exc:
        logger.exception('expression_delete_failed')
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f'表达方式删除失败：{exc}',
        ) from exc
    if not found:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail='表达方式不存在',
        )
    return {'id': expression_id}


class ExpressionBatchDeleteBody(BaseModel):
    """批量删除表达方式的请求体。"""

    ids: List[int] = Field(min_length=1, max_length=200)


def _delete_expressions(
    db: sqlite3.Connection,
    ids: List[int],
) -> tuple[int, list[dict]]:
    """同步批量删除表达方式，并回报因此跌破下限的会话候选池。

    受影响的会话必须在删除之前取：整条会话的表达被删光时它在 expressions 里
    不再有行，事后的 ``GROUP BY stream_id`` 不会出现该会话，而候选池归零正是
    最需要上报的情形。

    候选池只做如实回报、不做拦截。跌破 :data:`MIN_POOL_CANDIDATES` 时
    ``fetch_expression_pool`` 直接返回空池，表达注入静默停摆——这件事必须让
    人在界面上立刻看见，而不是由后端替人把删除拦下来。

    :param db: 进程级 SQLite 连接，由路由层取得后传入。
    :param ids: 待删除的行 ID 列表；不存在的 ID 静默跳过，只计入实际删除数。
    :return: ``(实际删除行数, 低于下限的候选池列表)``；列表元素含 ``streamId``
        与删除后剩余的 ``candidates``，无一跌破时为空列表。
    :raises sqlite3.Error: 删除失败时抛出，由路由层转换。
    副作用：从 expressions 表删除若干行并提交。
    """
    # 占位符由 '?' 拼成、数量取自列表长度，参数仍走绑定，不存在注入面。
    marks = ','.join('?' * len(ids))
    affected = [
        int(row[0])
        for row in db.execute(
            f'SELECT DISTINCT stream_id FROM expressions'
            f' WHERE id IN ({marks}) AND stream_id IS NOT NULL',
            ids,
        )
    ]
    cursor = db.execute(f'DELETE FROM expressions WHERE id IN ({marks})', ids)
    db.commit()
    low_pools = []
    for stream_id in affected:
        candidates = int(db.execute(
            'SELECT COUNT(*) FROM expressions WHERE stream_id = ? AND checked = 1',
            (stream_id,),
        ).fetchone()[0])
        if candidates < MIN_POOL_CANDIDATES:
            low_pools.append({'streamId': stream_id, 'candidates': candidates})
    return cursor.rowcount, low_pools


@router.post('/api/expressions/batch-delete', dependencies=[Depends(_auth)])
async def expression_batch_delete(body: ExpressionBatchDeleteBody) -> dict:
    """批量删除表达方式，一次事务删完并回报候选池风险。

    与逐条删除同语义，只是省去反复往返：删除不可逆，同样的说法日后可以被重新
    学到；要让某条永久停止生效用「驳回」。

    单次上限 200 条，与列表路由的 ``limit`` 上限同值。界面的选择集跨页累积、
    没有条数上限，因此由前端按这个值分批发出；上限留在这里是为了给单次请求的
    SQL 占位符数量和事务时长封顶，不作为业务约束。

    :param body: 含 ``ids`` 的请求体；ID 不存在时静默跳过，不报 404——批量场景
        下并发删除造成的部分失效属正常，整批因此回滚反而更难用。
    :return: ``deleted`` 实际删除行数、``requested`` 请求条数，以及 ``lowPools``
        删除后候选数跌破下限的会话（含 ``streamId`` 与剩余 ``candidates``）。
    :raises fastapi.HTTPException: 数据库未初始化时 503；删除失败时 500，完整
        traceback 以 ``expression_batch_delete_failed`` 事件落日志。
    副作用：从 expressions 表删除若干行；候选池下一次取池即生效。
    """
    db = _read_db_or_503()
    try:
        deleted, low_pools = await run_in_thread(_delete_expressions, db, body.ids)
    except Exception as exc:
        logger.exception('expression_batch_delete_failed')
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f'表达方式批量删除失败：{exc}',
        ) from exc
    logger.info(
        'expression_batch_deleted',
        deleted=deleted,
        requested=len(body.ids),
        lowPools=len(low_pools),
    )
    return {'deleted': deleted, 'requested': len(body.ids), 'lowPools': low_pools}


class ExpressionBatchCheckedBody(BaseModel):
    """批量人工复核表达方式的请求体。"""

    model_config = ConfigDict(extra='forbid')

    ids: List[int] = Field(min_length=1, max_length=200)
    checked: Literal[-1, 0, 1]


def _set_expressions_checked(
    db: sqlite3.Connection,
    ids: List[int],
    checked: int,
) -> int:
    """同步写若干条表达方式的复核状态，只动 ``checked`` 一列。

    :param db: 进程级 SQLite 连接，由路由层取得后传入。
    :param ids: 表达方式行 ID 列表；不存在的 ID 静默跳过。
    :param checked: 目标复核状态（0 未复核 / 1 已确认 / -1 已驳回）。
    :return: 实际写入的行数。
    :raises sqlite3.Error: 写入失败时抛出，由路由层转换。
    副作用：写 expressions 的 ``checked`` 列并提交；候选池下一次取池即生效。
    """
    # 占位符由 '?' 拼成、数量取自列表长度，参数仍走绑定，不存在注入面。
    marks = ','.join('?' * len(ids))
    with db:
        cursor = db.execute(
            f'UPDATE expressions SET checked = ? WHERE id IN ({marks})',
            [checked, *ids],
        )
    return cursor.rowcount


@router.post('/api/expressions/batch-checked', dependencies=[Depends(_auth)])
async def expression_batch_checked(body: ExpressionBatchCheckedBody) -> dict:
    """批量人工复核表达方式，语义与逐条完全一致。

    批量驳回是清理噪声的主力路径：驳回不删行，因此既不会让候选池被删空，也不会
    像删除那样让同样的说法日后被重新学回来。单次上限 200 条与列表 ``limit``
    上限同值，界面的选择集跨页累积，由前端按这个值分批发出。

    :param body: 含 ``ids`` 与目标 ``checked`` 的请求体；ID 不存在时静默跳过、
        不报 404。
    :return: ``updated`` 实际写入行数、``requested`` 请求条数与 ``checked``。
    :raises fastapi.HTTPException: 数据库未初始化时 503；写入失败时 500，完整
        traceback 以 ``expression_batch_checked_failed`` 事件落日志。
    副作用：写 expressions 若干行的 ``checked`` 列；候选池下一次取池即生效。
    """
    db = _read_db_or_503()
    try:
        updated = await run_in_thread(
            _set_expressions_checked, db, body.ids, body.checked,
        )
    except Exception as exc:
        logger.exception('expression_batch_checked_failed')
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f'表达方式批量复核失败：{exc}',
        ) from exc
    logger.info(
        'expression_batch_checked_written',
        updated=updated, requested=len(body.ids), target=body.checked,
    )
    return {'updated': updated, 'requested': len(body.ids), 'checked': body.checked}


# --------------------------------------------------------------- 联想网络只读

def _memory_payloads(
    db: sqlite3.Connection,
    refs: dict[int, tuple[str, int]],
    now: int,
) -> dict[int, dict]:
    """按层批量取回节点指向的记忆正文与留存度。

    指针表只存 ``(ref_kind, ref_id)``，正文分散在 facts / episodes / knowledge
    三张表。这里按层各查一次而不是逐节点查，是因为节点数随边一起增长，逐节点
    查会让整张图的加载退化成 O(节点数) 次往返。

    留存度口径与联想层内部的节点打分保持一致：facts 走衰减曲线，episodes 与
    knowledge 不衰减恒为 ``1.0``。三层都可能出现指针还在、被指向的行已经删掉的
    情况，那种节点以 ``alive=False`` 如实返回，不静默丢弃——图上少一个点比画一个
    灰点更难排查。

    :param db: 当前库连接。
    :param refs: ``{节点 ID: (ref_kind, ref_id)}``。
    :param now: 当前毫秒时间戳，用于计算 facts 的留存度。
    :return: ``{节点 ID: 节点字典}``，字段见 :func:`memory_graph` 的响应说明。
    :raises sqlite3.Error: 查询失败。
    副作用：只读。
    """
    by_kind: dict[str, dict[int, list[int]]] = {'fact': {}, 'episode': {}, 'knowledge': {}}
    for node, (ref_kind, ref_id) in refs.items():
        by_kind.setdefault(ref_kind, {}).setdefault(ref_id, []).append(node)

    out: dict[int, dict] = {}

    fact_ids = list(by_kind['fact'])
    if fact_ids:
        marks = ','.join('?' * len(fact_ids))
        for row in db.execute(
            f'SELECT id, person_id, kind, content, strength, half_life_hours, updated_at, '
            f'hit_count, active FROM facts WHERE id IN ({marks})',
            fact_ids,
        ).fetchall():
            keep = retention(
                float(row['strength']), int(row['updated_at']),
                float(row['half_life_hours']), now,
            )
            for node in by_kind['fact'][int(row['id'])]:
                out[node] = {
                    'text': row['content'],
                    'label': row['kind'],
                    'personId': row['person_id'],
                    'retention': round(keep, 4),
                    'updatedAt': row['updated_at'],
                    'hits': row['hit_count'],
                    # 事实被冻结时 active=0，但节点仍留在图上：遗忘不等于抹除。
                    'alive': bool(row['active']),
                }

    episode_ids = list(by_kind['episode'])
    if episode_ids:
        marks = ','.join('?' * len(episode_ids))
        for row in db.execute(
            f'SELECT id, summary, kind, ended_at FROM episodes WHERE id IN ({marks})',
            episode_ids,
        ).fetchall():
            for node in by_kind['episode'][int(row['id'])]:
                out[node] = {
                    'text': row['summary'],
                    'label': row['kind'],
                    'personId': None,
                    'retention': 1.0,
                    'updatedAt': row['ended_at'],
                    'hits': None,
                    'alive': True,
                }

    knowledge_ids = list(by_kind['knowledge'])
    if knowledge_ids:
        marks = ','.join('?' * len(knowledge_ids))
        for row in db.execute(
            f'SELECT id, content, source, created_at, hit_count FROM knowledge WHERE id IN ({marks})',
            knowledge_ids,
        ).fetchall():
            for node in by_kind['knowledge'][int(row['id'])]:
                out[node] = {
                    'text': row['content'],
                    'label': row['source'],
                    'personId': None,
                    'retention': 1.0,
                    'updatedAt': row['created_at'],
                    'hits': row['hit_count'],
                    'alive': True,
                }

    for node, (ref_kind, ref_id) in refs.items():
        if node in out:
            continue
        # 指针指向的行已经不在了。保留节点并标注，便于发现「谁删了记忆没清指针」。
        out[node] = {
            'text': f'（{ref_kind} #{ref_id} 已不存在）',
            'label': '', 'personId': None, 'retention': 0.0,
            'updatedAt': 0, 'hits': None, 'alive': False,
        }
    return out


def _memory_graph_rows(
    db: sqlite3.Connection,
    limit: int,
    include_frozen: bool,
    now: int,
) -> dict:
    """读出联想网络的节点、边与统计，供观察面板绘图。

    只返回有边的节点：孤立节点在图上无法解释，「记忆尚未与任何内容关联」由
    统计中的 ``isolated`` 计数表达。

    节点超过 ``limit`` 时按度数降序截断，保留连接最密的核心；随后丢弃任一端点
    被截断的边，避免出现指向图外的悬空线。截断与否由 ``stats.truncated`` 标注。

    :param db: 当前库连接。
    :param limit: 节点数上限。
    :param include_frozen: 是否把已冻结（``active=0``）的边一并返回。
    :param now: 当前毫秒时间戳。
    :return: ``nodes`` / ``edges`` / ``stats`` 三段的字典。
    :raises sqlite3.Error: 查询失败。
    副作用：只读。
    """
    edge_rows = db.execute(
        'SELECT id, source_id, target_id, strength, updated_at, active FROM memory_edges'
    ).fetchall()

    kept: list[dict] = []
    frozen_total = 0
    for row in edge_rows:
        active = bool(row['active'])
        if not active:
            frozen_total += 1
        if not active and not include_frozen:
            continue
        keep = retention(
            float(row['strength']), int(row['updated_at']), EDGE_HALF_LIFE_HOURS, now,
        )
        kept.append({
            'id': row['id'],
            'source': row['source_id'],
            'target': row['target_id'],
            'strength': round(float(row['strength']), 4),
            'retention': round(keep, 4),
            'updatedAt': row['updated_at'],
            'active': active,
        })

    degree: dict[int, int] = {}
    for edge in kept:
        degree[edge['source']] = degree.get(edge['source'], 0) + 1
        degree[edge['target']] = degree.get(edge['target'], 0) + 1

    ordered = sorted(degree, key=lambda node: (-degree[node], node))
    selected = set(ordered[:limit])
    truncated = len(ordered) > limit
    if truncated:
        kept = [e for e in kept if e['source'] in selected and e['target'] in selected]

    refs: dict[int, tuple[str, int]] = {}
    if selected:
        marks = ','.join('?' * len(selected))
        for row in db.execute(
            f'SELECT id, ref_kind, ref_id FROM memory_nodes WHERE id IN ({marks})',
            list(selected),
        ).fetchall():
            refs[int(row['id'])] = (str(row['ref_kind']), int(row['ref_id']))

    payloads = _memory_payloads(db, refs, now)
    nodes = [
        {
            'id': node,
            'kind': refs[node][0],
            'refId': refs[node][1],
            'degree': degree.get(node, 0),
            **payloads[node],
        }
        for node in sorted(refs)
    ]

    node_total = int(db.execute('SELECT COUNT(*) FROM memory_nodes').fetchone()[0])
    edge_total = len(edge_rows)
    spread_runs = int(db.execute(
        "SELECT COUNT(*) FROM pipeline_events WHERE kind = 'memory_spread'"
    ).fetchone()[0])
    return {
        'nodes': nodes,
        'edges': kept,
        'stats': {
            'nodeTotal': node_total,
            'edgeTotal': edge_total,
            'activeEdges': edge_total - frozen_total,
            'frozenEdges': frozen_total,
            # 有节点却一条边都没有，等于还没和别的记忆一起被点亮过。
            'isolated': node_total - len(degree),
            # 扩散实际跑过几次。为 0 说明建边在跑但从没被读过，这条只能从账本看出来。
            'spreadRuns': spread_runs,
            'truncated': truncated,
        },
    }


def _memory_spread_rows(
    db: sqlite3.Connection,
    ref_kind: str,
    ref_id: int,
    hops: int,
    limit: int,
    now: int,
) -> list[dict]:
    """从指定节点出发跑一次扩散，返回带正文的命中列表。

    直接调用运行时的 :func:`~src.core.memory.association.spread`，不另写一份预览
    实现：面板要回答的是「Bot 真的会想起什么」，重写一遍就只能回答「我以为会想起
    什么」。该函数已声明只读，不建边也不加强，因此面板反复点不会污染边权。

    与真机的唯一差别是不传短期激活表——面板没有对话上下文，也就没有「刚才聊到
    过」这回事；调用方须在界面上说明这一点。

    :param db: 当前库连接。
    :param ref_kind: 种子所在层。
    :param ref_id: 种子在该层内的主键。
    :param hops: 最多走几跳。
    :param limit: 结果条数上限。
    :param now: 当前毫秒时间戳。
    :return: 按 score 降序的命中字典列表。
    :raises ValueError: ``ref_kind`` 不在允许集合内，由 spread 内部抛出。
    :raises sqlite3.Error: 查询失败。
    副作用：只读。
    """
    hits = spread(db, [(ref_kind, ref_id, 1.0)], now, hops=hops, limit=limit, activation=None)
    refs = {hit.node_id: (hit.ref_kind, hit.ref_id) for hit in hits}
    payloads = _memory_payloads(db, refs, now)
    return [
        {
            'id': hit.node_id,
            'kind': hit.ref_kind,
            'refId': hit.ref_id,
            'score': round(hit.score, 4),
            'hops': hit.hops,
            **payloads[hit.node_id],
        }
        for hit in hits
    ]


@router.get('/api/memory/graph', dependencies=[Depends(_auth)])
async def memory_graph(
    limit: int = Query(default=200, ge=10, le=1000),
    include_frozen: bool = Query(default=False, alias='includeFrozen'),
) -> dict:
    """读出整张联想网络，只读。

    节点字段：``id`` 指针表主键、``kind`` 所在层、``refId`` 层内主键、``text``
    正文、``label`` 分类（fact 取 kind，knowledge 取 source）、``personId``、
    ``retention`` 当前留存度、``degree`` 度数、``hits`` 命中次数、``alive``
    指向的记忆是否仍存在。边字段：``strength`` 存量强度与 ``retention`` 折算到
    此刻的实际强度——两者分开给，是因为「这条边有多强」与「它多久没被用了」在
    图上要用不同的视觉通道表达。

    :param limit: 节点数上限，10 到 1000，默认 200；超出按度数降序截断。
    :param include_frozen: 为真时把已冻结的边一并返回，用于观察被遗忘的连接。

    :return: ``nodes`` / ``edges`` / ``stats`` 三段。
    :raises fastapi.HTTPException: 数据库未初始化时 503；查询失败时 500，
        完整 traceback 以 ``memory_graph_failed`` 事件落日志。

    副作用：
        仅读取 memory_nodes / memory_edges 与三层记忆表，不建边也不加强。
    """
    db = _read_db_or_503()
    try:
        return await run_in_thread(
            _memory_graph_rows, db, limit, include_frozen, current_time(),
        )
    except Exception as exc:
        logger.exception('memory_graph_failed')
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f'联想网络查询失败：{exc}',
        ) from exc


@router.get('/api/memory/spread', dependencies=[Depends(_auth)])
async def memory_spread_preview(
    kind: Literal['fact', 'episode', 'knowledge'] = Query(...),
    ref_id: int = Query(..., alias='refId', ge=1),
    hops: int = Query(default=HOPS, ge=1, le=3),
    limit: int = Query(default=SPREAD_LIMIT, ge=1, le=20),
) -> dict:
    """以指定记忆为种子跑一次扩散预览，只读。

    面板据此回答「从这里出发 Bot 会顺带想起什么」。走的是运行时同一份 spread
    实现，因此结果与 Bot 真实的联想一致；唯一差别是没有短期激活加成（面板没有
    对话上下文），界面上标注为「不含刚才聊到过的加成」。

    :param kind: 种子所在层。
    :param ref_id: 种子在该层内的主键。
    :param hops: 最多走几跳，1 到 3，默认取运行时的 ``HOPS``。
    :param limit: 结果条数上限，1 到 20，默认取运行时的 ``SPREAD_LIMIT``。

    :return: ``hits`` 命中列表、``seed`` 种子标识与本次使用的 ``hops`` / ``limit``。
    :raises fastapi.HTTPException: 数据库未初始化时 503；查询失败时 500，
        完整 traceback 以 ``memory_spread_failed`` 事件落日志。

    副作用：
        只读，不建边也不加强边——建边只发生在真实召回里「被采用」之后。
    """
    db = _read_db_or_503()
    try:
        hits = await run_in_thread(
            _memory_spread_rows, db, kind, ref_id, hops, limit, current_time(),
        )
    except Exception as exc:
        logger.exception('memory_spread_failed')
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f'扩散预览失败：{exc}',
        ) from exc
    return {'hits': hits, 'seed': {'kind': kind, 'refId': ref_id}, 'hops': hops, 'limit': limit}


class TuningProfileBody(BaseModel):
    """保存检索调优 profile 的请求体。"""

    name: str
    params: dict[str, float] = {}


class TuningApplyBody(BaseModel):
    """让一个检索调优 profile 生效的请求体。"""

    name: str


class TuningEvaluateBody(BaseModel):
    """跑一次检索评估的请求体：按名字或按匿名参数集。"""

    profile: str | None = None
    params: dict[str, float] | None = None
    max_turns: int | None = Field(default=None, alias='maxTurns', ge=1, le=500)


def _tuning_store_or_503() -> tuple[Any, int, bool]:
    """返回评估重放所需的 MemoryStore 与两项召回配置，聊天服务未就绪时按 503 拒绝。

    :return: ``(MemoryStore, fact_recall_limit 配置初值, private_facts_in_group)``。
    :raises fastapi.HTTPException: 聊天服务未初始化时 503。
    """

    chat = app_state.chat
    if chat is None or getattr(chat, 'memory', None) is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail='聊天服务尚未初始化，无法评估',
        )
    return chat.memory, int(chat.fact_recall_limit), chat.private_facts_in_group


@router.get('/api/memory/tuning', dependencies=[Depends(_auth)])
async def retrieval_tuning_overview() -> dict:
    """返回参数白名单、当前生效 profile 与已保存 profile 列表。

    :return: ``whitelist``（参数名到取值域与现状值）、``active``（生效名与
        覆盖表）、``profiles``（已保存项）。
    :raises fastapi.HTTPException: 数据库未初始化时 503。
    副作用：只读。
    """
    db = _read_db_or_503()
    try:
        return {
            'whitelist': {
                name: {
                    'kind': 'int' if spec.kind is int else 'float',
                    'min': spec.minimum,
                    'max': spec.maximum,
                    'legacy': spec.legacy,
                    'label': spec.label,
                }
                for name, spec in tuning.WHITELIST.items()
            },
            'active': {
                'profile': tuning.active_profile_name(db),
                'overrides': tuning.active_overrides(),
            },
            'profiles': tuning.list_profiles(db),
        }
    except sqlite3.Error as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f'检索调优状态读取失败：{exc}',
        ) from exc


@router.post('/api/memory/tuning/profiles', dependencies=[Depends(_auth)])
async def retrieval_tuning_save_profile(body: TuningProfileBody) -> dict:
    """保存或更新一个检索调优 profile。

    :param body: profile 名与参数覆盖；``default`` 不可覆盖。
    :return: 保存后的 profile 内容。
    :raises fastapi.HTTPException: 参数不在白名单或越界时 400；
        数据库未初始化时 503。
    副作用：写 ``retrieval_profiles`` 表；不影响当前生效覆盖。
    """
    db = _read_db_or_503()
    try:
        saved = tuning.save_profile(db, body.name.strip(), body.params, current_time())
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f'profile 保存被拒绝：{exc}',
        ) from exc
    return saved


@router.delete('/api/memory/tuning/profiles/{name}', dependencies=[Depends(_auth)])
async def retrieval_tuning_delete_profile(name: str) -> dict:
    """删除一个已保存的 profile；正在生效时自动回退 default。

    :param name: profile 名；``default`` 不可删除。
    :return: 删除后的 profile 名列表。
    :raises fastapi.HTTPException: 名字为内置项时 400；数据库未初始化时 503。
    副作用：删除 ``retrieval_profiles`` 行并提交；删除生效项时清空进程内覆盖。
    """
    db = _read_db_or_503()
    try:
        tuning.delete_profile(db, name)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f'profile 删除被拒绝：{exc}',
        ) from exc
    return {'profiles': [item['name'] for item in tuning.list_profiles(db)]}


@router.post('/api/memory/tuning/apply', dependencies=[Depends(_auth)])
async def retrieval_tuning_apply(body: TuningApplyBody) -> dict:
    """让一个 profile 立即生效。

    :param body: profile 名；``default`` 表示回到配置初值。
    :return: 生效的 profile 名与覆盖表。
    :raises fastapi.HTTPException: profile 不存在时 404；数据库未初始化时 503。
    副作用：写 meta 与 ``last_applied_at``，替换进程内覆盖表并发一条事件。
    """
    db = _read_db_or_503()
    try:
        applied = tuning.apply_profile(db, body.name.strip(), current_time())
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f'profile 不存在：{exc}',
        ) from exc
    return applied


@router.post('/api/memory/tuning/rollback', dependencies=[Depends(_auth)])
async def retrieval_tuning_rollback() -> dict:
    """回滚到内置 default：清空覆盖，检索链路回到配置初值。"""

    db = _read_db_or_503()
    return tuning.rollback_to_default(db)


@router.get('/api/memory/tuning/export', dependencies=[Depends(_auth)])
async def retrieval_tuning_export(name: str = Query(default='')) -> dict:
    """导出一个 profile 的可搬运 JSON 内容。

    :param name: profile 名；空串取当前生效项。
    :return: ``{"profile": name, "params": {...}, "exported_at": ...}``。
    :raises fastapi.HTTPException: profile 不存在时 404。
    副作用：只读。
    """
    db = _read_db_or_503()
    target = name.strip() or tuning.active_profile_name(db)
    try:
        return tuning.export_profile(db, target)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f'profile 不存在：{exc}',
        ) from exc


@router.post('/api/memory/tuning/evaluate', dependencies=[Depends(_auth)])
async def retrieval_tuning_evaluate(body: TuningEvaluateBody) -> dict:
    """按给定参数重放召回留痕，返回 nDCG@k 与召回条数报告。

    评估样本取自事件账本里的 ``memory_retrieval_trace`` 留痕；重放只读。评估在
    线程池里执行，期间事件循环照常处理聊天：待评估参数只沿重放路径显式传递，
    不写进程内覆盖表，线上召回仍按已生效 profile。样本量受事件账本保留量限制。

    :param body: ``profile`` 或 ``params`` 二选一；都不给时按当前生效覆盖评估。
    :return: :meth:`~src.core.memory.tuning.Round2Report.traced_as_dict` 的字典形态。
    :raises fastapi.HTTPException: 参数不在白名单时 400；服务未就绪时 503。
    副作用：发一条 ``retrieval_eval_round2_done`` 事件。
    """
    db = _read_db_or_503()
    store, config_limit, private_in_group = _tuning_store_or_503()
    if body.profile is not None:
        params = tuning.load_profile_params(db, body.profile.strip())
        if params is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f'profile 不存在：{body.profile}',
            )
        profile_name = body.profile.strip()
    else:
        params = body.params if body.params is not None else tuning.active_overrides()
        profile_name = None
    try:
        report = await run_in_thread(
            _retrieval_eval_run, db, store, params, profile_name,
            config_limit, private_in_group, body.max_turns,
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f'评估被拒绝：{exc}',
        ) from exc
    return report


def _retrieval_eval_run(
    db: Any,
    store: Any,
    params: dict[str, float],
    profile_name: str | None,
    config_limit: int,
    private_in_group: bool,
    max_turns: int | None,
) -> dict:
    """工作线程里按召回留痕重放评估：建样本、重放、汇总。

    检索词取留痕记录的当轮真实检索词（当前文本与会话印象），不从提示词转储
    反推。转储里最后一条 user 消息可能是候选清单或旧版动作协议，按它检索
    会混入重复的说明文字，分数失去参考意义。

    不传查询向量。留痕的正例取自本回合首份生产提示词；拆分决策与回复（默认）
    时那是决策提示词，按词面排序截取、不经向量重排，不调向量的重放与之同口径，
    也不产生模型调用。拆分关闭时首份提示词经过向量重排，吻合度会系统性偏低。

    :param db: 进程级 SQLite 连接，用于构建评估样本。
    :param store: 记忆存储实例，重放检索在其上执行。
    :param params: 待评估的检索参数。
    :param profile_name: 参数来源 profile 名；``None`` 表示临时参数集。
    :param config_limit: 配置里的进提示词事实条数上限，作为 ``config_fact_limit`` 传入。
    :param private_in_group: ``conversation.private_facts_in_group`` 的当前值。
    :param max_turns: 最多重放的留痕回合数；``None`` 表示事件账本里的全部留痕。
    :return: :meth:`~src.core.memory.tuning.Round2Report.traced_as_dict` 的字典形态。
    :raises ValueError: 参数不在白名单。
    副作用：只读库与存储；发一条 ``retrieval_eval_round2_done`` 事件。
    """

    samples = tuning.build_trace_samples(db, max_turns=max_turns)
    # 没有查询向量函数时 evaluate_round2 全程不挂起，在工作线程里以独立事件
    # 循环同步执行完毕，不占用服务主循环。
    report = asyncio.run(tuning.evaluate_round2(
        store,
        samples,
        params,
        profile_name=profile_name,
        config_fact_limit=config_limit,
        private_in_group=private_in_group,
    ))
    return report.traced_as_dict()


class ImportRunBody(BaseModel):
    """执行一次导入的请求体：粘贴与上传共用（上传在前端解码为文本）。"""

    kind: Literal['paste', 'upload'] = 'paste'
    text: str
    origin_name: str = Field(default='', alias='originName', max_length=200)


@router.get('/api/memory/import/batches', dependencies=[Depends(_auth)])
async def import_batches_overview() -> dict:
    """返回批次列表、导入闸状态与三个上限常量。

    :return: ``batches``（按时间倒序，含实时条数）、``inProgress``、``limits``。
    :raises fastapi.HTTPException: 数据库未初始化时 503。
    副作用：只读。
    """
    db = _read_db_or_503()
    try:
        return {
            'inProgress': import_center.import_in_progress(),
            'limits': {
                'pasteChars': import_center.MAX_PASTE_CHARS,
                'fileBytes': import_center.MAX_FILE_BYTES,
                'batchItems': import_center.MAX_BATCH_ITEMS,
            },
            'batches': import_center.list_batches(db),
        }
    except sqlite3.Error as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f'导入批次读取失败：{exc}',
        ) from exc


@router.get('/api/memory/import/batches/{batch_id}', dependencies=[Depends(_auth)])
async def import_batch_detail(batch_id: int) -> dict:
    """读取一个批次的详情与条目样本。

    :param batch_id: 批次 ID。
    :return: 批次字段 + ``live_count`` + ``items`` 样本。
    :raises fastapi.HTTPException: 批次不存在时 404；数据库未初始化时 503。
    副作用：只读。
    """
    db = _read_db_or_503()
    try:
        return import_center.batch_detail(db, batch_id)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        ) from exc


@router.post('/api/memory/import', dependencies=[Depends(_auth)])
async def import_run(body: ImportRunBody) -> dict:
    """执行一次导入：分块、去重写入、补向量，同步返回结果。

    上传与粘贴共用本端点：WebUI 把文件解码为文本后提交，服务端不做
    多格式转换，也不引入 multipart 依赖。导入期间请求保持挂起；
    进度在 WebUI 日志面板可见（import_started / import_done 事件）。

    :param body: 入口类型、全文与原始文件名。
    :return: ``{"batch_id", "submitted", "added", "duplicated", "embedded"}``。
    :raises fastapi.HTTPException: 并发导入 409；超上限或批次问题 400；
        向量服务未装配时跳过向量化不报错。
    副作用：写 import_batches / knowledge / knowledge_fts，可选写知识向量。
    """
    db = _read_db_or_503()
    embed = None
    vector = app_state.vector
    if vector is not None:
        embed = vector.embed_knowledge
    try:
        result = await import_center.run_import(
            db,
            body.text,
            body.origin_name.strip() or ('粘贴导入' if body.kind == 'paste' else '文件导入'),
            current_time(),
            kind=body.kind,
            embed_knowledge=embed,
        )
    except import_center.ImportBusyError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        ) from exc
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc
    return result


@router.get(
    '/api/memory/import/batches/{batch_id}/preview',
    dependencies=[Depends(_auth)],
)
async def import_batch_delete_preview(batch_id: int) -> dict:
    """预览按批次删除的影响面，只读。

    :param batch_id: 批次 ID。
    :return: ``{"batch_id", "to_delete", "items"}``。
    :raises fastapi.HTTPException: 数据库未初始化时 503。
    副作用：只读。
    """
    db = _read_db_or_503()
    return import_center.delete_preview(db, batch_id)


@router.post(
    '/api/memory/import/batches/{batch_id}/delete',
    dependencies=[Depends(_auth)],
)
async def import_batch_delete(batch_id: int) -> dict:
    """按批次删除其全部知识条目，返回实际删除数。

    :param batch_id: 批次 ID。
    :return: ``{"batch_id", "deleted"}``。
    :raises fastapi.HTTPException: 数据库未初始化时 503。
    副作用：删除该批次的知识与 FTS 行并提交；发一条 import_batch_deleted 事件。
    """
    db = _read_db_or_503()
    try:
        return import_center.delete_batch(db, batch_id)
    except sqlite3.Error as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f'批次删除失败：{exc}',
        ) from exc


# ---------------------------------------------------------------- 记忆人工管理
def _curate_store_or_503() -> Any:
    """返回人工管理所需的 MemoryStore，聊天服务未就绪时按 503 拒绝。"""

    chat = app_state.chat
    if chat is None or getattr(chat, 'memory', None) is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail='聊天服务尚未初始化，无法管理记忆',
        )
    return chat.memory


async def _run_curate_op(fn: Any, *args: Any, action: str) -> Any:
    """在线程池执行一次人工管理调用，并把业务异常统一映射为 HTTP 状态码。

    :param fn: curate 模块的同步函数。
    :param *args: 传给 ``fn`` 的位置参数。
    :param action: 操作中文名，用于 500 响应的说明文字。
    :return: ``fn`` 的返回值。
    :raises fastapi.HTTPException: 事实或流水不存在 404；状态不允许 409；
        参数非法 400；数据库失败 500，完整 traceback 落日志。
    """

    try:
        return await run_in_thread(fn, *args)
    except curate.FactNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        ) from exc
    except curate.FactStateError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        ) from exc
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc
    except sqlite3.Error as exc:
        logger.exception('memory_curate_failed', action=action)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f'{action}失败：{exc}',
        ) from exc


class MemoryFactReplaceBody(BaseModel):
    """人工取代一条事实的请求体。"""

    model_config = ConfigDict(extra='forbid')

    content: str = Field(min_length=1, max_length=2000)


class MemoryConflictResolveBody(BaseModel):
    """裁决一组槽位冲突的请求体：保留 keep，废弃 drop。"""

    model_config = ConfigDict(extra='forbid')

    keep_fact_id: int = Field(alias='keepFactId')
    drop_fact_id: int = Field(alias='dropFactId')


@router.get('/api/memory/facts', dependencies=[Depends(_auth)])
async def memory_facts_list(
    personId: int = Query(...),
    includeInvalid: bool = Query(default=True),
) -> dict:
    """列出人物的全部事实，供人工管理界面展示与操作。

    :param personId: 目标人物 ID，必填。
    :param includeInvalid: 为假时过滤掉已失效行，默认不过滤。
    :return: ``personId`` 与 ``facts`` 列表；每条带 ``retention``（现算）、
        ``invalid``（superseded_by 非空）与 ``pinned``（永久保留编码）标记。
    :raises fastapi.HTTPException: 聊天服务未初始化时 503；查询失败时 500。
    副作用：只读 facts 表。
    """
    store = _curate_store_or_503()
    rows = await _run_curate_op(
        curate.list_facts, store, personId, current_time(), action='事实列表读取',
    )
    if not includeInvalid:
        rows = [row for row in rows if not row['invalid']]
    return {
        'personId': personId,
        'facts': [
            {
                'id': row['id'],
                'kind': row['kind'],
                'content': row['content'],
                'slot': row['slot'],
                'originKind': row['origin_kind'],
                'strength': row['strength'],
                'retention': row['retention'],
                'halfLifeHours': row['half_life_hours'],
                'active': bool(row['active']),
                'invalid': row['invalid'],
                'pinned': row['pinned'],
                'supersededBy': row['superseded_by'],
                'updatedAt': row['updated_at'],
                'createdAt': row['created_at'],
                'hitCount': row['hit_count'],
                'lastHitAt': row['last_hit_at'],
            }
            for row in rows
        ],
    }


@router.post('/api/memory/facts/{fact_id}/invalidate', dependencies=[Depends(_auth)])
async def memory_fact_invalidate(fact_id: int) -> dict:
    """把一条有效事实人工标为失效，不再被任何召回入口返回。

    :param fact_id: 目标事实 ID。
    :return: ``ok`` 与本次操作的流水 ``operationId``。
    :raises fastapi.HTTPException: 事实不存在 404；已失效 409；服务未就绪 503。
    副作用：更新 facts.superseded_by 为自指哨兵并写流水；发 memory_fact_invalidated 事件。
    """
    store = _curate_store_or_503()
    op_id = await _run_curate_op(
        curate.invalidate_fact, store, fact_id, current_time(), action='事实标失效',
    )
    return {'ok': True, 'operationId': op_id}


@router.post('/api/memory/facts/{fact_id}/restore', dependencies=[Depends(_auth)])
async def memory_fact_restore(fact_id: int) -> dict:
    """恢复一条已失效事实，对人工标失效与取代链同样生效。

    :param fact_id: 目标事实 ID。
    :return: ``ok`` 与本次操作的流水 ``operationId``。
    :raises fastapi.HTTPException: 事实不存在 404；当前有效无需恢复 409；服务未就绪 503。
    副作用：清空 facts.superseded_by 并写流水；发 memory_fact_restored 事件。
    """
    store = _curate_store_or_503()
    op_id = await _run_curate_op(
        curate.restore_fact, store, fact_id, current_time(), action='事实恢复',
    )
    return {'ok': True, 'operationId': op_id}


@router.post('/api/memory/facts/{fact_id}/pin', dependencies=[Depends(_auth)])
async def memory_fact_pin(fact_id: int) -> dict:
    """把一条活跃事实永久保留：强度拉满、半衰期推远，不再衰减。

    :param fact_id: 目标事实 ID。
    :return: ``ok`` 与本次操作的流水 ``operationId``。
    :raises fastapi.HTTPException: 事实不存在 404；已失效/已冻结/已 pin 409；服务未就绪 503。
    副作用：更新 facts 衰减五字段并写流水；发 memory_fact_pinned 事件。
    """
    store = _curate_store_or_503()
    op_id = await _run_curate_op(
        curate.pin_fact, store, fact_id, current_time(), action='事实永久保留',
    )
    return {'ok': True, 'operationId': op_id}


@router.post('/api/memory/facts/{fact_id}/unpin', dependencies=[Depends(_auth)])
async def memory_fact_unpin(fact_id: int) -> dict:
    """取消一条事实的永久保留，半衰期回到其类型的自然值。

    :param fact_id: 目标事实 ID。
    :return: ``ok`` 与本次操作的流水 ``operationId``。
    :raises fastapi.HTTPException: 事实不存在 404；当前未 pin 409；服务未就绪 503。
    副作用：更新 facts 衰减五字段并写流水；发 memory_fact_unpinned 事件。
    """
    store = _curate_store_or_503()
    op_id = await _run_curate_op(
        curate.unpin_fact, store, fact_id, current_time(), action='事实取消永久保留',
    )
    return {'ok': True, 'operationId': op_id}


@router.post('/api/memory/facts/{fact_id}/replace', dependencies=[Depends(_auth)])
async def memory_fact_replace(fact_id: int, body: MemoryFactReplaceBody) -> dict:
    """人工取代一条事实：以新正文写新行，旧行标为由新行取代。

    :param fact_id: 被取代的旧事实 ID。
    :param body: 新正文；去空白后不能为空，且不能与原事实同义。
    :return: ``ok``、流水 ``operationId``、新行 ``newFactId`` 与同槽冲突
        ``conflictWith``。
    :raises fastapi.HTTPException: 事实不存在 404；已失效 409；正文非法 400；
        服务未就绪 503。
    副作用：写入 facts/facts_fts 与 op=replace 的流水并提交；发 memory_fact_replaced 事件。
    """
    store = _curate_store_or_503()
    written = await _run_curate_op(
        curate.replace_fact, store, fact_id, body.content, current_time(),
        action='事实人工取代',
    )
    return {
        'ok': True,
        'operationId': written.operation_id,
        'newFactId': written.fact_id,
        'conflictWith': written.conflict_with,
    }


@router.get('/api/memory/conflicts', dependencies=[Depends(_auth)])
async def memory_conflict_groups(personId: int | None = Query(default=None)) -> dict:
    """聚合槽位冲突组：同一 (人物, 槽位) 下至少两条活跃有效的事实。

    :param personId: 可选人物过滤；缺省时全库聚合。
    :return: ``groups`` 列表，members 按事实 ID 升序并带当前留存度。
    :raises fastapi.HTTPException: 聊天服务未初始化时 503；查询失败时 500。
    副作用：只读 facts 与 identities 表。
    """
    store = _curate_store_or_503()
    groups = await _run_curate_op(
        curate.conflict_groups, store, personId, current_time(), action='冲突组读取',
    )
    return {
        'groups': [
            {
                'personId': group['person_id'],
                'personName': group['person_name'],
                'slot': group['slot'],
                'members': [
                    {
                        'id': member['id'],
                        'kind': member['kind'],
                        'content': member['content'],
                        'originKind': member['origin_kind'],
                        'retention': member['retention'],
                        'strength': member['strength'],
                        'halfLifeHours': member['half_life_hours'],
                        'updatedAt': member['updated_at'],
                    }
                    for member in group['members']
                ],
            }
            for group in groups
        ],
    }


@router.post('/api/memory/conflicts/resolve', dependencies=[Depends(_auth)])
async def memory_conflict_resolve(body: MemoryConflictResolveBody) -> dict:
    """裁决一组槽位冲突：保留 keepFactId，把 dropFactId 标为失效。

    :param body: 保留与废弃的事实 ID；两条须同人、同非空槽位且均活跃有效。
    :return: ``ok`` 与本次操作的流水 ``operationId``。
    :raises fastapi.HTTPException: 事实不存在 404；状态不允许 409；
        组合不合法 400；服务未就绪 503。
    副作用：更新 drop 行 superseded_by 并写流水；发 memory_conflict_resolved 事件。
    """
    store = _curate_store_or_503()
    op_id = await _run_curate_op(
        curate.adjudicate, store, body.keep_fact_id, body.drop_fact_id, current_time(),
        action='冲突裁决',
    )
    return {'ok': True, 'operationId': op_id}


@router.get('/api/memory/operations', dependencies=[Depends(_auth)])
async def memory_operation_log(
    personId: int | None = Query(default=None),
    factId: int | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
) -> dict:
    """按时间倒序读取事实操作流水，人工与自动链路的改动都在其中。

    :param personId: 可选人物过滤。
    :param factId: 可选事实过滤。
    :param limit: 最多返回的条数，1 到 200，默认 50。
    :return: ``operations`` 列表；``prev`` 为解析后的字典，``factContent``
        为被操作事实的正文。
    :raises fastapi.HTTPException: 聊天服务未初始化时 503；查询失败时 500。
    副作用：只读 fact_operations 与 facts 表。
    """
    store = _curate_store_or_503()
    operations = await _run_curate_op(
        curate.operation_log, store, personId, factId, limit, action='操作流水读取',
    )
    return {
        'operations': [
            {
                'id': op['id'],
                'at': op['at'],
                'actor': op['actor'],
                'op': op['op'],
                'personId': op['person_id'],
                'factId': op['fact_id'],
                'factContent': op['fact_content'],
                'relatedFactId': op['related_fact_id'],
                'prev': op['prev'],
                'undoneBy': op['undone_by'],
                'undoOf': op['undo_of'],
            }
            for op in operations
        ],
    }


@router.post('/api/memory/operations/{op_id}/undo', dependencies=[Depends(_auth)])
async def memory_operation_undo(op_id: int) -> dict:
    """撤销一条操作流水：把受影响的 facts 行写回操作前的值。

    :param op_id: 被撤销的流水行 ID。
    :return: ``ok`` 与新写入的 undo 流水 ``operationId``。
    :raises fastapi.HTTPException: 流水不存在 404；已撤销或本身是撤销 409；
        服务未就绪 503。
    副作用：回写 facts 行、写 op=undo 的流水并互链撤销链；发 memory_operation_undone 事件。
    """
    store = _curate_store_or_503()
    op_id_new = await _run_curate_op(
        curate.undo_operation, store, op_id, current_time(), action='操作撤销',
    )
    return {'ok': True, 'operationId': op_id_new}


def _emoji_library_or_503() -> Any:
    """返回已装配的表情包库，未初始化时按 503 拒绝。"""

    library = app_state.emoji_library
    if library is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail='表情包库尚未初始化',
        )
    return library


class EmojiBanBody(BaseModel):
    """封禁请求体：只带可选原因。"""

    reason: str = ''


class EmojiBatchBanBody(BaseModel):
    """批量封禁请求体：一组内容哈希与整批共用的可选原因。"""

    model_config = ConfigDict(extra='forbid')

    hashes: List[str] = Field(min_length=1, max_length=200)
    reason: str = ''


class EmojiBatchBody(BaseModel):
    """批量解封与批量删除的请求体：只带一组内容哈希。"""

    model_config = ConfigDict(extra='forbid')

    hashes: List[str] = Field(min_length=1, max_length=200)


@router.get('/api/emojis', dependencies=[Depends(_auth)])
async def emoji_entries(
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    banned: bool | None = Query(default=None),
    order: ListOrder = Query(default='time_desc'),
) -> dict:
    """分页浏览表情包库，附带库容量总览。

    默认按入库时间倒序（后入库的排在最前）。``use_asc`` 一档与后台淘汰同口径
    （use_count 升序、last_used_at 升序），选它时页面看到的先后就是真的会先被
    淘汰的先后；未使用过的记录 last_used_at 为 null，在该档排在最前。

    :param limit: 页大小，1 到 200，默认 50。
    :param offset: 偏移量，从 0 起。
    :param banned: ``true`` 只看已封禁、``false`` 只看未封禁、省略则不筛选。
    :param order: 排序口径，默认 ``time_desc``；取值见
        :data:`src.core.services.media.emoji._PAGE_ORDER_CLAUSES`。
    :return: entries 表情包记录列表、total 当前筛选下的条数与 stats 容量
        总览。``total`` 跟着筛选走（否则翻页会翻出空白页），而 stats 里的数
        始终是全库口径。
    :raises fastapi.HTTPException: 服务未初始化 503；查询失败 500。

    副作用：
        只读 emoji 表、封禁表与目录元数据，不修改任何内容。
    """
    library = _emoji_library_or_503()
    try:
        entries = await run_in_thread(library.page, limit, offset, banned, order)
        total = await run_in_thread(library.count_entries, banned)
        stats = await run_in_thread(library.stats)
    except Exception as exc:
        logger.exception('emoji_query_failed')
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f'表情包列表查询失败：{exc}',
        ) from exc
    return {
        'entries': entries,
        'total': total,
        'stats': stats,
        'limit': limit,
        'offset': offset,
    }


@router.get('/api/emojis/{content_hash}/thumbnail', dependencies=[Depends(_auth)])
async def emoji_thumbnail(content_hash: str) -> Response:
    """返回一张表情包的原图字节，供管理页缩略图使用。

    :param content_hash: 64 位十六进制内容哈希。
    :return: 按扩展名给出 MIME 类型的图片响应。
    :raises fastapi.HTTPException: 服务未初始化 503；哈希非法 400；记录或
        文件不存在 404。
    """
    library = _emoji_library_or_503()
    try:
        path = await run_in_thread(library.file_path, content_hash)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    if path is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail='表情包记录或文件不存在',
        )
    try:
        data = await run_in_thread(path.read_bytes)
    except OSError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f'表情包文件读取失败：{exc}',
        ) from exc
    media_type = {
        '.gif': 'image/gif',
        '.png': 'image/png',
        '.webp': 'image/webp',
        '.jpg': 'image/jpeg',
        '.jpeg': 'image/jpeg',
    }.get(path.suffix.lower(), 'image/jpeg')
    return Response(content=data, media_type=media_type)


@router.post('/api/emojis/{content_hash}/ban', dependencies=[Depends(_auth)])
async def emoji_ban(content_hash: str, body: EmojiBanBody) -> dict:
    """按内容哈希封禁一张图；封禁独立于 emoji 行存在。

    :param content_hash: 64 位十六进制内容哈希。
    :param body: 可选封禁原因。
    :return: ok 与本次是否新增封禁。
    :raises fastapi.HTTPException: 服务未初始化 503；哈希非法 400。
    """
    library = _emoji_library_or_503()
    try:
        banned = await run_in_thread(library.ban, content_hash, body.reason)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    return {'ok': True, 'banned': banned}


@router.post('/api/emojis/{content_hash}/unban', dependencies=[Depends(_auth)])
async def emoji_unban(content_hash: str) -> dict:
    """解除一条封禁记录。

    :param content_hash: 64 位十六进制内容哈希。
    :return: ok 与本次是否确实删除了封禁。
    :raises fastapi.HTTPException: 服务未初始化 503；哈希非法 400。
    """
    library = _emoji_library_or_503()
    try:
        unbanned = await run_in_thread(library.unban, content_hash)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    return {'ok': True, 'unbanned': unbanned}


@router.delete('/api/emojis/{content_hash}', dependencies=[Depends(_auth)])
async def emoji_delete(content_hash: str) -> dict:
    """删除一条表情包记录及其磁盘文件。

    :param content_hash: 64 位十六进制内容哈希。
    :return: ok 与本次是否确实删除了记录。
    :raises fastapi.HTTPException: 服务未初始化 503；哈希非法 400。
    """
    library = _emoji_library_or_503()
    try:
        removed = await run_in_thread(library.remove, content_hash)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    return {'ok': True, 'removed': removed}


@router.post('/api/emojis/batch-ban', dependencies=[Depends(_auth)])
async def emoji_batch_ban(body: EmojiBatchBanBody) -> dict:
    """批量封禁，语义与逐条封禁完全一致，只省往返。

    单次上限 200 条，与列表路由的 ``limit`` 上限同值；界面的选择集跨页累积，
    由前端按这个值分批发出。整批不是一个事务：中途遇到非法哈希会 400，此前的
    条目已经写入——封禁是幂等的，重发整批只会跳过已封禁的条目。

    :param body: 含 ``hashes`` 与整批共用 ``reason`` 的请求体。
    :return: ``banned`` 本次新增封禁条数与 ``requested`` 请求条数；已封禁的
        条目不计入 ``banned``。
    :raises fastapi.HTTPException: 服务未初始化 503；任一哈希非法 400。
    副作用：向封禁表写入若干行；封禁按内容哈希独立生效，与 emoji 行无关。
    """
    library = _emoji_library_or_503()
    try:
        banned = await run_in_thread(library.ban_many, body.hashes, body.reason)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    logger.info('emoji_batch_banned', banned=banned, requested=len(body.hashes))
    return {'ok': True, 'banned': banned, 'requested': len(body.hashes)}


@router.post('/api/emojis/batch-unban', dependencies=[Depends(_auth)])
async def emoji_batch_unban(body: EmojiBatchBody) -> dict:
    """批量解封，语义与逐条解封完全一致。

    :param body: 含 ``hashes`` 的请求体。
    :return: ``unbanned`` 实际删除的封禁条数与 ``requested`` 请求条数。
    :raises fastapi.HTTPException: 服务未初始化 503；任一哈希非法 400。
    副作用：从封禁表删除若干行；这些图再次出现在聊天里时可以重新入库。
    """
    library = _emoji_library_or_503()
    try:
        unbanned = await run_in_thread(library.unban_many, body.hashes)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    logger.info('emoji_batch_unbanned', unbanned=unbanned, requested=len(body.hashes))
    return {'ok': True, 'unbanned': unbanned, 'requested': len(body.hashes)}


@router.post('/api/emojis/batch-delete', dependencies=[Depends(_auth)])
async def emoji_batch_delete(body: EmojiBatchBody) -> dict:
    """批量删除记录及其磁盘文件，语义与逐条删除完全一致。

    与批量封禁的分工：删除只清掉这一份记录与文件，同一张图再次出现在聊天里仍会
    重新入库；要让它永远进不来必须封禁——封禁按内容哈希独立保存，不随记录消失。

    :param body: 含 ``hashes`` 的请求体；库中不存在的条目静默跳过。
    :return: ``removed`` 实际删除的记录条数与 ``requested`` 请求条数。
    :raises fastapi.HTTPException: 服务未初始化 503；任一哈希非法 400。
    副作用：删除若干行记录并尝试删除对应磁盘文件；文件删除失败只记录警告，
        由孤儿清理任务兜底。
    """
    library = _emoji_library_or_503()
    try:
        removed = await run_in_thread(library.remove_many, body.hashes)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    logger.info('emoji_batch_removed', removed=removed, requested=len(body.hashes))
    return {'ok': True, 'removed': removed, 'requested': len(body.hashes)}


@router.post('/system/config/reload', dependencies=[Depends(_auth), Depends(_require_loopback)])
async def system_config_reload() -> dict:
    """重读配置目录并热应用第 1 类字段；失败时保持原配置并完整报错。

    与重启的区别：模型客户端、日志管道、可选服务装配等启动期形态（第 2 类）
    不受影响，变更清单里会逐字段标注「需要重启才生效」；被拷进实例属性的
    第 3 类同样只标注不生效。不做「失败就用旧配置继续跑」的静默兜底——
    校验不过直接报错，进程保持原配置，日志与 WebUI 都能看到原因。

    :return: ``ok`` 恒为真；``changedFields`` 为标注后的变更字段行，
        空列表表示配置没有变化。

    :raises fastapi.HTTPException: 配置读取或校验失败时 400，detail 带完整原因；
        此时全局配置保持原状，本次重载没有生效。

    副作用：
        成功路径替换进程级配置单例并通知持有方（控制台信息框加
        ``config_reloaded`` 日志事件）；失败路径以 ``config_reload_failed``
        落完整 traceback。
    """
    try:
        _, summary = await asyncio.to_thread(reload_config)
    except ConfigApplicationError as exc:
        logger.exception('config_reload_failed')
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f'配置重载未完整生效：{exc}；请检查日志并修正应用失败的服务。',
        ) from exc
    except Exception as exc:
        logger.exception('config_reload_failed')
        print_box('配置热重载失败', [
            '已保持原配置继续运行，本次重载没有生效。',
            f'原因：{exc}',
        ])
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f'配置重载失败，已保持原配置：{exc}',
        ) from exc
    print_box('配置热重载完成', summary if summary else ['没有字段发生变化。'])
    return {'ok': True, 'changedFields': summary}
