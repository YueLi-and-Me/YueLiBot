"""定义平台接入层共享的不可变引用、上下文、消息和投递回执。

这些数据类只描述已经完成归属解析的数据，不负责数据库读写、协议解析或消息
发送。``StreamRegistry`` 创建的引用由本模块的数据类承载，并在主体服务、平台
驱动和观察事件之间传递。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import List, Literal, Tuple

from .forward import ForwardMessageTree
from .group_history import SharedGroupHistory
from .voice import validate_voice_data


PersonKind = Literal['contact', 'owner']
StreamKind = Literal['desktop', 'direct', 'group']


@dataclass(frozen=True)
class PersonRef:
    """已存在人物的稳定数据库引用。

    ``kind`` 区分普通联系人和配置确定的 owner；``first_seen_at`` 使用统一的
    毫秒时间戳。
    """

    id: int
    kind: PersonKind
    first_seen_at: int


@dataclass(frozen=True)
class IdentityRef:
    """人物在某个平台上的外部身份和当前展示名。"""

    platform: str
    external_id: str
    display_name: str


@dataclass(frozen=True)
class GroupMembershipRef:
    """人物在一个 QQ 群会话中的当前群名片记录。"""

    stream_id: int
    group_external_id: str
    group_card: str
    updated_at: int
    # 群名来自 streams.display_name；协议端没拉到群名时为空串，渲染侧退回群号。
    group_display_name: str = ''


@dataclass(frozen=True)
class StreamRef:
    """已存在会话分区的稳定数据库引用。"""

    id: int
    platform: str
    kind: StreamKind
    external_id: str
    # 数据库列允许 NULL；注册表在边界处统一规范为空串，业务层无需反复判空。
    display_name: str = ''


@dataclass(frozen=True)
class ConversationContext:
    """一条入站消息的会话、人物、平台身份和关系信号判据。"""

    stream: StreamRef
    person: PersonRef
    identity: IdentityRef | None = None
    group_card: str = ''
    # 在更新注册表之前读出的同群旧名称，供首次启用来源快照时比较。
    previous_nickname: str | None = None
    previous_group_card: str | None = None

    @property
    def relationship_signals_enabled(self) -> bool:
        """判断上下文是否允许应用 owner 关系信号。

        :return: ``person.kind`` 为 ``owner`` 时返回 ``True``，与消息来源平台无关。
        """
        return self.person.kind == 'owner'


@dataclass(frozen=True)
class VideoSource:
    """一个视频段的下载来源；``url`` 或 ``file`` 缺失时留空串以对齐 [视频] 占位。

    ``url`` 是 QQ 多媒体直链，会过期且无法重取；``file`` 形如 ``<内容 MD5>.mp4``，
    不下载也能当进程内缓存键。适配器只交这两个事实，看不看、怎么看全由主体判断。
    """

    url: str = ''
    file: str = ''


@dataclass(frozen=True)
class InboundMessage:
    """已完成会话与人物归属解析的入站消息。"""

    text: str
    context: ConversationContext
    mentioned_me: bool = False
    external_message_id: str | None = None
    bot_name: str | None = None
    image_sources: tuple[str, ...] = ()
    emoji_sources: tuple[str, ...] = ()
    emoji_sub_types: tuple[int, ...] = ()
    # 视频段来源；顺序与 text 中的 [视频] 占位符一致，缺来源的项留空串。
    video_sources: tuple[VideoSource, ...] = ()
    # 入口门控判定过的戳一戳事实，随消息传到批次门控。两层门控必须读同一份事实：
    # 戳一戳的正文由适配器合成，其中的 Bot 名字不得参与名字匹配，窗口计数也只在
    # 入口登记一次，批次侧重算等于重复记账。
    poked_me: bool = False
    pokes_in_window: int = 0
    # 本条是「有人回复了 Bot 自己发的消息」，由平台适配器查询被引用消息发送者后
    # 给出。入口门控、批次门控与视频理解的相关性判定读同一份事实，不重算。
    replied_to_me: bool = False
    # 用户亲手写的文字里出现了 Bot 的名字/别名，由入口按 bot.toml 的称呼配置算好
    # 后传入；引用摘要等适配器合成的转述不计。
    name_mentioned: bool = False
    # 正文中用户亲手输入的部分，不含引用摘要、提及显示名与表情等适配器合成的转述；
    # None 表示适配器未单独提交，按 text 全部由用户所写处理。主体据此判断一条补发
    # 是否带来了新内容，只补表情包或戳一戳时为空串。
    authored_text: str | None = None
    bot_account: str = ''
    # 已由平台适配器完整解析的合并转发根树；主体按内部消息 ID 放入有界会话缓存，
    # 模型只能通过只读工具逐层浏览，不把整棵树直接拼进聊天正文。
    forward_messages: Tuple[ForwardMessageTree, ...] = ()
    # 仅本次私聊查询使用，不与入站正文合并。
    shared_group_history: SharedGroupHistory | None = None
    # 只接受适配器从协议段提取的引用，不解析用户手写的编号。
    quoted_ids: Tuple[str, ...] = ()

    def __post_init__(self) -> None:
        """校验表情包来源与协议子类型逐项对齐。"""

        if len(self.emoji_sources) != len(self.emoji_sub_types):
            raise ValueError('入站表情包来源与 sub_type 数量必须一致')


@dataclass(frozen=True)
class OutboundMessage:
    """待投递的非桌面回复，包含文本分句和可选表情包图片引用。"""

    stream: StreamRef
    segments: List[str]
    emoji_refs: tuple[str, ...] = ()
    emoji_sub_types: tuple[int, ...] = ()
    # 普通图片的本地路径，与表情包分开走。
    #
    # 不复用 emoji_refs 把 sub_type 做成可选：
    # - 现象：带 sub_type 的 OneBot 图片段会被客户端当成贴纸／表情显示，不带才是普通图片。
    # - 原因：两者只差一个字段，合并后「这一项是表情还是图片」就成了一个可为空的隐含状态。
    # - 后果：出错时表现为「图片莫名其妙变成了表情」，从现象根本看不出是哪一层填错。
    image_refs: tuple[str, ...] = ()
    # 每个发送批次（每条文字一批、每张表情包一批、每张图片一批）发出前的停顿，按
    # 「文字、表情包、图片」的顺序逐项对齐；首项为同会话跨轮最短间隔，已有的空闲时间抵扣。
    # 节奏由主体按人格配置算好，适配器只负责照做，避免打字速度这类角色行为参数
    # 散落到各平台适配器里各算一套。
    batch_delays_ms: tuple[int, ...] = ()
    # 第一条气泡要引用的平台消息编号；为空表示不引用。
    # 群里消息滚动快、Bot 生成又要十几秒，不带指向的回复落地时已经被别的话题冲开，
    # 旁观者看不出在回谁。引用与否由投递层按「目标之后是否已有人插话」判定，
    # 不进入模型的动作头，避免多一个可写错的协议字段。
    quote_external_message_id: str | None = None
    # 发起本次投递的回合编号，随出站报文传给适配器，仅在投递失败时被原样回传，
    # 使失败能落到发起它的那一轮上。0 表示调用方没有回合上下文（如后台补发）。
    turn_id: int = 0
    # 与 segments 对齐；空串发文字，非空项发对应语音，不重复发送台词。
    voice_data: Tuple[str, ...] = ()
    # 同一回合可以有两次独立投递。仅要求协议端确认时指定本次投递标识。
    receipt_id: str = ''

    def __post_init__(self) -> None:
        """校验表情包引用与协议子类型对齐，以及停顿覆盖全部发送批次。"""

        validate_voice_data(self.voice_data, len(self.segments))
        if len(self.emoji_refs) != len(self.emoji_sub_types):
            raise ValueError('出站表情包引用与 sub_type 数量必须一致')
        if self.batch_delays_ms and (
            len(self.batch_delays_ms)
            != len(self.segments) + len(self.emoji_refs) + len(self.image_refs)
        ):
            raise ValueError('出站发送批次与打字停顿数量必须一致')


@dataclass(frozen=True)
class OutboundReaction:
    """待投递的一次表情回应：给某条已有消息贴一个表情，不产生新消息。

    与 :class:`OutboundMessage` 分开而不是塞进它的可选字段，是因为两者在平台上是
    完全不同的动作（发消息 vs 给消息贴表情），共用一个类型会让「segments 为空但
    reaction 非空」这种半合法状态成为常态，校验只能靠约定。

    :ivar stream: 目标会话；表情回应目前只在群聊有意义。
    :ivar target_external_message_id: 被回应消息的平台编号。内部消息 ID 发不出去，
        必须已经回填过平台编号；没有编号的历史消息不可被回应。
    :ivar reaction: 语义反应标识，取自协议的封闭词表；平台编号由适配器映射。
    """

    stream: StreamRef
    target_external_message_id: str
    reaction: str
    # 语义同 :class:`OutboundMessage.turn_id`。
    turn_id: int = 0

    def __post_init__(self) -> None:
        """拒绝空目标编号与空反应标识，避免空洞进入平台调用。"""
        if not self.target_external_message_id.strip():
            raise ValueError('表情回应必须指定被回应消息的平台编号')
        if not self.reaction.strip():
            raise ValueError('表情回应标识不能为空')


@dataclass(frozen=True)
class OutboundPoke:
    """待投递的一次戳一戳：戳某个人，不产生消息也不贴在某条消息上。

    与 :class:`OutboundReaction` 分开的理由同样是「平台上是两个不同动作」：
    表情回应作用于消息，戳一戳作用于人，目标空间不同。

    :ivar stream: 目标会话；戳一戳目前只在群聊开放。
    :ivar target_external_id: 被戳者在该平台的外部标识（QQ 号）。
    """

    stream: StreamRef
    target_external_id: str
    # 语义同 :class:`OutboundMessage.turn_id`。
    turn_id: int = 0

    def __post_init__(self) -> None:
        """拒绝空目标标识，避免空洞进入平台调用。"""
        if not self.target_external_id.strip():
            raise ValueError('戳一戳必须指定被戳者的平台标识')


@dataclass(frozen=True)
class DeliveryReceipt:
    """一次平台投递的可追踪结果。

    ``external_message_ids`` 允许具体驱动回填平台返回的消息编号；不支持编号
    的通道返回空列表。
    """

    platform: str
    stream_id: int
    external_message_ids: List[str]
