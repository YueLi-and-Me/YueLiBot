"""实现三层记忆的 SQLite 读写、事务更新和相关内容召回。

调用方注入已打开的 ``sqlite3.Connection``，本模块不决定数据库文件位置；因此
生产环境可由统一连接管理器控制迁移和生命周期，测试可使用 ``:memory:`` 隔离。
``messages`` 保存近期对话，``episodes`` 保存摘要，``facts`` 保存带强度和遗忘
曲线的结构化事实。衰减、相似度和分词算法分别由同目录模块提供。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import (
    AbstractSet, Any, Iterable, Iterator, Mapping, Optional, Sequence, TypeVar,
)

import json
import sqlite3

from .decay import (
    FREEZE, DecayState, evaluate, freeze_due_at, half_life_for,
    relevance_from_bm25, reinforce, retention, score,
)
from .dense import (
    cosine_scores, fused_relevance, q8_cosine, q8_matrix, query_unit_vector, top_k,
)
from .quantize import quantize
from .relay import record_relay
from .similarity import exact_key, is_same_fact
from .scope import (
    ORIGIN_DIRECT, ORIGIN_GROUP, ORIGIN_LEGACY, SCOPE_ALL, fact_visible_in_stream,
)
from .tokenize import index_tokens, match_query, words
from .tuning import blend_score

from src.core.platform_io.types import ConversationContext, InboundMessage
from src.core.runtime.clock import now as current_time
from src.core.db.schema import DDL, SCHEMA_VERSION, SEED
from src.core.observe import events as trace


_PENDING_PROMISES_KEY = 'pending_promises'

# 历史消息检索的查询词上限。LIKE 条件按 OR 拼接，词数越多预筛越接近全表扫描，
# 而排在后面的低频词对命中排序几乎没有贡献。
_MESSAGE_QUERY_TERMS = 6
# 历史消息检索的预筛行数硬上界。没有 FTS 索引，靠这个上界把最坏情况钉死；
# 超出上界时优先保留时间靠后的消息，与「最近提过的那次」这一检索意图一致。
_MESSAGE_SCAN_LIMIT = 200

# 事实读取入口的「已被纠正」过滤条件，首个占位参数传 ``int(exclude_marked)``；
# 查询里事实表的别名必须是 ``f``。标记由反馈纠错写入 ``memory_feedback_results``，
# 条件放在 ``WHERE`` 里，先于 ``LIMIT`` 生效：被纠正的事实不占任何截断名额。
_MARKED_FILTER_SQL = (
    '(? = 0 OR NOT EXISTS (SELECT 1 FROM memory_feedback_results r'
    ' WHERE r.fact_id = f.id AND r.marked = 1))'
)

# 助手动作伪消息既要进入普通历史供 Bot 回看，又不能被后台模型当成亲口说过的话。
# 格式化与识别共用这些片段，避免写入方和消费方各维护一套字符串口径。
_ASSISTANT_POKE_ACTION_PREFIX = '[戳了戳 '
_ASSISTANT_REACTION_ACTION_PREFIX = '[给消息 '
_ASSISTANT_REACTION_ACTION_SEPARATOR = ' 贴了个「'
_ASSISTANT_REACTION_ACTION_SUFFIX = '」]'


def format_assistant_poke_action(target_name: str) -> str:
    """格式化一条成功戳一戳的助手动作历史。"""

    return f'{_ASSISTANT_POKE_ACTION_PREFIX}{target_name}]'


def format_assistant_reaction_action(target_message_id: int, reaction: str) -> str:
    """格式化一条成功贴表情回应的助手动作历史。"""

    return (
        f'{_ASSISTANT_REACTION_ACTION_PREFIX}{target_message_id}'
        f'{_ASSISTANT_REACTION_ACTION_SEPARATOR}{reaction}'
        f'{_ASSISTANT_REACTION_ACTION_SUFFIX}'
    )


def is_assistant_action_message(content: str | None) -> bool:
    """判断助手消息是否为本模块定义的动作历史，而非真实发言。

    只识别两个写入函数产生的完整结构；普通的方括号发言、空括号和结构不完整的
    文本都返回 ``False``，避免把 Bot 正常说出的 ``[...]`` 内容排除在学习与抽取之外。
    """

    text = (content or '').strip()
    if text.startswith(_ASSISTANT_POKE_ACTION_PREFIX) and text.endswith(']'):
        target_name = text[len(_ASSISTANT_POKE_ACTION_PREFIX):-1]
        return bool(target_name.strip())
    if not (
        text.startswith(_ASSISTANT_REACTION_ACTION_PREFIX)
        and text.endswith(_ASSISTANT_REACTION_ACTION_SUFFIX)
    ):
        return False
    body = text[
        len(_ASSISTANT_REACTION_ACTION_PREFIX):-len(_ASSISTANT_REACTION_ACTION_SUFFIX)
    ]
    target_message_id, separator, reaction = body.partition(
        _ASSISTANT_REACTION_ACTION_SEPARATOR,
    )
    return bool(separator and target_message_id.isdecimal() and reaction.strip())


@dataclass
class StoredMessage:
    """表示从 L1 工作记忆读取的一条消息。

    :ivar role: 消息角色，通常为 `user` 或 `assistant`。
    :ivar content: 消息正文。
    :ivar created_at: 创建时间的 Unix 毫秒时间戳。
    :ivar sender_person_id: 发送者人物 ID；助手消息可为 `None`。
    :ivar message_id: 消息表主键，用于按批次重建交错落库后的逻辑顺序。
    """

    role: str   # 'user' | 'assistant'
    content: str
    created_at: int
    sender_person_id: int | None
    message_id: int


@dataclass
class FactInput:
    """表示待写入 L3 事实的内容、分类与账本字段。

    :ivar content: 事实正文。
    :ivar kind: 事实类型，默认值为 `未分类`。
    :ivar slot: 单值槽位名（居住地、职业、生日……）；空串表示多值事实，
        多值事实之间永不判冲突。
    :ivar supersedes: 显式声明取代的既有事实 ID；``0`` 表示不取代。
    :ivar origin_kind: 本条事实被听见的场合，取值 ``direct`` / ``group`` /
        ``legacy``。由抽取层按本批会话类型声明；默认 ``legacy`` 只兜底
       「调用方未声明来源」的情形——它意味着按改造前的存量口径放行，
        生产路径必须显式传值，不许把默认值写进真实链路。
    :ivar actor: 本次写入的来源操作者，取值 ``auto``（运行期抽取）/ ``n4``
        （反馈纠错）/ ``manual``（人工管理）；发生显式取代时落进事实操作流水，
        默认 ``auto`` 保持既有调用方行为不变。
    """

    content: str
    kind: str = '未分类'
    slot: str = ''
    supersedes: int = 0
    origin_kind: str = ORIGIN_LEGACY
    actor: str = 'auto'


@dataclass
class FactWrite:
    """表示 ``MemoryStore.add_fact`` 的一次写入结果。

    :ivar fact_id: 新建或被强化的事实 ID；正文归一化后为空、未写入时为 ``0``。
    :ivar created: 本次是否新建了行；``False`` 表示命中相似事实、只做了强化。
    :ivar conflict_with: 同一 ``(person_id, slot)`` 下仍活跃的其他事实 ID；
        空列表表示没有冲突。冲突只上报不解决：两条都保留，由提示词并排呈现。
    :ivar superseded: 本次被显式取代（回填 ``superseded_by``）的旧行 ID；
        ``0`` 表示没有发生取代。
    :ivar origin_promoted: 本次强化是否把既有行的来源从 ``direct`` 升格为
        ``group``。升格是唯一允许的改写方向——direct 被群聊重说即视为已公开；
        新建行落库不是改写，恒为 ``False``。
    :ivar operation_id: 本次取代写入的事实操作流水 ID；未发生取代时为 ``0``。
        人工管理链路靠它把流水号带回给调用方。
    """

    fact_id: int
    created: bool = False
    conflict_with: list[int] = field(default_factory=list)
    superseded: int = 0
    origin_promoted: bool = False
    operation_id: int = 0


@dataclass
class RecalledFact:
    """表示召回结果中的事实及其排序指标。

    :ivar id: facts 表主键。
    :ivar kind: 事实类型。
    :ivar content: 事实正文。
    :ivar retention: 当前留存度。
    :ivar score: 当前召回排序分数。
    """

    id: int
    kind: str
    content: str
    retention: float
    score: float
    lexical_relevance: float = field(default=0.0, repr=False, compare=False)
    # 行内 SQ8 向量（带格式头）；重排与稠密通道只读它，不读 float32 原向量列。
    embedding_q8: bytes | None = field(default=None, repr=False, compare=False)
    half_life_hours: float = field(default=0.0, repr=False, compare=False)


@dataclass
class ScopedFact(RecalledFact):
    """表示跨人物召回时附带归属人物的事实。

    :ivar person_id: 事实所属人物 ID；跨人物召回必须带上它，否则渲染观察时
        无法说明「这是关于谁的」，多人群聊里等同于把事实说成无主信息。
    """

    person_id: int = 0


# 重排保留候选的具体类型：传入 ScopedFact 就返回 ScopedFact，调用方仍可读 person_id。
_FactT = TypeVar('_FactT', bound=RecalledFact)


@dataclass
class StoredFact(RecalledFact):
    """表示包含冻结状态和下次评估时间的完整事实记录。

    :ivar due_at: 下次衰减评估时间戳，默认值为 0。
    :ivar frozen: 是否已冻结，默认值为 `False`。
    """

    due_at: int = 0
    frozen: bool = False


# 归档占位情节的 kind。摘要模型对某一批消息确定性失败（例如被内容策略拒绝）时，
# 用它占住归档位让待摘要队列继续前进，否则同一批会被无限重投。
#
# 占位情节不写 cues，因此 recall_episodes 的 FTS 路径检索不到它；只有
# recent_episodes 按时间倒序取，必须显式排除，否则占位文本会当作真实情节
# 进入工作记忆上下文。all_episodes 不排除，让它在 WebUI 里可见。
UNSUMMARIZED_KIND = 'unsummarized'


@dataclass
class RecalledEpisode:
    """表示情节记忆召回结果。

    :ivar id: episodes 表主键。
    :ivar summary: 情节摘要。
    :ivar kind: 情节类型。
    :ivar ended_at: 情节结束时间戳。
    :ivar score: 召回排序分数。
    """

    id: int
    summary: str
    kind: str
    ended_at: int
    score: float


@dataclass
class EpisodeInput:
    """表示待写入 L2 情节记忆的摘要和关联消息。

    :ivar summary: 情节摘要正文。
    :ivar cues: 用于 FTS5 召回的线索列表。
    :ivar started_at: 情节开始时间戳。
    :ivar ended_at: 情节结束时间戳。
    :ivar message_ids: 要归档到该情节的消息 ID 列表。
    :ivar kind: 情节类型，默认值为 `conversation`。
    """

    summary: str
    cues: list[str]
    started_at: int
    ended_at: int
    message_ids: list[int]
    kind: str = 'conversation'


class MemoryStore:
    """封装消息、情节、事实和待办约定的 SQLite 读写。

    初始化时执行当前 DDL/SEED 并写入 schema 版本；数据库迁移应在构造此类之前由
    `db.migrations.manager` 完成。
    """

    def __init__(self, db: sqlite3.Connection) -> None:
        """绑定已打开的 SQLite 连接并确保当前表结构和种子存在。

        :param db: `check_same_thread=False` 的 SQLite 连接。
        副作用：执行 DDL、SEED、schema_version 写入并提交事务。
        :raises sqlite3.Error: 建表、种子写入或提交失败。
        """
        self._db = db
        db.executescript(DDL)
        db.executescript(SEED)
        db.execute(
            'INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)',
            ('schema_version', str(SCHEMA_VERSION))
        )
        db.commit()

    # ------------------------------------------------------------------ 属性
    def first_seen_at(self, person_id: int) -> int:
        """读取人物首次出现的 Unix 毫秒时间戳。

        :param person_id: persons 表主键。
        :return: 人物的 `first_seen_at`。
        :raises RuntimeError: 人物不存在。
        :raises sqlite3.Error: 查询失败。
        副作用：只读 persons 表。
        """
        row = self._db.execute(
            "SELECT first_seen_at FROM persons WHERE id = ?", (person_id,)
        ).fetchone()
        if row is None:
            raise RuntimeError(f"person {person_id} 不存在，必须先经 StreamRegistry 解析")
        return row[0]

    # ------------------------------------------------------------------ L1 工作记忆
    def append_message(
        self,
        stream_id: int,
        sender_person_id: int | None,
        role: str,
        content: str,
        now: int | None = None,
        external_message_id: str | None = None,
        *,
        source: ConversationContext | None = None,
        inbound: InboundMessage | None = None,
    ) -> int:
        """向指定 stream 的 L1 工作记忆追加一条消息。

        :param stream_id: 目标 stream ID。
        :param sender_person_id: 发送者人物 ID；`role='user'` 时必须非空。
        :param role: 消息角色。
        :param content: 消息正文。
        :param now: 可选创建时间戳；省略时读取当前毫秒时钟。
        :param external_message_id: 可选的平台原生消息编号；出站引用回复据此把
            内部消息 ID 还原成平台编号。桌面等无编号通道传 ``None``。
        :param inbound: 原始消息中的转发树与本人撰写的文字，按消息编号关联转述事件。
        :param source: 入站消息的原始上下文，用于同事务保存 QQ 群发言时的身份。
        :return: 新消息的数据库 ID。
        :raises ValueError: 用户消息缺少发送者人物 ID。
        :raises sqlite3.Error: 插入或提交失败。
        副作用：写入 messages 表并提交事务。
        """
        if role == 'user' and sender_person_id is None:
            raise ValueError('user 消息必须携带 sender_person_id')
        now = now if now is not None else current_time()
        # 插件改写正文期间可能已有下一条消息入站，必须使用这一条携带的账号与名片。
        with self._db:
            cur = self._db.execute(
                '''INSERT INTO messages
                       (stream_id, sender_person_id, role, content, created_at, external_message_id)
                   VALUES (?, ?, ?, ?, ?, ?)''',
                (stream_id, sender_person_id, role, content, now, external_message_id),
            )
            message_id = cur.lastrowid
            if message_id is None:
                raise RuntimeError('写入消息后未取得消息编号')
            if inbound is not None:
                if (role != 'user' or inbound.context.stream.id != stream_id
                        or inbound.context.person.id != sender_person_id):
                    raise ValueError('转述来源与消息归属不符')
                record_relay(self._db, inbound, message_id, now)
            if source is not None and source.stream.platform == 'qq' and source.stream.kind == 'group':
                identity = source.identity
                if (role != 'user' or source.person.id != sender_person_id or source.stream.id != stream_id
                        or identity is None or identity.platform != 'qq'):
                    raise ValueError('QQ 群消息来源与发言人或会话不符')
                self._db.execute(
                    '''INSERT INTO qq_message_sources
                           (message_id, stream_id, qq, nickname, group_card, sent_at,
                            previous_nickname, previous_group_card)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?)''',
                    (message_id, stream_id, identity.external_id, identity.display_name, source.group_card, now,
                     source.previous_nickname if source.previous_nickname != identity.display_name else None,
                     source.previous_group_card if source.previous_group_card != source.group_card else None),
                )
        return message_id

    def external_message_id(self, stream_id: int, id: int) -> str | None:
        """读取一条消息的平台原生编号。

        :param stream_id: 消息所属 stream ID，防止跨 stream 读到同号消息。
        :param id: 消息主键。
        :return: 平台消息编号；消息不存在、不属于该 stream 或入库时未带编号时返回 ``None``。
        :raises sqlite3.Error: 查询失败。
        """
        row = self._db.execute(
            'SELECT external_message_id FROM messages WHERE id = ? AND stream_id = ?',
            (id, stream_id)
        ).fetchone()
        if row is None:
            return None
        return row['external_message_id']

    def message_content(self, stream_id: int, id: int) -> str | None:
        """只读地取回一条消息的当前正文，供媒体描述回写以库里正文为底。

        同一条消息的图片、表情包与视频描述由不同后台任务补齐，完成先后不定；
        回写必须以库里当前正文为底再合并，先完成的任务结果才不会被后到的覆盖。

        :param stream_id: 消息所属 stream ID，防止跨 stream 读到同号消息。
        :param id: 消息主键。
        :return: 当前正文；消息不存在或不属于该 stream 时返回 ``None``。
        :raises sqlite3.Error: 查询失败。
        副作用：不修改任何数据。
        """
        row = self._db.execute(
            'SELECT content FROM messages WHERE id = ? AND stream_id = ?',
            (id, stream_id)
        ).fetchone()
        if row is None:
            return None
        return row['content']

    def update_message_content(self, stream_id: int, id: int, content: str) -> int:
        """用后台补齐后的正文替换一条已落库消息的内容。

        :param stream_id: 消息所属 stream ID。
        :param id: 消息主键。
        :param content: 替换后的非空消息正文。
        :return: 受影响的行数，正常情况下为 ``1``。
        :raises sqlite3.Error: 更新或提交失败。
        副作用：只更新匹配 stream 和主键的消息内容并提交事务。
        """
        cur = self._db.execute(
            'UPDATE messages SET content = ? WHERE id = ? AND stream_id = ?',
            (content, id, stream_id),
        )
        self._db.commit()
        return cur.rowcount

    def delete_message(self, stream_id: int, id: int) -> None:
        """删除指定 stream 中的一条消息。

        :param stream_id: 消息所属 stream ID。
        :param id: 消息主键。
        :return: 无返回值；目标不存在时不报错。
        :raises sqlite3.Error: 删除或提交失败。
        副作用：从 messages 表删除匹配行并提交事务。
        """
        self._db.execute('DELETE FROM messages WHERE id = ? AND stream_id = ?', (id, stream_id))
        self._db.commit()

    def iter_assistant_messages(self, stream_id: int) -> Iterator[StoredMessage]:
        """按消息编号倒序读取本会话的 Bot 历史，调用方取够台词后即可停止。

        用户消息、动作记录和无正文消息不能挤占台词窗口；包含已归档历史，
        避免摘要后刚说过的话突然脱离护栏。游标逐行读取，不加载整段会话。
        """
        cursor = self._db.execute(
            '''SELECT id, role, content, created_at, sender_person_id FROM messages
               WHERE stream_id = ? AND role = 'assistant' ORDER BY id DESC''',
            (stream_id,),
        )
        try:
            for row in cursor:
                yield StoredMessage(
                    role=row[1], content=row[2], created_at=row[3],
                    sender_person_id=row[4], message_id=row[0],
                )
        finally:
            cursor.close()

    def working_memory(
        self,
        stream_id: int,
        limit: int = 40,
        user_message_id_watermark: int | None = None,
    ) -> list[StoredMessage]:
        """读取指定 stream 尚未归档的最近工作记忆。

        :param stream_id: 目标 stream ID。
        :param limit: 最多返回的消息数，默认值为 40。
        :param user_message_id_watermark: 可选的本批末条用户消息 ID；水位后的用户消息不进入历史。
        :return: 按时间正序排列的 `StoredMessage` 列表。
        :raises sqlite3.Error: 查询失败。
        副作用：只读 messages 表。
        """
        if user_message_id_watermark is None:
            rows = self._db.execute(
                '''SELECT id, role, content, created_at, sender_person_id FROM messages
                   WHERE stream_id = ? AND episode_id IS NULL ORDER BY id DESC LIMIT ?''',
                (stream_id, limit),
            ).fetchall()
        else:
            rows = self._db.execute(
                '''SELECT id, role, content, created_at, sender_person_id FROM messages
                   WHERE stream_id = ? AND episode_id IS NULL
                   AND NOT (role = 'user' AND id > ?) ORDER BY id DESC LIMIT ?''',
                (stream_id, user_message_id_watermark, limit),
            ).fetchall()
        return [
            StoredMessage(
                role=r[1],
                content=r[2],
                created_at=r[3],
                sender_person_id=r[4],
                message_id=r[0],
            )
            for r in reversed(rows)
        ]

    def has_user_messages_after(self, stream_id: int, id: int) -> bool:
        """判断指定消息之后该 stream 是否还有别人发的消息。

        出站引用据此判断「这条回复落地时是否已经被别的发言冲开」：目标之后还有
        别人说话，说明旁观者已经看不出 Bot 在回哪一条，需要挂引用点明。只看
        ``role='user'``：Bot 自己这一轮的回复正文在投递前就已落库，算进来会让判据
        恒真。

        :param stream_id: 目标 stream ID。
        :param id: 作为分界的消息主键。
        :return: 存在主键更大的同 stream 用户消息时返回 ``True``。
        :raises sqlite3.Error: 查询失败。
        """
        row = self._db.execute(
            "SELECT 1 FROM messages WHERE stream_id = ? AND id > ? AND role = 'user' LIMIT 1",
            (stream_id, id)
        ).fetchone()
        return row is not None

    def last_message_at(self, stream_id: int) -> int | None:
        """返回指定 stream 最近一条消息的时间戳。

        :param stream_id: 目标 stream ID。
        :return: 最大 `created_at`；没有消息时返回 `None`。
        副作用：只读 messages 表。
        """
        row = self._db.execute(
            'SELECT MAX(created_at) FROM messages WHERE stream_id = ?', (stream_id,)
        ).fetchone()
        return row[0] if row and row[0] is not None else None

    def last_assistant_reply_at(self, stream_id: int) -> int | None:
        """返回指定 stream 最近一条助手回复的落库时间。

        natural_reply_window 必须按 Bot 实际发言时间收窄，不能复用十分钟
        回复计数；调用方用该时间戳与当前时刻的差值判断自然跟进窗口。

        :param stream_id: 目标 stream ID。
        :return: 最近助手消息的最大 ``created_at``；没有助手消息时返回 ``None``。
        :raises sqlite3.Error: 查询失败。
        副作用：只读 messages 表。
        """
        row = self._db.execute(
            '''SELECT MAX(created_at) FROM messages
               WHERE stream_id = ? AND role = 'assistant' ''',
            (stream_id,),
        ).fetchone()
        return row[0] if row and row[0] is not None else None

    def last_user_message_at(self, stream_id: int) -> int | None:
        """返回指定 stream 最近一条用户消息的落库时间。

        与 ``last_assistant_reply_at`` 配对使用，调用方比较两者先后即可判断
        「Bot 说完之后对方是否回过话」，不必再拉一遍完整历史。

        :param stream_id: 目标 stream ID。
        :return: 最近用户消息的最大 ``created_at``；没有用户消息时返回 ``None``。
        :raises sqlite3.Error: 查询失败。
        副作用：只读 messages 表。
        """
        row = self._db.execute(
            '''SELECT MAX(created_at) FROM messages
               WHERE stream_id = ? AND role = 'user' ''',
            (stream_id,),
        ).fetchone()
        return row[0] if row and row[0] is not None else None

    def last_owner_message_at(self) -> int | None:
        """返回全局最近一条 owner 发言的落库时间，不限 stream。

        owner 在私聊和群里都以同一 person 身份发言；「最近互动」关心的是他本人
        多久没说话，绑在单一 stream 上会在该流沉寂后读到陈旧值。

        :return: 最近 owner 消息的最大 ``created_at``；没有 owner 发言时返回 ``None``。
        :raises sqlite3.Error: 查询失败。
        副作用：只读 messages 与 persons 表。
        """
        row = self._db.execute(
            '''SELECT MAX(messages.created_at) FROM messages
               JOIN persons ON messages.sender_person_id = persons.id
               WHERE persons.kind = 'owner' ''',
        ).fetchone()
        return row[0] if row and row[0] is not None else None

    def interaction_density(self, stream_id: int, now: int | None = None) -> str:
        """根据最近三天消息数量生成自然语言互动密度描述。

        :param stream_id: 目标 stream ID。
        :param now: 可选当前 Unix 毫秒时间戳；省略时读取当前时钟。
        :return: 用于日程/提示词的中文密度描述。
        副作用：只读 messages 表。
        """
        now = now if now is not None else current_time()
        since = now - 3 * 24 * 60 * 60_000
        row = self._db.execute(
            'SELECT COUNT(*) FROM messages WHERE stream_id = ? AND created_at >= ?',
            (stream_id, since),
        ).fetchone()
        n = row[0] if row else 0
        if n >= 40:
            return '最近几天你们聊得很多，生活安排可以留出更多陪伴和放松的空白。'
        if n >= 10:
            return '最近几天你们偶尔聊聊，节奏自然而不拥挤。'
        return '最近几天互动很少，安排更偏向安静地做自己的事。'

    def pending_count(self, stream_id: int) -> int:
        """统计指定 stream 中尚未归档的消息数。

        :param stream_id: 目标 stream ID。
        :return: `episode_id IS NULL` 的消息数量。
        副作用：只读 messages 表。
        """
        row = self._db.execute(
            'SELECT COUNT(*) FROM messages WHERE stream_id = ? AND episode_id IS NULL',
            (stream_id,),
        ).fetchone()
        return row[0] if row else 0

    def assistant_reply_count_since(self, stream_id: int, since: int) -> int:
        """统计指定时间窗口内已落库的助手回复数量。

        :param stream_id: 目标 stream ID。
        :param since: 统计起点的 Unix 毫秒时间戳，包含该时刻。
        :return: 满足 stream、角色和时间条件的助手消息数量。
        :raises sqlite3.Error: 查询消息表失败时抛出。
        副作用：只读 messages 表。
        """
        row = self._db.execute(
            '''SELECT COUNT(*) FROM messages
               WHERE stream_id = ? AND role = 'assistant' AND created_at >= ?''',
            (stream_id, since),
        ).fetchone()
        return row[0] if row else 0

    def emoji_reply_count_since(self, stream_id: int, since: int) -> int:
        """统计窗口内实际选中表情包的助手消息数量。

        只有服务层确认命中可发送引用后，才会把 ``<emoji>`` 写入助手历史，
        因此该查询可直接复用现有消息窗口而不建立另一套频率状态。
        """

        row = self._db.execute(
            '''SELECT COUNT(*) FROM messages
               WHERE stream_id = ? AND role = 'assistant' AND created_at >= ?
                 AND instr(content, '<emoji ') > 0''',
            (stream_id, since),
        ).fetchone()
        return row[0] if row else 0

    def message_count_since(self, stream_id: int, since: int) -> int:
        """统计指定时间窗口内已落库的全部消息数量。

        :param stream_id: 目标 stream ID。
        :param since: 统计起点的 Unix 毫秒时间戳，包含该时刻。
        :return: 满足 stream 和时间条件的用户与助手消息总数。
        :raises sqlite3.Error: 查询消息表失败时抛出。
        副作用：只读 messages 表。
        """
        row = self._db.execute(
            '''SELECT COUNT(*) FROM messages
               WHERE stream_id = ? AND created_at >= ?''',
            (stream_id, since),
        ).fetchone()
        return row[0] if row else 0

    def oldest_pending(self, stream_id: int, n: int) -> list[dict[str, Any]]:
        """按消息 ID 正序读取指定数量的待归档消息。

        :param stream_id: 目标 stream ID。
        :param n: 最多返回的消息数量。
        :return: 包含 id、role、content、created_at 和 sender_person_id 的字典列表。
        副作用：只读 messages 表。
        """
        rows = self._db.execute(
            '''SELECT id, role, content, created_at, sender_person_id FROM messages
               WHERE stream_id = ? AND episode_id IS NULL ORDER BY id ASC LIMIT ?''',
            (stream_id, n)
        ).fetchall()
        return [{'id': r[0], 'role': r[1], 'content': r[2], 'created_at': r[3],
                 'sender_person_id': r[4]}
                for r in rows]

    # ------------------------------------------------------------------ L2 情节记忆
    def add_episode(self, stream_id: int, input: EpisodeInput, now: int | None = None) -> int:
        """写入一条情节摘要、召回线索并归档关联消息。

        :param stream_id: 目标 stream ID。
        :param input: 情节摘要、线索和待归档消息 ID。
        :param now: 可选创建时间戳；省略时读取当前毫秒时钟。
        :return: 新情节的数据库 ID。
        :raises sqlite3.Error: 情节、线索、FTS 或消息更新失败。
        副作用：写入 episodes、episode_cues、cues_fts，更新 messages.episode_id，
            并提交事务。
        """
        # 先写主记录取得 episode_id，后续线索和消息归档都依赖该外键。
        now = now if now is not None else current_time()
        cur = self._db.execute(
            '''INSERT INTO episodes (stream_id, kind, summary, started_at, ended_at, created_at)
               VALUES (?, ?, ?, ?, ?, ?)''',
            (stream_id, input.kind, input.summary, input.started_at, input.ended_at, now)
        )
        episode_id = cur.lastrowid or 0

        # 空线索不进入 FTS，避免无意义的检索词占用索引行。
        for cue in input.cues:
            c = cue.strip()
            if not c:
                continue
            cue_cur = self._db.execute(
                'INSERT INTO episode_cues (episode_id, cue) VALUES (?, ?)', (episode_id, c)
            )
            cue_id = cue_cur.lastrowid or 0
            self._db.execute(
                'INSERT INTO cues_fts (rowid, tokens) VALUES (?, ?)', (cue_id, index_tokens(c))
            )

        # 关联消息在同一事务内归档，防止出现摘要已写入但原消息仍待处理的中间状态。
        if input.message_ids:
            placeholders = ','.join('?' * len(input.message_ids))
            self._db.execute(
                f'''UPDATE messages SET episode_id = ?
                    WHERE stream_id = ? AND id IN ({placeholders})''',
                (episode_id, stream_id, *input.message_ids)
            )
        self._db.commit()
        return episode_id

    def recent_episodes(
        self,
        stream_id: int,
        limit: int = 4,
        *,
        exclude_pending_rebuild: bool = False,
    ) -> list[RecalledEpisode]:
        """读取指定 stream 最近结束的情节摘要。

        摘要失败留下的 ``UNSUMMARIZED_KIND`` 占位情节不参与召回：它只用于推进
        归档队列，正文是诊断信息而非对话内容，进入上下文只会污染工作记忆。

        :param stream_id: 目标 stream ID。
        :param limit: 最多返回的情节数，默认值为 4。
        :param exclude_pending_rebuild: 为真时排除待纠错重建的情节
            （``needs_rebuild = 1``）；反馈纠错的情节屏蔽开关关闭时保持原行为。
        :return: 按结束时间倒序排列的情节列表，分数固定为 1.0；不含占位情节。
        副作用：只读 episodes 表。
        """
        rows = self._db.execute(
            '''SELECT id, summary, kind, ended_at FROM episodes
               WHERE stream_id = ? AND kind != ? AND (? = 0 OR needs_rebuild = 0)
               ORDER BY ended_at DESC LIMIT ?''',
            (stream_id, UNSUMMARIZED_KIND, int(exclude_pending_rebuild), limit)
        ).fetchall()
        return [RecalledEpisode(id=r[0], summary=r[1], kind=r[2], ended_at=r[3], score=1.0)
                for r in rows]

    def all_episodes(self, limit: int = 200) -> list[dict[str, Any]]:
        """读取所有 stream 最近的情节及其线索。

        :param limit: 最多读取的情节数量，默认值为 200。
        :return: 含 `id`、`kind`、`summary`、`ended_at`、`streamId` 和 `cues` 的字典列表。
        副作用：只读 episodes 和 episode_cues 表。
        """
        rows = self._db.execute(
            '''SELECT id, kind, summary, ended_at, stream_id FROM episodes
               ORDER BY ended_at DESC LIMIT ?''',
            (limit,)
        ).fetchall()
        if not rows:
            return []
        ids = [r[0] for r in rows]
        placeholders = ','.join('?' * len(ids))
        cue_rows = self._db.execute(
            f'SELECT episode_id, cue FROM episode_cues WHERE episode_id IN ({placeholders})',
            ids
        ).fetchall()
        by_id: dict[int, list[str]] = {}
        for c in cue_rows:
            by_id.setdefault(c[0], []).append(c[1])
        return [{'id': r[0], 'kind': r[1], 'summary': r[2], 'ended_at': r[3],
                 'streamId': r[4],
                 'cues': by_id.get(r[0], [])} for r in rows]

    def recall_episodes(
        self,
        stream_id: int,
        query: str,
        limit: int = 3,
        *,
        exclude_pending_rebuild: bool = False,
    ) -> list[RecalledEpisode]:
        """使用 cues FTS5 召回指定 stream 的相关情节。

        :param stream_id: 目标 stream ID。
        :param query: 待匹配的自然语言查询。
        :param limit: 最多返回的情节数，默认值为 3。
        :param exclude_pending_rebuild: 为真时排除待纠错重建的情节
            （``needs_rebuild = 1``）；反馈纠错的情节屏蔽开关关闭时保持原行为。
        :return: 按 BM25 归一化分数降序截取的情节列表；查询无有效词时返回空列表。
        :raises sqlite3.Error: FTS 查询失败。
        副作用：只读 FTS 和情节表。
        """
        match = match_query(query)
        if not match:
            return []
        rows = self._db.execute(
            '''SELECT e.id, e.summary, e.kind, e.ended_at, bm25(cues_fts) AS bm
               FROM cues_fts
               JOIN episode_cues c ON c.id = cues_fts.rowid
               JOIN episodes e     ON e.id = c.episode_id
               WHERE cues_fts MATCH ? AND e.stream_id = ?
                 AND (? = 0 OR e.needs_rebuild = 0)
               ORDER BY bm ASC LIMIT ?''',
            (match, stream_id, int(exclude_pending_rebuild), limit * 4)
        ).fetchall()
        best: dict[int, RecalledEpisode] = {}
        for r in rows:
            if r[0] not in best:
                best[r[0]] = RecalledEpisode(
                    id=r[0], summary=r[1], kind=r[2], ended_at=r[3], score=score(r[4], 1.0)
                )
        return list(best.values())[:limit]

    # ------------------------------------------------------------------ L3 语义记忆
    def add_fact(self, person_id: int, input: FactInput, now: int | None = None) -> FactWrite:
        """新增、强化或取代人物的一条语义事实。

        三条规则：

        1. 完全重复只强化留存度，不新增重复正文，保持同一人物的事实唯一性；
        2. ``input.supersedes`` 显式声明取代时，写新行并在同一事务里回填旧行的
           ``superseded_by``——取代是唯一让事实失效的入口；
        3. ``slot`` 非空且同一 ``(person_id, slot)`` 已有其他活跃事实时，两条都保留，
           返回值里的 ``conflict_with`` 让调用方知道发生了冲突。冲突只被看见，
           不按时间取新、不按分数取高、不在写入侧二选一。

        来源标记随本次写入一并落库：新建行直接落 ``input.origin_kind``；强化
        命中既有行时只在「既有 ``direct`` 被群聊重说」这一种方向上升格为
        ``group``，``legacy`` 与 ``group`` 永不改写。来源与正文在同一事务里
        提交，中途失败不会留下「正文已落库、来源仍是默认值」的行。

        :param person_id: 事实所属人物 ID。
        :param input: 事实正文、类型、账本字段与来源标记；``actor`` 在发生显式
            取代时落进事实操作流水。
        :param now: 可选更新时间戳；省略时读取当前毫秒时钟。
        :return: 本次写入结果；正文归一化后为空时 ``fact_id`` 为 ``0``；
            发生取代时 ``operation_id`` 带回流水行 ID。
        :raises sqlite3.Error: 查询、插入、更新、FTS 写入或提交失败。
        副作用：可能更新已有事实强度，或写入 facts 与 facts_fts 并提交事务；
            显式取代成立时同事务写入一条 fact_operations 流水。
        """
        # 先规范化正文和去重键，空内容不创建事实记录。
        now = now if now is not None else current_time()
        content = input.content.strip()
        if not content:
            return FactWrite(fact_id=0)
        key = exact_key(content)
        if not key:
            return FactWrite(fact_id=0)
        slot = input.slot.strip()
        supersedes = input.supersedes if input.supersedes > 0 else 0
        half_life = half_life_for(input.kind)

        existing = self._find_similar(person_id, content, key)
        if existing:
            # 相似事实只强化留存度，不新增重复正文，保持同一人物的事实唯一性。
            cur_ret = retention(existing['strength'], existing['updated_at'], existing['half_life_hours'], now)
            next_strength = reinforce(cur_ret)
            self._db.execute(
                '''UPDATE facts SET strength = ?, updated_at = ?, due_at = ?, active = 1,
                                     hit_count = hit_count + 1 WHERE id = ? AND person_id = ?''',
                (
                    next_strength,
                    now,
                    freeze_due_at(next_strength, now, existing['half_life_hours']),
                    existing['id'],
                    person_id,
                )
            )
            # 强化命中不取消显式取代的声明：新正文恰好与既有事实同义时，
            # 被取代行改由这条既有事实接续。
            superseded = (
                self._apply_supersede(person_id, supersedes, replaced_by=existing['id'])
                if supersedes else 0
            )
            operation_id = (
                self._insert_fact_operation(
                    at=now,
                    actor=input.actor,
                    op='replace' if input.actor == 'manual' else 'supersede',
                    person_id=person_id,
                    fact_id=superseded,
                    related_fact_id=existing['id'],
                    prev={'superseded_by': None, 'new_row_created': False},
                )
                if superseded else 0
            )
            # 来源改写只有「既有 direct 被群聊重说升格 group」一个方向：说过即视为
            # 已公开。legacy 与 group 永不降格，其余方向一律保持原值；升格与强化
            # 的 UPDATE 在同一事务里提交。
            origin_promoted = (
                input.origin_kind == ORIGIN_GROUP
                and existing['origin_kind'] == ORIGIN_DIRECT
            )
            if origin_promoted:
                self._db.execute(
                    'UPDATE facts SET origin_kind = ? WHERE id = ? AND person_id = ?',
                    (ORIGIN_GROUP, existing['id'], person_id),
                )
            self._db.commit()
            return FactWrite(
                fact_id=existing['id'],
                created=False,
                superseded=superseded,
                origin_promoted=origin_promoted,
                operation_id=operation_id,
            )

        # 未命中相似事实时创建新记录；新行、来源标记、取代回填与 FTS 索引在
        # 同一事务里提交。
        due = freeze_due_at(1.0, now, half_life)
        cur = self._db.execute(
            '''INSERT INTO facts (person_id, kind, content, content_key, strength, half_life_hours,
                                  updated_at, created_at, due_at, active, slot, origin_kind)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)''',
            (
                person_id, input.kind, content, key, 1.0, half_life,
                now, now, due, slot, input.origin_kind,
            )
        )
        fid = cur.lastrowid or 0
        self._db.execute(
            'INSERT INTO facts_fts (rowid, tokens) VALUES (?, ?)', (fid, index_tokens(content))
        )
        superseded = (
            self._apply_supersede(person_id, supersedes, replaced_by=fid)
            if supersedes else 0
        )
        operation_id = (
            self._insert_fact_operation(
                at=now,
                actor=input.actor,
                op='replace' if input.actor == 'manual' else 'supersede',
                person_id=person_id,
                fact_id=superseded,
                related_fact_id=fid,
                prev={'superseded_by': None, 'new_row_created': True},
            )
            if superseded else 0
        )
        conflict_with = (
            self._slot_conflicts_with(person_id, slot, exclude_id=fid)
            if slot else []
        )
        self._db.commit()
        return FactWrite(
            fact_id=fid,
            created=True,
            conflict_with=conflict_with,
            superseded=superseded,
            operation_id=operation_id,
        )

    def _apply_supersede(self, person_id: int, target_id: int, *, replaced_by: int) -> int:
        """把同属一人的旧行回填为由新行取代；目标不可写时不改任何行并返回 ``0``。

        守卫条件缺一不可：同一人物、尚未被取代、不是取代者自己——
        模型可能编造或错指 ID，越界的取代绝不能落到无关的行上。
        """

        if target_id == replaced_by:
            return 0
        cur = self._db.execute(
            '''UPDATE facts SET superseded_by = ?
               WHERE id = ? AND person_id = ? AND superseded_by IS NULL''',
            (replaced_by, target_id, person_id),
        )
        return target_id if cur.rowcount else 0

    def _slot_conflicts_with(self, person_id: int, slot: str, *, exclude_id: int) -> list[int]:
        """读取同一 ``(person_id, slot)`` 下仍活跃的其他事实 ID，供冲突上报。"""

        rows = self._db.execute(
            '''SELECT id FROM facts
               WHERE person_id = ? AND slot = ? AND active = 1
                 AND superseded_by IS NULL AND id <> ?
               ORDER BY id''',
            (person_id, slot, exclude_id),
        ).fetchall()
        return [int(r[0]) for r in rows]

    def slot_conflicts(
        self,
        person_id: int,
        fact_ids: Iterable[int],
        *,
        exclude_marked: bool = False,
    ) -> dict[int, tuple[str, list[tuple[int, str]]]]:
        """读取给定事实所属的槽位冲突组，供提示词把对不上的几条并排渲染。

        冲突组定义为同一 ``(person_id, slot)`` 下至少两条活跃且未被取代的事实；
        ``slot`` 为空的多值事实永不入组。

        :param person_id: 事实所属人物 ID。
        :param fact_ids: 待检查的事实 ID 集合，通常为即将注入提示词的那批。
        :param exclude_marked: 为真时带「已被纠正」标记的事实不算组员：同槽对手
            被纠正后，剩下那条不再算冲突。
        :return: ``fact_id -> (slot, [(成员 ID, 成员正文), ...])``；成员列表含该
            槽位下全部活跃事实（包括传入者自身），按 ID 升序。不在映射里的
            事实没有冲突。
        :raises sqlite3.Error: 查询失败。
        副作用：只读 facts 与 memory_feedback_results 表。
        """

        wanted = {int(fact_id) for fact_id in fact_ids}
        if not wanted:
            return {}
        rows = self._db.execute(
            f'''SELECT f.id, f.slot, f.content FROM facts f
                WHERE f.person_id = ? AND f.active = 1 AND f.superseded_by IS NULL
                  AND f.slot <> '' AND {_MARKED_FILTER_SQL}
                ORDER BY f.id''',
            (person_id, int(exclude_marked)),
        ).fetchall()
        by_slot: dict[str, list[tuple[int, str]]] = {}
        for row_id, slot, content in rows:
            by_slot.setdefault(str(slot), []).append((int(row_id), str(content)))
        result: dict[int, tuple[str, list[tuple[int, str]]]] = {}
        for slot, members in by_slot.items():
            if len(members) < 2:
                continue
            member_ids = {member_id for member_id, _ in members}
            for fact_id in wanted & member_ids:
                result[fact_id] = (slot, members)
        return result

    # ---------------------------------------------------------- 事实人工管理（curate）
    # 以下方法是 curate.py 的唯一数据库通道：读取方法原样返回行字典，写入方法
    # 各自把「facts 行改写 + fact_operations 流水」收在同一次 commit 里——操作与
    # 流水之间不允许出现只落了一半的中间态。

    def _insert_fact_operation(
        self,
        *,
        at: int,
        actor: str,
        op: str,
        person_id: int,
        fact_id: int,
        related_fact_id: int | None = None,
        prev: Optional[dict] = None,
        undo_of: int | None = None,
    ) -> int:
        """插入一条事实操作流水并返回其 ID；不提交事务，由调用方统一提交。

        :param at: 操作发生的 Unix 毫秒时间戳。
        :param actor: 操作来源，``manual`` / ``n4`` / ``auto``。
        :param op: 操作类型，如 ``invalidate`` / ``supersede`` / ``undo``。
        :param person_id: 被操作事实所属人物 ID。
        :param fact_id: 被操作的 facts 行 ID。
        :param related_fact_id: 关联行 ID（取代的新行、裁决保留的行）；无则 ``None``。
        :param prev: 操作前的值快照，序列化为 JSON 落库；``None`` 落 ``'{}'``。
        :param undo_of: 本条撤销的是哪条流水；非撤销操作留 ``None``。
        :return: 新插入流水行的主键。
        :raises sqlite3.Error: 插入失败。
        副作用：向 fact_operations 写入一行；不提交事务。
        """

        cur = self._db.execute(
            '''INSERT INTO fact_operations
                 (at, actor, op, person_id, fact_id, related_fact_id, prev, undo_of)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)''',
            (
                at, actor, op, person_id, fact_id, related_fact_id,
                json.dumps(prev or {}, ensure_ascii=False), undo_of,
            ),
        )
        return int(cur.lastrowid or 0)

    def fact_row(self, fact_id: int) -> dict[str, Any] | None:
        """读取一条事实的完整行，供人工管理判定与快照。

        :param fact_id: facts 表主键。
        :return: 含全部账本与衰减字段的行字典；不存在时返回 ``None``。
        :raises sqlite3.Error: 查询失败。
        副作用：只读 facts 表。
        """

        row = self._db.execute(
            '''SELECT id, person_id, kind, content, slot, origin_kind,
                      strength, half_life_hours, updated_at, created_at, due_at,
                      active, superseded_by, hit_count, last_hit_at
               FROM facts WHERE id = ?''',
            (fact_id,),
        ).fetchone()
        if row is None:
            return None
        return {
            'id': row[0], 'person_id': row[1], 'kind': row[2], 'content': row[3],
            'slot': row[4], 'origin_kind': row[5], 'strength': row[6],
            'half_life_hours': row[7], 'updated_at': row[8], 'created_at': row[9],
            'due_at': row[10], 'active': row[11], 'superseded_by': row[12],
            'hit_count': row[13], 'last_hit_at': row[14],
        }

    def fact_row_by_content_key(self, person_id: int, content_key: str) -> dict[str, Any] | None:
        """按去重键读取人物的一条事实，供人工取代检测与已失效行撞键。

        :param person_id: 目标人物 ID。
        :param content_key: ``exact_key(正文)`` 生成的严格去重键。
        :return: 与 :meth:`fact_row` 同结构的行字典；不存在时返回 ``None``。
        :raises sqlite3.Error: 查询失败。
        副作用：只读 facts 表。
        """

        row = self._db.execute(
            'SELECT id FROM facts WHERE person_id = ? AND content_key = ?',
            (person_id, content_key),
        ).fetchone()
        return self.fact_row(int(row[0])) if row is not None else None

    def list_fact_rows(self, person_id: int) -> list[dict[str, Any]]:
        """按 ID 升序列出人物的全部事实，含已失效行，供人工管理界面展示。

        :param person_id: 目标人物 ID。
        :return: 与 :meth:`fact_row` 同结构的行字典列表。
        :raises sqlite3.Error: 查询失败。
        副作用：只读 facts 表。
        """

        rows = self._db.execute(
            '''SELECT id, person_id, kind, content, slot, origin_kind,
                      strength, half_life_hours, updated_at, created_at, due_at,
                      active, superseded_by, hit_count, last_hit_at
               FROM facts WHERE person_id = ? ORDER BY id''',
            (person_id,),
        ).fetchall()
        return [
            {
                'id': r[0], 'person_id': r[1], 'kind': r[2], 'content': r[3],
                'slot': r[4], 'origin_kind': r[5], 'strength': r[6],
                'half_life_hours': r[7], 'updated_at': r[8], 'created_at': r[9],
                'due_at': r[10], 'active': r[11], 'superseded_by': r[12],
                'hit_count': r[13], 'last_hit_at': r[14],
            }
            for r in rows
        ]

    def conflict_group_rows(
        self,
        now: int,
        person_id: int | None = None,
    ) -> list[dict[str, Any]]:
        """聚合全库或单人的槽位冲突组，供人工裁决界面列出待决事实。

        分组判据与 :meth:`slot_conflicts` 一致：同一 ``(person_id, slot)`` 下至少
        两条活跃且未被取代的事实；``slot`` 为空的多值事实永不入组。

        :param now: 计算成员当前留存度的 Unix 毫秒时间戳。
        :param person_id: 可选人物过滤；``None`` 表示全库聚合。
        :return: 冲突组列表，每组含 ``person_id`` / ``person_name``（无账号身份时
            为 ``None``）/ ``slot`` 与按 ID 升序的成员列表。
        :raises sqlite3.Error: 查询失败。
        副作用：只读 facts 与 identities 表。
        """

        rows = self._db.execute(
            '''SELECT f.id, f.person_id, f.kind, f.content, f.origin_kind, f.slot,
                      f.strength, f.half_life_hours, f.updated_at,
                      (SELECT MIN(i.display_name) FROM identities i
                        WHERE i.person_id = f.person_id) AS person_name
               FROM facts f
               WHERE f.active = 1 AND f.superseded_by IS NULL AND f.slot <> ''
                 AND (? = 0 OR f.person_id = ?)
               ORDER BY f.person_id, f.slot, f.id''',
            (person_id or 0, person_id or 0),
        ).fetchall()
        groups: dict[tuple[int, str], dict[str, Any]] = {}
        for r in rows:
            key = (int(r[1]), str(r[5]))
            group = groups.setdefault(key, {
                'person_id': int(r[1]),
                'person_name': r[9],
                'slot': str(r[5]),
                'members': [],
            })
            group['members'].append({
                'id': int(r[0]),
                'kind': r[2],
                'content': r[3],
                'origin_kind': r[4],
                'retention': retention(r[6], r[8], r[7], now),
                'strength': r[6],
                'half_life_hours': r[7],
                'updated_at': r[8],
            })
        return [group for group in groups.values() if len(group['members']) >= 2]

    def set_fact_superseded_with_log(
        self,
        fact_id: int,
        superseded_by: int | None,
        *,
        at: int,
        actor: str,
        op: str,
        person_id: int,
        related_fact_id: int | None = None,
        prev: Optional[dict] = None,
    ) -> int:
        """改写一条事实的失效标记并写流水，两者在同一事务里提交。

        :param fact_id: 目标 facts 行 ID。
        :param superseded_by: 新的 ``superseded_by`` 值；``None`` 表示恢复为有效。
        :param at: 操作发生的 Unix 毫秒时间戳。
        :param actor: 操作来源，见 :meth:`_insert_fact_operation`。
        :param op: 操作类型，如 ``invalidate`` / ``restore`` / ``adjudicate``。
        :param person_id: 目标行所属人物 ID，由已持有该行的调用方给出。
        :param related_fact_id: 关联行 ID；无则 ``None``。
        :param prev: 操作前的值快照。
        :return: 新写入的流水行 ID。
        :raises sqlite3.Error: 更新、插入或提交失败。
        副作用：更新 facts.superseded_by、写入 fact_operations 并提交事务。
        """

        self._db.execute(
            'UPDATE facts SET superseded_by = ? WHERE id = ?',
            (superseded_by, fact_id),
        )
        op_id = self._insert_fact_operation(
            at=at, actor=actor, op=op, person_id=person_id,
            fact_id=fact_id, related_fact_id=related_fact_id, prev=prev,
        )
        self._db.commit()
        return op_id

    def set_fact_decay_with_log(
        self,
        fact_id: int,
        *,
        strength: float,
        half_life_hours: float,
        updated_at: int,
        due_at: int,
        active: int,
        at: int,
        actor: str,
        op: str,
        person_id: int,
        prev: Optional[dict] = None,
    ) -> int:
        """改写一条事实的衰减五字段并写流水，两者在同一事务里提交。

        :param fact_id: 目标 facts 行 ID。
        :param strength: 新的留存强度。
        :param half_life_hours: 新的半衰期小时数。
        :param updated_at: 新的强度更新时间戳。
        :param due_at: 新的下次衰减评估时间戳。
        :param active: 新的活跃标记。
        :param at: 操作发生的 Unix 毫秒时间戳。
        :param actor: 操作来源，见 :meth:`_insert_fact_operation`。
        :param op: 操作类型，如 ``pin`` / ``unpin``。
        :param person_id: 目标行所属人物 ID，由已持有该行的调用方给出。
        :param prev: 操作前的五字段快照。
        :return: 新写入的流水行 ID。
        :raises sqlite3.Error: 更新、插入或提交失败。
        副作用：更新 facts 衰减字段、写入 fact_operations 并提交事务。
        """

        self._db.execute(
            '''UPDATE facts SET strength = ?, half_life_hours = ?, updated_at = ?,
                                due_at = ?, active = ? WHERE id = ?''',
            (strength, half_life_hours, updated_at, due_at, active, fact_id),
        )
        op_id = self._insert_fact_operation(
            at=at, actor=actor, op=op, person_id=person_id,
            fact_id=fact_id, prev=prev,
        )
        self._db.commit()
        return op_id

    def fact_operation_row(self, op_id: int) -> dict[str, Any] | None:
        """读取一条事实操作流水。

        :param op_id: fact_operations 表主键。
        :return: 流水行字典（``prev`` 保持 JSON 原文）；不存在时返回 ``None``。
        :raises sqlite3.Error: 查询失败。
        副作用：只读 fact_operations 表。
        """

        row = self._db.execute(
            '''SELECT id, at, actor, op, person_id, fact_id, related_fact_id,
                      prev, undone_by, undo_of
               FROM fact_operations WHERE id = ?''',
            (op_id,),
        ).fetchone()
        if row is None:
            return None
        return {
            'id': row[0], 'at': row[1], 'actor': row[2], 'op': row[3],
            'person_id': row[4], 'fact_id': row[5], 'related_fact_id': row[6],
            'prev': row[7], 'undone_by': row[8], 'undo_of': row[9],
        }

    def list_fact_operations(
        self,
        person_id: int | None = None,
        fact_id: int | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """按时间倒序列出事实操作流水，附带被操作事实的正文。

        :param person_id: 可选人物过滤。
        :param fact_id: 可选事实过滤。
        :param limit: 最多返回的条数。
        :return: 流水行字典列表；``prev`` 已解析为字典，``fact_content`` 来自
            facts 表（行不存在时为 ``None``）。
        :raises sqlite3.Error: 查询失败。
        副作用：只读 fact_operations 与 facts 表。
        """

        rows = self._db.execute(
            '''SELECT o.id, o.at, o.actor, o.op, o.person_id, o.fact_id,
                      o.related_fact_id, o.prev, o.undone_by, o.undo_of,
                      f.content AS fact_content
               FROM fact_operations o
               LEFT JOIN facts f ON f.id = o.fact_id
               WHERE (? = 0 OR o.person_id = ?) AND (? = 0 OR o.fact_id = ?)
               ORDER BY o.at DESC, o.id DESC LIMIT ?''',
            (person_id or 0, person_id or 0, fact_id or 0, fact_id or 0, limit),
        ).fetchall()
        return [
            {
                'id': r[0], 'at': r[1], 'actor': r[2], 'op': r[3],
                'person_id': r[4], 'fact_id': r[5], 'related_fact_id': r[6],
                'prev': json.loads(r[7] or '{}'),
                'undone_by': r[8], 'undo_of': r[9], 'fact_content': r[10],
            }
            for r in rows
        ]

    def apply_operation_undo(
        self,
        *,
        original_op_id: int,
        at: int,
        actor: str,
        person_id: int,
        fact_id: int,
        related_fact_id: int | None,
        prev: dict,
        superseded_writes: Sequence[tuple[int, int | None]] = (),
        decay_writes: Sequence[tuple[int, float, float, int, int, int]] = (),
    ) -> int:
        """落库一次撤销：回写 facts 行、登记 undo 流水、标记原条已撤销，一次提交。

        逆操作的具体内容由调用方（curate.undo_operation）按原条类型计算后以
        ``superseded_writes`` / ``decay_writes`` 传入，本方法只做 SQL 执行。

        :param original_op_id: 被撤销的流水行 ID，其 ``undone_by`` 回填为新流水 ID。
        :param at: 撤销发生的 Unix 毫秒时间戳。
        :param actor: 撤销操作来源。
        :param person_id: 原条流水的人物 ID。
        :param fact_id: 原条流水操作的事实 ID。
        :param related_fact_id: 原条流水的关联事实 ID。
        :param prev: 本次被覆盖的值快照，供审计。
        :param superseded_writes: ``(fact_id, superseded_by 回写值)`` 序列。
        :param decay_writes: ``(fact_id, strength, half_life_hours, updated_at,
            due_at, active)`` 序列。
        :return: 新写入的 undo 流水行 ID。
        :raises sqlite3.Error: 更新、插入或提交失败。
        副作用：回写 facts 行、写入并互链 fact_operations 两行，提交事务。
        """

        for target_id, value in superseded_writes:
            self._db.execute(
                'UPDATE facts SET superseded_by = ? WHERE id = ?', (value, target_id)
            )
        for target_id, strength, half_life, updated, due, active in decay_writes:
            self._db.execute(
                '''UPDATE facts SET strength = ?, half_life_hours = ?, updated_at = ?,
                                    due_at = ?, active = ? WHERE id = ?''',
                (strength, half_life, updated, due, active, target_id),
            )
        op_id = self._insert_fact_operation(
            at=at, actor=actor, op='undo', person_id=person_id, fact_id=fact_id,
            related_fact_id=related_fact_id, prev=prev, undo_of=original_op_id,
        )
        self._db.execute(
            'UPDATE fact_operations SET undone_by = ? WHERE id = ?',
            (op_id, original_op_id),
        )
        self._db.commit()
        return op_id

    def _find_similar(self, person_id: int, content: str, key: str) -> dict[str, Any] | None:
        """按精确键和 FTS 候选查找同一人物的相似事实。

        :param person_id: 事实所属人物 ID。
        :param content: 已去空白的待比较正文。
        :param key: `exact_key(content)` 生成的严格去重键。
        :return: 含事实 ID、正文、强度、衰减参数与来源标记的字典；没有相似事实时
            返回 `None`。
        :raises sqlite3.Error: 查询失败。
        副作用：只读 facts 和 facts_fts 表。
        :performance: 精确键优先；未命中时最多检查 8 个 FTS 候选。
        """
        # 精确键必须不带失效过滤：``UNIQUE(person_id, content_key)`` 约束要求
        # 同键必命中既有行，否则同文重提会在插入时撞上唯一约束。
        row = self._db.execute(
            '''SELECT id, content, strength, updated_at, half_life_hours, origin_kind
               FROM facts WHERE person_id = ? AND content_key = ?''', (person_id, key)
        ).fetchone()
        if row:
            return {'id': row[0], 'content': row[1], 'strength': row[2],
                    'updated_at': row[3], 'half_life_hours': row[4],
                    'origin_kind': row[5]}
        match = match_query(content)
        if not match:
            return None
        # FTS 候选排除已被取代的行：与失效事实措辞相近的新表述应当另起一行
        # （同槽时形成可见冲突），而不是把留存度回补到一条不再召回的死行上。
        candidates = self._db.execute(
            '''SELECT f.id, f.content, f.strength, f.updated_at, f.half_life_hours, f.origin_kind
               FROM facts_fts JOIN facts f ON f.id = facts_fts.rowid
               WHERE facts_fts MATCH ? AND f.person_id = ? AND f.superseded_by IS NULL
               ORDER BY bm25(facts_fts) ASC LIMIT 8''',
            (match, person_id)
        ).fetchall()
        for c in candidates:
            if is_same_fact(content, c[1]):
                return {'id': c[0], 'content': c[1], 'strength': c[2],
                        'updated_at': c[3], 'half_life_hours': c[4],
                        'origin_kind': c[5]}
        return None

    def _emit_scope_blocked(self, stream_kind: str, blocked: int) -> None:
        """登记一次可见性拦截，供「她怎么突然不记得了」与「本来就没有」区分。

        :param stream_kind: 本次读取发生的会话类型。
        :param blocked: 被挡下的事实条数，恒大于零。
        副作用：发出一条 ``memory_fact_scope_blocked`` 观测事件，不写库。
        """

        trace.emit('memory_fact_scope_blocked', streamKind=stream_kind, blocked=blocked)

    def recall_facts(
        self,
        person_id: int,
        query: str,
        limit: int = 6,
        now: int | None = None,
        query_embedding: bytes | None = None,
        reinforce_matches: bool = True,
        return_candidates: bool = False,
        *,
        stream_kind: str,
        private_in_group: bool = False,
    ) -> list[RecalledFact]:
        """
        按 BM25 召回人物事实，并在向量齐全时执行混合相关度排序。

        已被取代（``superseded_by`` 非空）的事实不进入候选：失效行只留在库里
        构成取代链，不再被任何召回入口返回。

        :param person_id: 目标人物 ID。
        :param query: 待检索的自然语言文本。
        :param limit: 最多返回的事实数量，默认 ``6``。
        :param now: 可选当前 Unix 毫秒时间戳；省略时读取当前时钟。
        :param query_embedding: 查询文本的小端 float32 packed 向量；为 ``None`` 时仅使用 BM25。
        :param reinforce_matches: 是否回补命中事实；动作决策预览应传 ``False``。
        :param return_candidates: 是否返回截取前的候选池，供同一轮后续向量重排。
        :param stream_kind: 当前读取发生的会话类型；必填，漏传会让
            ``direct`` 事实无声地出现在群聊提示词里。
        :param private_in_group: ``conversation.private_facts_in_group`` 的当前值；
            默认关闭，即群聊里挡下私聊来源的事实。

        :return: 按混合相关度降序排列的事实列表；无有效查询词时返回空列表。

        :raises sqlite3.Error: FTS 查询、事实更新或事务提交失败。
        :raises ValueError: 查询向量非法、行内 SQ8 非法，或两者维度不一致。
            向量空间登记在换模型时清空旧向量，正常运行不会出现，出现即须暴露。

        副作用：
            读取 FTS 和 facts 表；对最终命中的事实回补强度、更新时间、命中次数并提交事务；
            有事实被可见性规则挡下时发出一条 ``memory_fact_scope_blocked`` 事件。

        性能：
            最多读取 ``limit * 3`` 个 FTS 候选，可见性过滤发生在截断之前；
            向量融合仅在查询向量和事实向量同时存在时执行。
        """
        now = now if now is not None else current_time()
        match = match_query(query)
        if not match:
            return []
        rows = self._db.execute(
            '''SELECT f.id, f.kind, f.content, f.strength, f.updated_at,
                      f.half_life_hours, f.active, bm25(facts_fts) AS bm,
                      f.embedding_q8, f.origin_kind
               FROM facts_fts JOIN facts f ON f.id = facts_fts.rowid
               WHERE facts_fts MATCH ? AND f.person_id = ? AND f.superseded_by IS NULL
               ORDER BY bm ASC LIMIT ?''',
            (match, person_id, limit * 3)
        ).fetchall()
        blocked = 0
        visible_rows = []
        for r in rows:
            if fact_visible_in_stream(
                r[9], stream_kind, private_in_group=private_in_group,
            ):
                visible_rows.append(r)
            else:
                blocked += 1
        if blocked:
            self._emit_scope_blocked(stream_kind, blocked)
        query_vector = (
            query_unit_vector(query_embedding) if query_embedding is not None else None
        )
        scored = []
        for r in visible_rows:
            ret = retention(r[3], r[4], r[5], now)
            relevance = relevance_from_bm25(r[7])
            # 只有两侧向量都存在时才融合相关度，缺失任一向量则保留 BM25 结果。
            #
            # 原因：
            # 1. BM25 对专名、数字和代码关键字的精确匹配不可由语义相似度完全替代。
            # 2. 留存度必须在 BM25/向量融合后统一施加，否则向量分支会绕过事实遗忘曲线。
            # 当前处理：以 0.4/0.6 融合词面和语义相关度（dense.fused_relevance），
            # 再乘以留存度权重。语义一侧读行内 SQ8。
            if query_vector is not None and r[8] is not None:
                relevance = fused_relevance(relevance, q8_cosine(query_vector, r[8]))
            final_score = blend_score(relevance, ret)
            scored.append(RecalledFact(
                id=r[0],
                kind=r[1],
                content=r[2],
                retention=ret,
                score=final_score,
                lexical_relevance=relevance_from_bm25(r[7]),
                embedding_q8=r[8],
                half_life_hours=r[5],
            ))
        scored.sort(key=lambda x: x.score, reverse=True)
        selected = scored[:limit]
        result = scored if return_candidates else selected
        # 命中后回补事实强度，使重复访问逐步提高留存度。
        if reinforce_matches:
            for h in selected:
                row = next((r for r in rows if r[0] == h.id), None)
                if row:
                    nxt = reinforce(h.retention)
                    self._db.execute(
                        '''UPDATE facts SET strength = ?, updated_at = ?, due_at = ?, active = 1,
                                             hit_count = hit_count + 1, last_hit_at = ?
                           WHERE id = ? AND person_id = ?''',
                        (nxt, now, freeze_due_at(nxt, now, row[5]), now, h.id, person_id)
                    )
        if selected and reinforce_matches:
            self._db.commit()
        return result

    def recall_facts_in_scope(
        self,
        person_ids: Sequence[int],
        query: str,
        limit: int = 6,
        now: int | None = None,
        *,
        stream_kind: str,
        private_in_group: bool = False,
        return_candidates: bool = False,
        overrides: Mapping[str, Any] | None = None,
        exclude_marked: bool = False,
    ) -> list[ScopedFact]:
        """在若干人物范围内一次性召回事实，供认知动作按会话在场者检索。

        与 :meth:`recall_facts` 的两点差别都是有意的：

        1. 一次查询覆盖多人。群聊里在场者可能有十几个，逐人调用会把一次
           检索放大成十几次 FTS 查询。
        2. 不回补强度。决策期的主动检索若参与遗忘曲线，检索动作本身会改写
           记忆权重，同一条事实被反复 recall 后不再衰减。
           写回只应发生在真实使用（回复里确实用上了）时，不在检索时。
        3. 已被取代（``superseded_by`` 非空）的事实不进入候选。

        :param person_ids: 检索范围内的人物 ID 序列；为空时直接返回空列表。
        :param query: 待检索的自然语言文本。
        :param limit: 最多返回的事实数量，默认 ``6``。
        :param now: 可选当前 Unix 毫秒时间戳；省略时读取当前时钟。
        :param stream_kind: 当前读取发生的会话类型；必填，漏传会让
            ``direct`` 事实无声地出现在群聊提示词里。
        :param private_in_group: ``conversation.private_facts_in_group`` 的当前值。
        :param return_candidates: 是否返回截取前的候选池，供同一轮的向量重排
            与多检索词并集合并；候选随 ``embedding_q8`` 一并带回。
        :param overrides: 检索调优评估重放的草稿覆盖表；线上召回不传，按已生效
            profile 打分。
        :param exclude_marked: 为真时排除带「已被纠正」标记的事实，取
            ``memory_feedback.enabled and memory_feedback.hard_filter_enabled``；
            排除先于 ``limit * 3`` 截断，被纠正的事实不占候选名额。

        :return: 按留存度加权相关度降序排列的事实列表；无有效查询词时为空列表。

        :raises sqlite3.Error: FTS 查询失败。

        副作用：只读 facts_fts、facts 与 memory_feedback_results 表，不写任何列、
            不提交事务；有事实被可见性规则挡下时发出一条 ``memory_fact_scope_blocked`` 事件。

        性能：单次 FTS 查询，最多读取 ``limit * 3`` 个候选。
        """
        scope = tuple(dict.fromkeys(person_ids))
        if not scope:
            return []
        match = match_query(query)
        if not match:
            return []
        now = now if now is not None else current_time()
        placeholders = ','.join('?' for _ in scope)
        rows = self._db.execute(
            f'''SELECT f.id, f.kind, f.content, f.strength, f.updated_at,
                       f.half_life_hours, f.person_id, bm25(facts_fts) AS bm,
                       f.origin_kind, f.embedding_q8
                FROM facts_fts JOIN facts f ON f.id = facts_fts.rowid
                WHERE facts_fts MATCH ? AND f.person_id IN ({placeholders})
                  AND f.superseded_by IS NULL AND {_MARKED_FILTER_SQL}
                ORDER BY bm ASC LIMIT ?''',
            (match, *scope, int(exclude_marked), limit * 3),
        ).fetchall()
        blocked = 0
        visible_rows = []
        for r in rows:
            if fact_visible_in_stream(
                r[8], stream_kind, private_in_group=private_in_group,
            ):
                visible_rows.append(r)
            else:
                blocked += 1
        if blocked:
            self._emit_scope_blocked(stream_kind, blocked)
        scored: list[ScopedFact] = []
        for r in visible_rows:
            ret = retention(r[3], r[4], r[5], now)
            relevance = relevance_from_bm25(r[7])
            scored.append(ScopedFact(
                id=r[0],
                kind=r[1],
                content=r[2],
                retention=ret,
                score=blend_score(relevance, ret, overrides),
                lexical_relevance=relevance,
                embedding_q8=r[9],
                half_life_hours=r[5],
                person_id=r[6],
            ))
        scored.sort(key=lambda fact: fact.score, reverse=True)
        return scored if return_candidates else scored[:limit]

    def recall_facts_across_persons(
        self,
        query: str,
        limit: int = 6,
        now: int | None = None,
        *,
        stream_kind: str,
        private_in_group: bool = False,
        return_candidates: bool = False,
        exclude_marked: bool = False,
    ) -> list[ScopedFact]:
        """不按人物过滤的事实召回，供 owner 非群聊会话里的主动检索使用。

        与 :meth:`recall_facts_in_scope` 的唯一差别是没有 ``person_id IN`` 条件：
        模型明确写下检索词去查一个不在场的人时，边界由可见性规则
        （``origin_kind`` × ``stream_kind``）而不是「这个人此刻在不在场」来管。
        放行的人物范围由调用方的会话门（非群聊 + owner 对话者）决定，本入口
        不自判；``superseded_by IS NULL`` 与可见性过滤照旧全过，被挡条数照常
        发 ``memory_fact_scope_blocked``。

        :param query: 待检索的自然语言文本。
        :param limit: 最多返回的事实数量，默认 ``6``。
        :param now: 可选当前 Unix 毫秒时间戳；省略时读取当前时钟。
        :param stream_kind: 当前读取发生的会话类型；必填，漏传会让
            ``direct`` 事实无声地出现在群聊提示词里。
        :param private_in_group: ``conversation.private_facts_in_group`` 的当前值。
        :param return_candidates: 是否返回截取前的候选池；候选随 ``embedding_q8``
            一并带回。
        :param exclude_marked: 为真时排除带「已被纠正」标记的事实，口径同
            :meth:`recall_facts_in_scope`。

        :return: 按留存度加权相关度降序排列的事实列表；无有效查询词时为空列表。

        :raises sqlite3.Error: FTS 查询失败。

        副作用：只读 facts_fts、facts 与 memory_feedback_results 表，不写任何列、
            不提交事务；有事实被可见性规则挡下时发出一条 ``memory_fact_scope_blocked`` 事件。

        性能：单次 FTS 查询，最多读取 ``limit * 3`` 个候选。
        """
        match = match_query(query)
        if not match:
            return []
        now = now if now is not None else current_time()
        rows = self._db.execute(
            f'''SELECT f.id, f.kind, f.content, f.strength, f.updated_at,
                       f.half_life_hours, f.person_id, bm25(facts_fts) AS bm,
                       f.origin_kind, f.embedding_q8
                FROM facts_fts JOIN facts f ON f.id = facts_fts.rowid
                WHERE facts_fts MATCH ? AND f.superseded_by IS NULL
                  AND {_MARKED_FILTER_SQL}
                ORDER BY bm ASC LIMIT ?''',
            (match, int(exclude_marked), limit * 3),
        ).fetchall()
        blocked = 0
        visible_rows = []
        for r in rows:
            if fact_visible_in_stream(
                r[8], stream_kind, private_in_group=private_in_group,
            ):
                visible_rows.append(r)
            else:
                blocked += 1
        if blocked:
            self._emit_scope_blocked(stream_kind, blocked)
        scored: list[ScopedFact] = []
        for r in visible_rows:
            ret = retention(r[3], r[4], r[5], now)
            relevance = relevance_from_bm25(r[7])
            scored.append(ScopedFact(
                id=r[0],
                kind=r[1],
                content=r[2],
                retention=ret,
                score=blend_score(relevance, ret),
                lexical_relevance=relevance,
                embedding_q8=r[9],
                half_life_hours=r[5],
                person_id=r[6],
            ))
        scored.sort(key=lambda fact: fact.score, reverse=True)
        return scored if return_candidates else scored[:limit]

    def message_count_after(self, stream_id: int, since_id: int) -> int:
        """统计某条消息之后该 stream 又落库了多少条消息。

        场景观察据此节流：条数本身就是节流器，消息来得慢自然算得少。
        计数有意包含助手动作伪消息：它们虽然不进入表达学习与事实抽取的模型正文，
        仍是已经发生的历史事件。为这一小量偏差再维护按内容过滤的第二套游标口径，
        会让摘要、观察与学习阈值互相牵制，因此统一按 messages 行数推进。

        :param stream_id: 目标 stream ID。
        :param since_id: 起点消息 ID（不含）；``0`` 表示统计全部。
        :return: 该消息之后的消息条数。
        :raises sqlite3.Error: 查询失败。
        副作用：只读 messages 表。
        """
        row = self._db.execute(
            'SELECT COUNT(*) FROM messages WHERE stream_id = ? AND id > ?',
            (stream_id, since_id),
        ).fetchone()
        return int(row[0])

    def messages_after(self, stream_id: int, since_id: int, limit: int) -> list[StoredMessage]:
        """按 ID 顺序取某条消息之后的一批消息，不受摘要归档状态影响。

        与 :meth:`working_memory` / :meth:`oldest_pending` 的差别是有意的：那两个都按
        ``episode_id IS NULL`` 判定「待处理」，消息一旦被摘要归档就此不可见。事实抽取是
        第二个独立的消费者，若共用同一判据，两者会相互消费对方的输入且不报错——因此它按自己的
        游标取消息，与摘要队列完全解耦。

        :param stream_id: 目标 stream ID。
        :param since_id: 起点消息 ID（不含）；``0`` 表示从头开始。
        :param limit: 最多返回的消息条数。
        :return: 按 ID 正序排列的 `StoredMessage` 列表。
        :raises sqlite3.Error: 查询失败。
        副作用：只读 messages 表，不写任何列。
        """
        rows = self._db.execute(
            '''SELECT id, role, content, created_at, sender_person_id FROM messages
               WHERE stream_id = ? AND id > ? ORDER BY id ASC LIMIT ?''',
            (stream_id, since_id, limit),
        ).fetchall()
        return [
            StoredMessage(
                message_id=r[0],
                role=r[1],
                content=r[2],
                created_at=r[3],
                sender_person_id=r[4],
            )
            for r in rows
        ]

    def messages_before(self, stream_id: int, before_id: int, limit: int) -> list[StoredMessage]:
        """按 ID 倒序取某条消息之前的一批消息，供表达学习回看前文。

        与 :meth:`messages_after` 对称：同样按 ``stream_id`` 隔离、不受摘要归档状态
        影响。返回结果已翻回 ID 正序，调用方可直接拼进语料而无需再反转。

        :param stream_id: 目标 stream ID。
        :param before_id: 终点消息 ID（不含）；批次首条之前的消息用它取回。
        :param limit: 最多返回的消息条数。
        :return: 按 ID 正序排列的 ``StoredMessage`` 列表；终点之前没有消息时为空列表。
        :raises sqlite3.Error: 查询失败。
        副作用：只读 messages 表，不写任何列。
        """
        rows = self._db.execute(
            '''SELECT id, role, content, created_at, sender_person_id FROM messages
               WHERE stream_id = ? AND id < ? ORDER BY id DESC LIMIT ?''',
            (stream_id, before_id, limit),
        ).fetchall()
        return [
            StoredMessage(
                message_id=r[0],
                role=r[1],
                content=r[2],
                created_at=r[3],
                sender_person_id=r[4],
            )
            for r in reversed(rows)
        ]

    def recent_speakers(
        self,
        stream_id: int,
        before_id: int,
        scan_limit: int = 200,
    ) -> list[int]:
        """列出该 stream 最近开口过的人物 ID，供认知检索确定「在场者」范围。

        群聊里 Bot 可能被问到第三个人的事，把事实检索范围收窄成「本批发言者」会让
        recall 在最需要的场景下召回为空；反过来放开到全库又跨越了会话隐私边界。
        取「本 stream 最近若干条消息的发言者」是两者之间唯一有事实依据的口径。

        :param stream_id: 目标 stream ID。
        :param before_id: 只统计该消息 ID 及之前的消息，与回合水位对齐。
        :param scan_limit: 回溯的消息条数上界，默认 ``200``。
        :return: 按最近发言优先排列、去重后的人物 ID 列表。
        :raises sqlite3.Error: 查询失败。
        副作用：只读 messages 表。
        """
        rows = self._db.execute(
            '''SELECT sender_person_id FROM (
                   SELECT sender_person_id, id FROM messages
                   WHERE stream_id = ? AND id <= ? AND sender_person_id IS NOT NULL
                   ORDER BY id DESC LIMIT ?
               )''',
            (stream_id, before_id, scan_limit),
        ).fetchall()
        return list(dict.fromkeys(int(row[0]) for row in rows))

    def latest_message_id(self, stream_id: int) -> int:
        """返回该 stream 已落库的最大消息 ID。

        供需要「不设上界」的 :meth:`recent_speakers` 调用方使用——它的 ``before_id``
        是闭区间上界，用一个魔数当无穷大会让调用点读不出意图。

        :param stream_id: 目标 stream ID。
        :return: 最大消息 ID；该 stream 还没有消息时返回 ``0``。
        :raises sqlite3.Error: 查询失败。
        副作用：只读 messages 表。
        """
        row = self._db.execute(
            'SELECT MAX(id) FROM messages WHERE stream_id = ?', (stream_id,)
        ).fetchone()
        return int(row[0]) if row is not None and row[0] is not None else 0

    def search_messages(
        self,
        stream_id: int,
        query: str,
        before_id: int,
        limit: int = 6,
    ) -> list[StoredMessage]:
        """在指定 stream 的历史消息里按词命中检索，供认知动作检索更早的聊天。

        不建 FTS 索引是有意的：messages 没有 FTS 表，新建一张要连带触发器与
        迁移，而 facts_fts 的 rowid 对齐问题在迁移中已出现过（迁移必须显式搬 id）。
        这里改用「分词 → LIKE 预筛 → Python 侧按命中词数打分」，预筛有硬上界
        ``_MESSAGE_SCAN_LIMIT``，代价可控且行为可单测。命中词数相同时按时间靠后优先，
        最近提及的那次几乎总是检索目标。

        :param stream_id: 目标 stream ID。
        :param query: 待检索的自然语言文本。
        :param before_id: 只检索该消息 ID 之前（不含）的历史；调用方传回合水位，
            使检索结果不会包含本批尚未处理的消息。
        :param limit: 最多返回的消息数，默认 ``6``。

        :return: 按时间正序排列的消息列表；无有效查询词或无命中时为空列表。

        :raises sqlite3.Error: 查询失败。

        副作用：只读 messages 表。

        性能：一次 LIKE 预筛最多返回 ``_MESSAGE_SCAN_LIMIT`` 行，打分在内存完成。
        """
        # 只取前若干个查询词：LIKE 条件是 OR 拼接，词越多预筛越接近全表扫描，
        # 而超出部分对命中排序的贡献迅速趋近于零。
        terms = list(dict.fromkeys(words(query)))[:_MESSAGE_QUERY_TERMS]
        if not terms:
            return []
        conditions = ' OR '.join('content LIKE ?' for _ in terms)
        patterns = [f'%{term}%' for term in terms]
        rows = self._db.execute(
            f'''SELECT id, role, content, created_at, sender_person_id FROM messages
                WHERE stream_id = ? AND id < ? AND ({conditions})
                ORDER BY id DESC LIMIT ?''',
            (stream_id, before_id, *patterns, _MESSAGE_SCAN_LIMIT),
        ).fetchall()
        scored: list[tuple[int, int, StoredMessage]] = []
        for r in rows:
            lowered = r[2].lower()
            hits = sum(1 for term in terms if term in lowered)
            if hits == 0:
                continue
            scored.append((hits, r[0], StoredMessage(
                role=r[1],
                content=r[2],
                created_at=r[3],
                sender_person_id=r[4],
                message_id=r[0],
            )))
        scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
        selected = [message for _, _, message in scored[:limit]]
        selected.sort(key=lambda message: message.message_id)
        return selected

    def rank_recalled_facts(
        self,
        candidates: Sequence[_FactT],
        query_embedding: bytes | None,
        limit: int,
        *,
        overrides: Mapping[str, Any] | None = None,
    ) -> list[_FactT]:
        """在已召回候选上附加向量相关度，不重新查询数据库。

        :param candidates: 同一轮取得的候选池：词面入口的 ``return_candidates``
            结果，可再并上 :meth:`dense_fact_candidates` 的稠密通道候选。
        :param query_embedding: 查询文本的小端 float32 packed 向量；为 ``None`` 时保留词面排序。
        :param limit: 最多返回的事实数量。
        :param overrides: 检索调优评估重放的草稿覆盖表；线上重排不传，按已生效
            profile 打分。
        :return: 按增强后分数降序截取的原候选对象列表；分数相同时保持候选池顺序。
        :raises ValueError: ``limit`` 小于零；查询向量或某条候选的 SQ8 非法，或
            两者维度不一致。
        副作用：不读写数据库，不修改传入候选对象。
        """
        if limit < 0:
            raise ValueError('事实召回上限不能小于零')
        query_vector = (
            query_unit_vector(query_embedding) if query_embedding is not None else None
        )
        ranked: list[tuple[float, _FactT]] = []
        for fact in candidates:
            relevance = fact.lexical_relevance
            # 行内没有 SQ8（新写入、向量尚未补算）的候选只取词面相关度。
            if query_vector is not None and fact.embedding_q8 is not None:
                relevance = fused_relevance(
                    relevance, q8_cosine(query_vector, fact.embedding_q8),
                )
            ranked.append((blend_score(relevance, fact.retention, overrides), fact))
        ranked.sort(key=lambda item: item[0], reverse=True)
        return [fact for _, fact in ranked[:limit]]

    def dense_fact_candidates(
        self,
        person_ids: Sequence[int] | None,
        query: str,
        query_embedding: bytes,
        limit: int,
        now: int | None = None,
        *,
        stream_kind: str,
        private_in_group: bool = False,
        exclude_marked: bool = False,
        exclude_ids: AbstractSet[int] = frozenset(),
        overrides: Mapping[str, Any] | None = None,
    ) -> list[ScopedFact]:
        """稠密通道：在与词面入口相同的范围内按 SQ8 余弦取事实候选。

        词面入口只能召回与检索词共享字面的事实；本入口补上语义相近而用词
        不同的那部分。产物与词面候选取并集后交给 :meth:`rank_recalled_facts`
        统一融合排序，自身不做最终截断。

        过滤口径与 :meth:`recall_facts_in_scope` / :meth:`recall_facts_across_persons`
        一致：已被取代的事实不进入，``exclude_marked`` 为真时排除「已被纠正」
        的事实，场合可见性逐条按 ``fact_visible_in_stream`` 判定。被可见性挡下的
        条目不发 ``memory_fact_scope_blocked``：本入口扫描范围内全部事实，挡下数
        反映的是库的构成而不是这次检索撞上了什么，计入同一账本会让它失去可比性。

        稠密候选的词面相关度按同一检索词补算真实 BM25，词面不匹配的记 0；
        一律记零会让它们在融合分上系统性地输给词面候选。

        :param person_ids: 检索范围内的人物 ID；``None`` 表示不按人物过滤，口径同
            :meth:`recall_facts_across_persons`，放行条件由调用方的会话门决定。
            空序列返回空列表。
        :param query: 与查询向量同源的检索文本，用于补算词面相关度。
        :param query_embedding: 查询文本的小端 float32 packed 向量。
        :param limit: 进提示词条数上限；本入口取 ``limit * 3`` 条，与词面入口的
            候选规模对齐。
        :param now: 可选当前 Unix 毫秒时间戳；省略时读取当前时钟。
        :param stream_kind: 当前读取发生的会话类型。
        :param private_in_group: ``conversation.private_facts_in_group`` 的当前值。
        :param exclude_marked: 是否排除「已被纠正」的事实。
        :param exclude_ids: 已在词面候选池中的事实 ID，不重复返回。
        :param overrides: 检索调优评估重放的草稿覆盖表；线上不传。
        :return: 按余弦降序的事实候选；``score`` 为词面阶段分，与词面入口同口径。
        :raises ValueError: 查询向量或库内 SQ8 非法，或两者维度不一致。
        :raises sqlite3.Error: 查询失败。
        副作用：只读 facts、facts_fts 与 memory_feedback_results，不写任何列、不提交事务。
        性能：每次读取范围内全部带 SQ8 的事实行（含溢出页），真机 560 条约 25 ms，
            随事实条数线性增长。
        """
        if person_ids is not None:
            scope = tuple(dict.fromkeys(person_ids))
            if not scope:
                return []
            person_sql = f'AND f.person_id IN ({",".join("?" for _ in scope)})'
        else:
            scope = ()
            person_sql = ''
        now = now if now is not None else current_time()
        rows = self._db.execute(
            f'''SELECT f.id, f.kind, f.content, f.strength, f.updated_at,
                       f.half_life_hours, f.person_id, f.origin_kind, f.embedding_q8
                FROM facts f
                WHERE f.embedding_q8 IS NOT NULL AND f.superseded_by IS NULL
                  {person_sql} AND {_MARKED_FILTER_SQL}''',
            (*scope, int(exclude_marked)),
        ).fetchall()
        eligible = {
            int(r[0]): r for r in rows
            if int(r[0]) not in exclude_ids
            and fact_visible_in_stream(r[7], stream_kind, private_in_group=private_in_group)
        }
        matrix = q8_matrix([(fact_id, r[8]) for fact_id, r in eligible.items()])
        picked = top_k(
            matrix, cosine_scores(matrix, query_unit_vector(query_embedding)), limit * 3,
        )
        if not picked:
            return []
        lexical: dict[int, float] = {}
        match = match_query(query)
        if match:
            placeholders = ','.join('?' for _ in picked)
            for row in self._db.execute(
                f'''SELECT rowid, bm25(facts_fts) FROM facts_fts
                    WHERE facts_fts MATCH ? AND rowid IN ({placeholders})''',
                (match, *(fact_id for fact_id, _ in picked)),
            ):
                lexical[int(row[0])] = relevance_from_bm25(row[1])
        candidates: list[ScopedFact] = []
        for fact_id, _ in picked:
            r = eligible[fact_id]
            ret = retention(r[3], r[4], r[5], now)
            relevance = lexical.get(fact_id, 0.0)
            candidates.append(ScopedFact(
                id=fact_id,
                kind=r[1],
                content=r[2],
                retention=ret,
                score=blend_score(relevance, ret, overrides),
                lexical_relevance=relevance,
                embedding_q8=r[8],
                half_life_hours=r[5],
                person_id=r[6],
            ))
        return candidates

    def reinforce_recalled_facts(
        self,
        facts: Sequence[ScopedFact],
        now: int | None = None,
    ) -> None:
        """强化同一轮最终实际用于回复的事实，不再次执行召回。

        回补按每条事实自带的 ``person_id`` 落行：召回范围扩到在场多人后，
        继续按单一人物回补会把别人的事实强度全记到当前说话人头上。

        :param facts: 已确认用于回复的召回事实名单，携带各自归属。
        :param now: 可选当前 Unix 毫秒时间戳；省略时读取当前时钟。
        :raises sqlite3.Error: 更新或提交失败。
        副作用：按传入事实 ID 更新强度、命中次数和下次评估时间并提交。
        """
        if not facts:
            return
        now = now if now is not None else current_time()
        for fact in facts:
            next_strength = reinforce(fact.retention)
            self._db.execute(
                '''UPDATE facts SET strength = ?, updated_at = ?, due_at = ?, active = 1,
                                     hit_count = hit_count + 1, last_hit_at = ?
                   WHERE id = ? AND person_id = ?''',
                (
                    next_strength,
                    now,
                    freeze_due_at(next_strength, now, fact.half_life_hours),
                    now,
                    fact.id,
                    fact.person_id,
                ),
            )
        self._db.commit()

    def store_embedding(self, fact_id: int, embedding: bytes) -> None:
        """为指定事实在同一条 UPDATE 里写入原向量与 SQ8。

        召回只读 SQ8 列。两列分两次提交时，进程在中间退出会留下「有原向量、
        无 SQ8」的行，这类行在下次启动补算之前不参与任何语义打分；与知识侧
        ``store_knowledge_vector_pair`` 同样一次写齐。

        :param fact_id: ``facts`` 表中的事实 ID。
        :param embedding: 小端 float32 packed 向量字节串；维度由调用方保证与索引一致。

        :raises ValueError: 原向量不能编码为合法 SQ8，数据库保持不变。
        :raises sqlite3.Error: 更新或提交失败。

        副作用：
            更新 ``facts.embedding`` 与 ``facts.embedding_q8`` 并提交事务；不存在的
            fact ID 不会新增记录。
        """
        self._db.execute(
            'UPDATE facts SET embedding = ?, embedding_q8 = ? WHERE id = ?',
            (embedding, quantize(embedding), fact_id),
        )
        self._db.commit()

    def facts_without_embedding(self, limit: int = 128) -> list[dict]:
        """读取尚未计算 embedding 的事实摘要，供后台批量补算。

        :param limit: 最多返回的事实数量，默认 ``128``；应为非负整数。

        :return: 包含 ``id`` 和 ``content`` 字段的事实字典列表。

        :raises sqlite3.Error: 查询失败。

        副作用：
            只读 ``facts`` 表，不修改记录或提交事务。
        """
        rows = self._db.execute(
            'SELECT id, content FROM facts WHERE embedding IS NULL LIMIT ?', (limit,)
        ).fetchall()
        return [{'id': r[0], 'content': r[1]} for r in rows]

    def sweep(self, now: int | None = None) -> int:
        """评估到期事实并冻结留存度低于阈值的记录。

        :param now: 可选当前 Unix 毫秒时间戳；省略时读取当前时钟。
        :return: 本次转为非活跃的事实数量。
        :raises sqlite3.Error: 查询、更新或提交失败。
        副作用：更新 facts.active 和 due_at，并提交事务。
        """
        now = now if now is not None else current_time()
        due = self._db.execute(
            'SELECT id, strength, updated_at, half_life_hours, active FROM facts WHERE active = 1 AND due_at <= ?',
            (now,)
        ).fetchall()
        if not due:
            return 0
        n = 0
        for f in due:
            ev = evaluate(DecayState(strength=f[1], updated_at=f[2], half_life_hours=f[3], active=bool(f[4])), now)
            if not ev.active:
                self._db.execute('UPDATE facts SET active = 0, due_at = ? WHERE id = ?', (ev.due_at, f[0]))
                n += 1
        self._db.commit()
        return n

    def top_facts(self, person_id: int, limit: int = 8,
                  now: int | None = None, *,
                  stream_kind: str,
                  private_in_group: bool = False,
                  exclude_marked: bool = False) -> list[RecalledFact]:
        """按当前留存度返回人物的活跃事实。

        已被取代（``superseded_by`` 非空）的事实不返回：它只留在库里构成取代链。

        :param person_id: 目标人物 ID。
        :param limit: 最多返回的事实数，默认值为 8。
        :param now: 可选当前 Unix 毫秒时间戳；省略时读取当前时钟。
        :param stream_kind: 当前读取发生的会话类型；唯一例外是抽取去重清单
            传旁路值 ``'all'``——清单的目的是去重不是输出，必须看到全部事实。
        :param private_in_group: ``conversation.private_facts_in_group`` 的当前值。
        :param exclude_marked: 为真时排除带「已被纠正」标记的事实，先于 ``limit``
            截断；抽取去重清单不传，理由同 ``stream_kind='all'``。
        :return: 按留存度降序排列的事实列表。
        副作用：只读 facts 与 memory_feedback_results 表，不执行命中回补；有事实被
            可见性规则挡下时发出一条 ``memory_fact_scope_blocked`` 事件。
        """
        now = now if now is not None else current_time()
        rows = self._db.execute(
            f'''SELECT f.id, f.kind, f.content, f.strength, f.updated_at,
                       f.half_life_hours, f.origin_kind
                FROM facts f
                WHERE f.person_id = ? AND f.active = 1 AND f.superseded_by IS NULL
                  AND {_MARKED_FILTER_SQL}''',
            (person_id, int(exclude_marked))
        ).fetchall()
        blocked = 0
        visible_rows = []
        for r in rows:
            if stream_kind == SCOPE_ALL or fact_visible_in_stream(
                r[6], stream_kind, private_in_group=private_in_group,
            ):
                visible_rows.append(r)
            else:
                blocked += 1
        if blocked:
            self._emit_scope_blocked(stream_kind, blocked)
        result = []
        for r in visible_rows:
            ret = retention(r[3], r[4], r[5], now)
            result.append(RecalledFact(id=r[0], kind=r[1], content=r[2], retention=ret, score=ret))
        result.sort(key=lambda x: x.score, reverse=True)
        return result[:limit]

    def all_facts(self, person_id: int, now: int | None = None) -> list[StoredFact]:
        """读取人物的全部事实并计算当前留存度和冻结状态。

        :param person_id: 目标人物 ID。
        :param now: 可选当前 Unix 毫秒时间戳；省略时读取当前时钟。
        :return: 按留存度降序排列的完整事实列表。
        副作用：只读 facts 表，不改变 active 字段。
        """
        now = now if now is not None else current_time()
        rows = self._db.execute(
            '''SELECT id, kind, content, strength, updated_at, half_life_hours, due_at, active
               FROM facts WHERE person_id = ?''',
            (person_id,)
        ).fetchall()
        result = []
        for r in rows:
            ret = retention(r[3], r[4], r[5], now)
            result.append(StoredFact(
                id=r[0], kind=r[1], content=r[2], retention=ret, score=ret,
                due_at=r[6], frozen=(r[7] == 0 or ret <= FREEZE)
            ))
        result.sort(key=lambda x: x.retention, reverse=True)
        return result

    def fact_count(self, person_id: int) -> dict[str, int]:
        """统计人物事实总数和当前活跃数。

        :param person_id: 目标人物 ID。
        :return: 含 `total` 和 `active` 两个整数键的字典。
        副作用：只读 facts 表。
        """
        row = self._db.execute(
            'SELECT COUNT(*), SUM(active) FROM facts WHERE person_id = ?', (person_id,)
        ).fetchone()
        return {'total': row[0] or 0, 'active': row[1] or 0}

    # ------------------------------------------------------------------ 待说的话
    def queue_utterance(self, source: str, text: str, deliver_after: int,
                        expires_at: int, emotion: str | None = None,
                        now: int | None = None) -> int:
        """向待说话队列表写入一条带投放窗口的文本。

        :param source: 产生该文本的来源标识。
        :param text: 待投放正文；首尾空白会移除，规范化后为空时不写入。
        :param deliver_after: 最早允许投放的 Unix 毫秒时间戳。
        :param expires_at: 投放截止 Unix 毫秒时间戳。
        :param emotion: 可选情绪标识。
        :param now: 可选创建时间戳；省略时读取当前毫秒时钟。

        :return: 新建待说话记录的 ID；文本为空时返回 ``0``。

        :raises sqlite3.Error: 插入或提交失败。

        副作用：
            写入 ``pending_utterances`` 并提交事务。
        """
        now = now if now is not None else current_time()
        text = text.strip()
        if not text:
            return 0
        cur = self._db.execute(
            '''INSERT INTO pending_utterances (source, emotion, text, deliver_after, expires_at, created_at)
               VALUES (?, ?, ?, ?, ?, ?)''',
            (source, emotion, text, deliver_after, expires_at, now)
        )
        self._db.commit()
        return cur.lastrowid or 0

    def due_utterances(self, now: int | None = None, limit: int = 4) -> list[dict[str, Any]]:
        """读取当前已到投放时间且尚未过期的待说话记录。

        :param now: 可选当前 Unix 毫秒时间戳；省略时读取当前时钟。
        :param limit: 最多返回的记录数，默认 ``4``。

        :return: 按记录 ID 升序排列、包含 ``id``、``source``、``emotion`` 和 ``text`` 字段的列表。

        :raises sqlite3.Error: 查询失败。

        副作用：
            只读 ``pending_utterances`` 表，不标记记录已投放。
        """
        now = now if now is not None else current_time()
        rows = self._db.execute(
            '''SELECT id, source, emotion, text FROM pending_utterances
               WHERE delivered_at IS NULL AND deliver_after <= ? AND expires_at > ?
               ORDER BY id ASC LIMIT ?''',
            (now, now, limit)
        ).fetchall()
        return [{'id': r[0], 'source': r[1], 'emotion': r[2], 'text': r[3]} for r in rows]

    def mark_delivered(self, ids: list[int], now: int | None = None) -> None:
        """将指定待说话记录标记为已投放。

        :param ids: 待更新的记录 ID 列表；空列表不执行数据库操作。
        :param now: 可选投放时间戳；省略时读取当前毫秒时钟。

        :raises sqlite3.Error: 更新或提交失败。

        副作用：
            更新匹配记录的 ``delivered_at`` 并提交事务；不存在的 ID 被忽略。
        """
        if not ids:
            return
        now = now if now is not None else current_time()
        placeholders = ','.join('?' * len(ids))
        self._db.execute(
            f'UPDATE pending_utterances SET delivered_at = ? WHERE id IN ({placeholders})',
            (now, *ids)
        )
        self._db.commit()

    def has_queued_since(self, source: str, since: int) -> bool:
        """判断指定来源在给定时间之后是否创建过待说话记录。

        :param source: 待匹配的来源标识。
        :param since: 起始 Unix 毫秒时间戳，包含该时刻。

        :return: 存在满足条件的记录时返回 ``True``，否则返回 ``False``。

        :raises sqlite3.Error: 查询失败。
        """
        row = self._db.execute(
            'SELECT 1 FROM pending_utterances WHERE source = ? AND created_at >= ? LIMIT 1',
            (source, since)
        ).fetchone()
        return row is not None

    def pending_utterance_count(self) -> int:
        """统计尚未标记为已投放的待说话记录数量。

        :return: ``delivered_at IS NULL`` 的待说话记录数量。

        :raises sqlite3.Error: 查询失败。
        """
        row = self._db.execute(
            'SELECT COUNT(*) FROM pending_utterances WHERE delivered_at IS NULL'
        ).fetchone()
        return row[0] if row else 0

    # ------------------------------------------------------------------ meta JSON 键值
    def load_pending_promises(self) -> list[dict[str, Any]]:
        """读取持久化的跨重启约定列表。

        :return: 仅包含字典项的约定列表；meta 值缺失、解析失败或顶层不是列表时返回空列表。

        :raises sqlite3.Error: 读取 meta 表失败。
        """
        raw = self.read_json(_PENDING_PROMISES_KEY, [])
        if not isinstance(raw, list):
            return []
        return [item for item in raw if isinstance(item, dict)]

    def save_pending_promises(self, promises: list[dict[str, Any]]) -> None:
        """整批覆盖持久化的跨重启约定快照。

        :param promises: 可 JSON 序列化的约定字典列表。

        :raises sqlite3.Error: meta 值写入或提交失败。
        :raises TypeError: 约定列表不可 JSON 序列化。

        副作用：
            覆盖 meta 表中的约定 JSON 值并提交事务。
        """
        self.write_json(_PENDING_PROMISES_KEY, promises)

    def read_json(self, key: str, fallback: Any) -> Any:
        """读取 meta 表中的 JSON 值，解析失败时返回调用方指定的回退值。

        :param key: meta 表键名。
        :param fallback: 键不存在或 JSON 无效时返回的值。
        :return: JSON 解码后的对象，或 `fallback`。
        副作用：只读 meta 表。
        """
        row = self._db.execute('SELECT value FROM meta WHERE key = ?', (key,)).fetchone()
        if not row:
            return fallback
        try:
            return json.loads(row[0])
        except Exception:
            return fallback

    def write_json(self, key: str, value: Any) -> None:
        """把值序列化为 JSON 并覆盖写入 meta 表。

        :param key: meta 表键名。
        :param value: 可 JSON 序列化的值。
        :return: 无返回值。
        :raises TypeError: 值不可 JSON 序列化。
        :raises sqlite3.Error: 写入或提交失败。
        副作用：插入/更新 meta 记录并提交事务。
        """
        self._db.execute(
            'INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)',
            (key, json.dumps(value, ensure_ascii=False))
        )
        self._db.commit()

    def user_spoke_after(self, stream_id: int, at: int) -> bool:
        """判断指定 stream 在时间点之后是否出现用户消息。

        :param stream_id: 目标 stream ID。
        :param at: 比较用的 Unix 毫秒时间戳，严格使用 `created_at > at`。
        :return: 存在匹配用户消息时返回 `True`。
        副作用：只读 messages 表。
        """
        row = self._db.execute(
            """SELECT 1 FROM messages
               WHERE stream_id = ? AND role = 'user' AND created_at > ? LIMIT 1""",
            (stream_id, at),
        ).fetchone()
        return row is not None
