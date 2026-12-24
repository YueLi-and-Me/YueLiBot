"""认知动作的定义与内置实现。

认知动作是 ReAct 回环中的非终局工具：不产生用户可见产物，将检索结果渲染为
观察文本回灌给模型，由模型在下一轮决定终局动作。轮次预算与动作空间收窄分别
由 ``ConversationAgent`` 的循环与 ``action_protocol.available_actions`` 负责，
本模块不处理；按名分发的职责已并入工具注册表，本模块只保留检索实现。

内置动作：

- ``recall``：检索长期记忆（会话在场者的事实与该 stream 的情节）。
- ``inspect``：检索本 stream 水位之前的聊天原文。
- ``consult``：检索知识层（knowledge）。知识不进入每轮上下文组装，仅在
  主动查询时出现。

依赖：``src.core.memory.store``、``src.core.memory.knowledge`` 的只读检索接口与
``src.core.platform_io.types``；三个实现由 ``src.core.services.chat`` 包装成
工具执行器绑定进注册表，不反向依赖聊天服务或模型层。recall 与 consult 可选地
接收一个重排回调（由聊天服务用 ``model_tasks.rerank`` 装配）：有它时先取一个更大的
候选池，逐条打相关度分，分数不到检索调优 ``rerank_min_score`` 的不返回。
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from functools import partial
from typing import Awaitable, Callable, List, Protocol, Sequence

import sqlite3

from src.core.db.connection import run_in_thread
from src.core.runtime.clock import now as current_time
from src.core.memory.association import (
    ShortTermActivation, SpreadHit, link_together, node_id, recall_hops, spread,
)
from src.core.memory.dense import KnowledgeVectorIndex
from src.core.memory.knowledge import (
    PUBLIC_KNOWLEDGE_SQL,
    RELEASE_SOURCES_SQL,
    KnowledgeHit,
    balance_release_hits,
    knowledge_candidates,
    search_knowledge,
    touch_knowledge,
)
from src.core.memory.scope import fact_visible_in_stream
from src.core.memory.store import MemoryStore, RecalledEpisode, ScopedFact, StoredMessage
from src.core.memory.tuning import rerank_min_score
from src.core.observe import events as trace
from src.core.platform_io.registry import qq_message_text
from src.core.platform_io.types import StreamKind

# 回灌给模型的观察正文上限（字符），同一轮各认知动作共享。观察会占用本回合上下文
# 预算，且每多一轮 ReAct 就再占一次；超出上限只截断观察，不截断 Bot 原本的历史。
# 取值须容下一次 consult 的全部命中：5 条知识、每条至多 _KNOWLEDGE_ITEM_MAX_CHARS。
OBSERVATION_MAX_CHARS = 3000
# action_decision 事件里合并观察的摘要上限（字符）。该字段是同一轮各工具结果的
# 拼接副本，只用于看出查了什么、有无命中；每个工具的完整结果记在 tool_execution 事件里。
OBSERVATION_EVENT_MAX_CHARS = 300
# 单条记忆、情节与历史消息的展示上限。一条超长消息不应挤掉其余命中项。
_ITEM_MAX_CHARS = 80
# 单条知识的展示上限（字符）：切块上限 500 字加小标题，知识块整块展示。按 80 字
# 截断时一块知识只露出开头一句，检索命中了也读不到内容。
_KNOWLEDGE_ITEM_MAX_CHARS = 600

# 配置了重排时的候选池规模，与离线评估重排效果时的候选池口径一致：
# - 事实：词面与向量两路的入口各传 10（两个入口内部各取三倍）；
# - 情节：取 8 条；
# - 知识：词面与向量两路各取 10 条。
# 候选池越大，重排一次的 token 与耗时越多（实测每次约 50 条、中位 0.6 秒）。
_RERANK_FACT_LIMIT = 10
_RERANK_EPISODE_LIMIT = 8
_RERANK_KNOWLEDGE_PER_CHANNEL = 10

# (人物 ID, stream ID) -> 该 stream 内的显示名。群聊历史正文不存储说话人前缀，
# 渲染检索结果时必须实时查询，否则观察结果中会出现无归属的发言。
SpeakerNamer = Callable[[int, int], str]

# 检索词与候选文本列表进、等长相关度分数列表出的重排回调；失败时抛异常。
RerankScores = Callable[[str, Sequence[str]], Awaitable[List[float]]]


def _clip(text: str, limit: int) -> str:
    """按字符上限截断文本并显式标注截断，避免模型把残句当完整原文。

    :param text: 原始文本。
    :param limit: 字符上限；必须大于 0。
    :return: 未超限时原样返回，超限时返回截断后加省略标记的文本。
    """
    stripped = text.strip()
    if len(stripped) <= limit:
        return stripped
    return f'{stripped[:limit]}…（已截断）'


@dataclass(frozen=True)
class CognitiveScope:
    """一个回合内所有认知动作共享的检索范围。

    范围在回合开始时定死、不随轮次变化：Bot 这一回合能查到的东西是固定的，
    否则「回合固定快照」这条性质会被多轮检索悄悄破坏。

    :ivar stream_id: 当前会话 ID；检索不跨会话，与既有隐私硬隔离同一条边界。
    :ivar person_ids: 事实检索覆盖的人物范围，通常是本回合上下文里的在场者。
    :ivar cross_person: 主动检索是否放开人物范围（跨在场者）。只有非群聊会话
        且当前对话者是 owner 时才放开；被动注入不受此字段影响。放开后可见性
        规则（``origin_kind`` × ``stream_kind``）照旧逐条生效。
    """

    stream_id: int
    person_ids: tuple[int, ...]
    cross_person: bool = False


@dataclass(frozen=True)
class CognitiveRequest:
    """一次认知动作的执行请求。

    :ivar action: 动作名，必须是执行器已注册的名字。
    :ivar query: 模型在动作头里写的检索词，已确认非空。
    :ivar stream_id: 当前会话 ID；检索范围不跨会话，隐私边界与既有硬隔离一致。
    :ivar stream_kind: 会话类型；决定检索结果要不要带说话人显示名。
    :ivar person_ids: 检索事实时的人物范围，通常是本回合上下文里的在场者。
    :ivar message_watermark: 本回合消息水位；历史检索只看水位之前的消息，
        使认知轮看到的东西不会随批次外新消息漂移。
    :ivar cross_person: 事实检索是否放开人物范围；由回合开始时的范围快照透传，
        一轮之内不变。
    """

    action: str
    query: str
    stream_id: int
    stream_kind: StreamKind
    person_ids: tuple[int, ...]
    message_watermark: int
    cross_person: bool = False


@dataclass(frozen=True)
class CognitiveObservation:
    """一次认知动作的执行结果。

    :ivar text: 回灌给模型的观察正文；无命中时返回明确的「没找到」文本而非空串，
        供模型区分「想不起来」与需要编造的情况。
    :ivar hit_count: 命中条目数，供事件账本与后续标定使用。
    """

    text: str
    hit_count: int

    def __post_init__(self) -> None:
        """拒绝空观察：无命中必须由动作显式声明。"""
        if not self.text.strip():
            raise ValueError('认知动作的观察正文不能为空')
        if self.hit_count < 0:
            raise ValueError('认知动作的命中条目数不能为负')


class CognitiveAction(Protocol):
    """一个认知动作需要满足的窄协议。"""

    name: str

    async def execute(self, request: CognitiveRequest) -> CognitiveObservation:
        """执行检索并返回可直接回灌给模型的观察。

        :param request: 本轮认知动作的输入。
        :return: 非空观察正文与条目计数；无命中时正文由动作显式声明。
        """
        ...


@dataclass(frozen=True)
class _SpreadBlocked:
    """一次扩散里被读取侧规则挡下的命中数，按理由分类。

    五条理由分属两类规则：``scope_facts`` 与 ``other_stream_episodes`` 是会话
    可见性；``superseded_facts``、``marked_facts`` 与 ``pending_rebuild_episodes``
    是「这条记忆已经不作数」——取代、纠正与纠错重建。两类都由三个读取入口强制执行。

    :ivar scope_facts: 被场合规则挡下的事实数。
    :ivar superseded_facts: 已被新事实取代（``superseded_by`` 非空）的事实数。
    :ivar marked_facts: 带「已被纠正」标记的事实数。
    :ivar other_stream_episodes: 属于别的 stream 的情节数。
    :ivar pending_rebuild_episodes: 待纠错重建（``needs_rebuild = 1``）的情节数。
    """

    scope_facts: int = 0
    superseded_facts: int = 0
    marked_facts: int = 0
    other_stream_episodes: int = 0
    pending_rebuild_episodes: int = 0


def _public_only(db: sqlite3.Connection, stream_id: int, stream_kind: StreamKind) -> bool:
    """只有主人自己的会话可以访问跨会话的私有知识和联想。"""
    if stream_kind != 'direct':
        return stream_kind != 'desktop'
    return db.execute(
        """SELECT 1 FROM streams s JOIN identities i
           ON s.platform=i.platform AND s.external_id=i.external_id
           JOIN persons p ON p.id=i.person_id
           WHERE s.id=? AND s.kind='direct' AND p.kind='owner'""", (stream_id,),
    ).fetchone() is None


class RecallAction:
    """检索长期记忆：会话在场者的事实与该 stream 的情节。

    事实与情节按需检索，不逐轮无条件注入系统提示词；常驻注入仅保留最小集。
    """

    name = 'recall'

    def __init__(
        self,
        store: MemoryStore,
        speaker_name: SpeakerNamer,
        db: sqlite3.Connection,
        *,
        fact_limit: int = 5,
        episode_limit: int = 3,
        private_in_group: bool = False,
        exclude_pending_rebuild: bool = False,
        exclude_marked: bool = False,
        embed_query: Callable[[str], Awaitable[bytes | None]] | None = None,
        rerank: RerankScores | None = None,
    ) -> None:
        """保存记忆检索依赖与每类结果的条数上限。

        :param store: 记忆存储；只使用其只读检索接口。
        :param speaker_name: 人物显示名解析函数，用于说明事实归属于谁。
        :param db: 当前库连接，供联想层读写边；与 ``ConsultAction`` 同惯例直接收连接。
        :param fact_limit: 单次返回的事实条数上限，必须大于 0。
        :param episode_limit: 单次返回的情节条数上限，必须大于 0。
        :param private_in_group: ``conversation.private_facts_in_group`` 的当前值；
            事实可见性由读取场合决定，见 ``memory/scope.py``。
        :param exclude_pending_rebuild: 反馈纠错的情节屏蔽开关当前值，取
            ``memory_feedback.enabled and memory_feedback.episode_query_block_enabled``；
            打开后待重建的情节不参与联想扩散，与 ``recall_episodes`` 同口径。
            与 ``private_in_group`` 同样在构造时取值：配置热重载只换引用不重建
            本对象，两个开关都要下次重启才生效。
        :param exclude_marked: 反馈纠错的事实硬过滤开关当前值，取
            ``memory_feedback.enabled and memory_feedback.hard_filter_enabled``；
            打开后带「已被纠正」标记的事实既不进检索结果，也不经联想扩散回来。
            取值时机与上两个开关相同。
        :param embed_query: 查询向量回调（``VectorService.embed_query`` 口径：服务
            禁用或失败时返回 ``None``）。有向量时事实检索并上稠密通道并按融合分
            重排；为 ``None`` 或回调返回 ``None`` 时只走词面。
        :param rerank: 重排回调；为 ``None`` 时按融合分排序、不设相关度下限。
            给了回调时候选池放宽到 ``_RERANK_*`` 的规模，按重排分数排序并过下限。
        :raises ValueError: 任一上限小于 1。
        """
        if fact_limit < 1 or episode_limit < 1:
            raise ValueError('记忆检索条数上限必须大于 0')
        self._store = store
        self._embed_query = embed_query
        self._rerank = rerank
        self._speaker_name = speaker_name
        self._db = db
        self._fact_limit = fact_limit
        self._episode_limit = episode_limit
        self._private_in_group = private_in_group
        self._exclude_pending_rebuild = exclude_pending_rebuild
        self._exclude_marked = exclude_marked
        # 短期激活留在动作实例上，作用范围因此仅限进程内：进程重启后重新构造，残留自动消失。
        self._activation = ShortTermActivation()

    def _describe_node(self, hit: SpreadHit, stream_id: int) -> str:
        """把一条扩散命中渲染成一句「顺带想起」。

        :param hit: 扩散结果。
        :param stream_id: 当前会话 ID，用于解析事实归属的显示名。
        :return: 一句可直接进观察文本的描述；指向的记忆已不存在时返回空串。
        :raises sqlite3.Error: 查询失败。
        副作用：只读。
        """
        if hit.ref_kind == 'fact':
            row = self._db.execute(
                'SELECT person_id, content FROM facts WHERE id = ?', (hit.ref_id,)
            ).fetchone()
            if row is None:
                return ''
            who = self._speaker_name(int(row[0]), stream_id)
            return f'还想到关于{who}：{_clip(str(row[1]), _ITEM_MAX_CHARS)}'
        if hit.ref_kind == 'episode':
            row = self._db.execute(
                'SELECT summary FROM episodes WHERE id = ?', (hit.ref_id,)
            ).fetchone()
            return f'还想到你们聊过：{_clip(str(row[0]), _ITEM_MAX_CHARS)}' if row else ''
        row = self._db.execute(
            f'SELECT content FROM knowledge WHERE id = ? AND NOT ({RELEASE_SOURCES_SQL})', (hit.ref_id,)
        ).fetchone()
        return f'还想到：{_clip(str(row[0]), _ITEM_MAX_CHARS)}' if row else ''

    def _filter_spread_visible(
        self,
        hits: list[SpreadHit],
        stream_id: int,
        stream_kind: StreamKind,
    ) -> tuple[list[SpreadHit], _SpreadBlocked]:
        """按读取侧规则过滤扩散命中，返回可见子集与分类被挡计数。

        扩散沿「一起被点亮过」的边走，边不携带任何读取侧约束，这些约束必须在
        这里补回，否则三个读取入口一条都不放的记忆能经两跳进入当前提示词。
        五条判据：

        1. 事实的场合可见性，走与三个读取入口相同的 ``fact_visible_in_stream``；
        2. 事实是否已被取代。三个入口一律带 ``superseded_by IS NULL``；而取代
           只回填该列、不动 ``active``（见 ``MemoryStore._apply_supersede``），
           扩散侧的留存度计算又只看 ``active = 1``，被新值替换掉的旧事实因此
           能以「还想到关于 X」的形式复活；``memory_nodes`` / ``memory_edges``
           全程没有删除入口，这条路径不会自行消失；
        3. 事实是否带「已被纠正」标记，仅在 ``exclude_marked`` 打开时生效，
           与读取入口的同名参数同口径；纯否定只打标、不取代，第 2 条挡不住它；
        4. 情节严格限定 ``episodes.stream_id`` 等于当前 stream，与
           ``recall_episodes`` 的 ``e.stream_id = ?`` 同口径；
        5. 情节是否待纠错重建，仅在 ``exclude_pending_rebuild`` 打开时生效，
           与 ``recall_episodes`` 的同名参数同口径——用户明确纠正过的情节不该
           换条通道回来。

        知识和人物事实都可能从私聊提取，扩散到这些节点时也要核对来源。
        同一命中可能同时满足多条判据，事实按取代、纠正、场合的顺序判定，
        情节先查会话再查重建状态，每条只计一次。按节点类型批量取数，
        避免在循环中逐条查库。已删除的事实与情节由 _describe_node 渲染为空串。

        :param hits: ``spread()`` 的原始命中。
        :param stream_id: 当前会话 ID。
        :param stream_kind: 当前会话类型。
        :return: ``(可见命中, 分类被挡计数)``；可见命中保持原顺序。
        :raises sqlite3.Error: 查询失败。
        副作用：只读。
        """
        public_only = _public_only(self._db, stream_id, stream_kind)
        knowledge_ids = [hit.ref_id for hit in hits if hit.ref_kind == 'knowledge']
        allowed_knowledge = set()
        if public_only and knowledge_ids:
            marks = ','.join('?' * len(knowledge_ids))
            allowed_knowledge = {row[0] for row in self._db.execute(
                f'SELECT id FROM knowledge WHERE id IN ({marks}) AND {PUBLIC_KNOWLEDGE_SQL}',
                knowledge_ids,
            )}
        fact_ids = [hit.ref_id for hit in hits if hit.ref_kind == 'fact']
        episode_ids = [hit.ref_id for hit in hits if hit.ref_kind == 'episode']
        fact_rows: dict[int, tuple[str, int | None, bool]] = {}
        if fact_ids:
            placeholders = ','.join('?' * len(fact_ids))
            fact_rows = {
                int(row[0]): (str(row[1]), row[2], bool(row[3]))
                for row in self._db.execute(
                    'SELECT f.id, f.origin_kind, f.superseded_by,'
                    ' EXISTS (SELECT 1 FROM memory_feedback_results r'
                    '         WHERE r.fact_id = f.id AND r.marked = 1)'
                    f' FROM facts f WHERE f.id IN ({placeholders})',
                    fact_ids,
                )
            }
        episode_rows: dict[int, tuple[int, int]] = {}
        if episode_ids:
            placeholders = ','.join('?' * len(episode_ids))
            episode_rows = {
                int(row[0]): (int(row[1]), int(row[2]))
                for row in self._db.execute(
                    'SELECT id, stream_id, needs_rebuild FROM episodes'
                    f' WHERE id IN ({placeholders})',
                    episode_ids,
                )
            }
        visible: list[SpreadHit] = []
        scope_facts = 0
        superseded_facts = 0
        marked_facts = 0
        other_stream_episodes = 0
        pending_rebuild_episodes = 0
        for hit in hits:
            if hit.ref_kind == 'fact':
                fact = fact_rows.get(hit.ref_id)
                if fact is not None:
                    origin_kind, superseded_by, marked = fact
                    if superseded_by is not None:
                        superseded_facts += 1
                        continue
                    if marked and self._exclude_marked:
                        marked_facts += 1
                        continue
                    if not fact_visible_in_stream(
                        origin_kind, 'group' if public_only else stream_kind, private_in_group=self._private_in_group,
                    ):
                        scope_facts += 1
                        continue
            elif hit.ref_kind == 'episode':
                episode = episode_rows.get(hit.ref_id)
                if episode is not None:
                    episode_stream, needs_rebuild = episode
                    if episode_stream != stream_id:
                        other_stream_episodes += 1
                        continue
                    if needs_rebuild and self._exclude_pending_rebuild:
                        pending_rebuild_episodes += 1
                        continue
            elif hit.ref_kind == 'knowledge' and public_only and hit.ref_id not in allowed_knowledge:
                continue
            visible.append(hit)
        return visible, _SpreadBlocked(
            scope_facts=scope_facts,
            superseded_facts=superseded_facts,
            marked_facts=marked_facts,
            other_stream_episodes=other_stream_episodes,
            pending_rebuild_episodes=pending_rebuild_episodes,
        )

    def _fact_pool(
        self,
        request: CognitiveRequest,
        query_embedding: bytes | None,
        limit: int,
    ) -> list[ScopedFact]:
        """取事实候选池：词面入口的候选并上稠密通道的候选，不排序、不截断。

        :param request: 已校验的认知动作请求。
        :param query_embedding: 查询向量；为 ``None`` 时只取词面候选。
        :param limit: 传给两个入口的条数上限，入口内部各取其三倍作为候选。
        :return: 去重后的事实候选。
        :raises sqlite3.Error: 底层检索失败。
        副作用：只读；有事实被可见性规则挡下时由入口发出事件。
        """
        # 人物范围的门在会话层（非群聊 + owner 对话者），这里只忠实执行；
        # 可见性规则仍在读取入口逐条生效。None 表示跨人物检索。
        person_scope = None if request.cross_person else request.person_ids
        if person_scope is None:
            pool = self._store.recall_facts_across_persons(
                request.query, limit=limit,
                stream_kind=request.stream_kind,
                private_in_group=self._private_in_group,
                return_candidates=True,
                exclude_marked=self._exclude_marked,
            )
        else:
            pool = self._store.recall_facts_in_scope(
                person_scope, request.query, limit=limit,
                stream_kind=request.stream_kind,
                private_in_group=self._private_in_group,
                return_candidates=True,
                exclude_marked=self._exclude_marked,
            )
        if query_embedding is not None:
            pool = [*pool, *self._store.dense_fact_candidates(
                person_scope, request.query, query_embedding, limit,
                stream_kind=request.stream_kind,
                private_in_group=self._private_in_group,
                exclude_marked=self._exclude_marked,
                exclude_ids={fact.id for fact in pool},
            )]
        return pool

    async def _reranked(
        self,
        request: CognitiveRequest,
        query_embedding: bytes | None,
        rerank: RerankScores,
    ) -> tuple[list[ScopedFact], list[RecalledEpisode]]:
        """放宽候选池，经重排打分后按下限过滤并截取条数上限。

        事实与情节放进同一次重排请求，分数可以直接比较；返回的条目的 ``score``
        换成重排分数，后续建边与扩散的种子权重沿用它。

        :param request: 已校验的认知动作请求。
        :param query_embedding: 查询向量；为 ``None`` 时事实只取词面候选。
        :param rerank: 重排回调。
        :return: ``(事实, 情节)``，各自按重排分数降序。
        :raises Exception: 重排请求失败时原样上抛。
        副作用：一次重排请求；写一条 ``recall_rerank`` 观察事件。
        """
        fact_pool = self._fact_pool(request, query_embedding, _RERANK_FACT_LIMIT)
        episode_pool = self._store.recall_episodes(
            request.stream_id, request.query, limit=_RERANK_EPISODE_LIMIT,
        )
        scores = await rerank(
            request.query,
            [fact.content for fact in fact_pool] + [episode.summary for episode in episode_pool],
        )
        floor = rerank_min_score()
        fact_scores, episode_scores = scores[:len(fact_pool)], scores[len(fact_pool):]
        facts = sorted(
            (replace(fact, score=score) for fact, score in zip(fact_pool, fact_scores) if score >= floor),
            key=lambda fact: fact.score, reverse=True,
        )[:self._fact_limit]
        episodes = sorted(
            (replace(episode, score=score)
             for episode, score in zip(episode_pool, episode_scores) if score >= floor),
            key=lambda episode: episode.score, reverse=True,
        )[:self._episode_limit]
        trace.emit(
            'recall_rerank',
            action=self.name,
            query=request.query,
            candidates=len(scores),
            kept=len(facts) + len(episodes),
            floor=floor,
            topScore=round(max(scores), 3) if scores else None,
        )
        return facts, episodes

    async def execute(self, request: CognitiveRequest) -> CognitiveObservation:
        """按检索词召回事实与情节并渲染为观察文本。

        :param request: 已校验的认知动作请求。
        :return: 含命中条目的观察；两类都为空时返回明确的「没想起来」。
        :raises sqlite3.Error: 底层检索失败时原样上抛，由 Agent 记为失败状态。
        :raises Exception: 重排请求失败时原样上抛，不退回融合分排序。
        副作用：只读记忆库；不回补事实强度，检索本身不应改写遗忘曲线。
            装配了查询向量回调时发起一次 embedding 请求；装配了重排回调时发起
            一次重排请求，并写一条 ``recall_rerank`` 观察事件。
        """
        query_embedding = (
            await self._embed_query(request.query) if self._embed_query is not None else None
        )
        if self._rerank is None:
            fact_pool = self._fact_pool(request, query_embedding, self._fact_limit)
            # 无查询向量时融合退化为词面分，排序与词面入口直接截断的结果一致。
            facts = self._store.rank_recalled_facts(fact_pool, query_embedding, self._fact_limit)
            episodes = self._store.recall_episodes(
                request.stream_id, request.query, limit=self._episode_limit,
            )
        else:
            facts, episodes = await self._reranked(request, query_embedding, self._rerank)
        if not facts and not episodes:
            return CognitiveObservation(
                text=f'你想了一下，没有想起任何和「{request.query}」有关的事。',
                hit_count=0,
            )
        lines = [f'关于「{request.query}」，你想起这些：']
        for fact in facts:
            who = self._speaker_name(fact.person_id, request.stream_id)
            lines.append(f'- 你记得关于{who}：{_clip(fact.content, _ITEM_MAX_CHARS)}')
        for episode in episodes:
            lines.append(f'- 你们聊过：{_clip(episode.summary, _ITEM_MAX_CHARS)}')

        # 第二步：从命中的这些出发沿边扩散，把未被查询但被关联出来的内容也纳入观察。
        # 与种子分开成段：种子是 Bot 记得的内容，扩散结果是关联引出的内容；
        # 混在一起时模型会把联想当作确凿记忆复述。跳数为 0 时整段不做。
        seeds = (
            [('fact', fact.id, fact.score) for fact in facts]
            + [('episode', episode.id, episode.score) for episode in episodes]
        )
        now = current_time()
        hops = recall_hops()
        visible_hits: list[SpreadHit] = []
        blocked = _SpreadBlocked()
        if hops:
            spread_hits = spread(self._db, seeds, now, hops=hops, activation=self._activation)
            # 扩散沿边跨场合，读取侧规则在这里补回，被挡下的节点不渲染。
            visible_hits, blocked = self._filter_spread_visible(
                spread_hits, request.stream_id, request.stream_kind,
            )
            if blocked.scope_facts:
                # 与三个读取入口同一条规则，记进同一个账本，四条通道的计数才可比较。
                trace.emit(
                    'memory_fact_scope_blocked',
                    streamKind=request.stream_kind,
                    blocked=blocked.scope_facts,
                )
            if visible_hits:
                lines.append('顺带想起来的：')
                for hit in visible_hits:
                    text = self._describe_node(hit, request.stream_id)
                    if text:
                        lines.append(f'- {text}')

        # 只在直接命中之间建边、点亮激活：联想带出的条目再和种子连线，常被带出的
        # 节点会越连越多，最后每次都被带出来。
        adopted = [(kind, ref) for kind, ref, _ in seeds]
        link_together(self._db, adopted, now)
        # node_id 会按需补建 memory_nodes 行，事务必须在这里收掉：adopted 少于两条时
        # link_together 直接返回，既不建节点也不提交，这批行没有别的收尾点。留着不提交
        # 会让写事务一直挂在本线程的连接上，同一进程里别的线程再写就要等到 busy_timeout。
        with self._db:
            adopted_ids = [node_id(self._db, kind, ref) for kind, ref in adopted]
        self._activation.touch(adopted_ids, now)
        # 只记真正跑过的扩散：联想面板据此统计「扩散跑过几次」。
        if hops:
            trace.emit(
                'memory_spread',
                query=request.query,
                seeds=len(seeds),
                spread=len(visible_hits),
                hops=hops,
                # 五条判据分别计数，不合并成一个总数：合并之后真机上无法回答
                # 「是谁挡的」。场合规则的事实数走 memory_fact_scope_blocked 账本
                # （与三个读取入口同账本），其余四项是扩散通道独有的，只在这里出现。
                blockedEpisodes=blocked.other_stream_episodes,
                blockedSuperseded=blocked.superseded_facts,
                blockedMarked=blocked.marked_facts,
                blockedRebuild=blocked.pending_rebuild_episodes,
                # 真机上靠它区分「跨人生效了但没命中」与「门没开」两种零命中。
                crossPerson=request.cross_person,
            )
        return CognitiveObservation(
            text='\n'.join(lines),
            hit_count=len(facts) + len(episodes) + len(visible_hits),
        )


class InspectAction:
    """检索本 stream 水位之前的聊天原文。

    工作记忆窗口之外的消息对本轮不可见，本动作提供对该范围的读取。

    检索结果不进入 selectable_message_ids：可选集约束回复投递目标，检索仅扩展
    理解范围；二者分离以保持回合快照不变。
    """

    name = 'inspect'

    def __init__(
        self,
        store: MemoryStore,
        speaker_name: Callable[[int, int, int], str],
        *,
        limit: int = 6,
    ) -> None:
        """保存消息检索依赖与返回条数上限。

        :param store: 记忆存储；只使用其只读消息检索接口。
        :param speaker_name: 人物显示名解析函数，群聊结果按此加说话人前缀。
        :param limit: 单次返回的消息条数上限，必须大于 0。
        :raises ValueError: 上限小于 1。
        """
        if limit < 1:
            raise ValueError('历史消息检索条数上限必须大于 0')
        self._store = store
        self._speaker_name = speaker_name
        self._limit = limit

    async def execute(self, request: CognitiveRequest) -> CognitiveObservation:
        """按检索词翻找水位之前的历史消息并渲染为观察文本。

        :param request: 已校验的认知动作请求。
        :return: 按时间正序渲染的命中消息；无命中时返回明确的「没找到」。
        :raises sqlite3.Error: 底层检索失败时原样上抛，由 Agent 记为失败状态。
        副作用：只读消息表。
        """
        messages = self._store.search_messages(
            request.stream_id,
            request.query,
            before_id=request.message_watermark,
            limit=self._limit,
        )
        if not messages:
            return CognitiveObservation(
                text=(
                    f'你翻了翻更早的聊天记录，没有找到和「{request.query}」有关的内容。'
                ),
                hit_count=0,
            )
        lines = [f'更早的聊天记录里和「{request.query}」有关的几条（按时间正序）：']
        for message in messages:
            lines.append(f'- {self._label(message, request)}')
        return CognitiveObservation(text='\n'.join(lines), hit_count=len(messages))

    def _label(self, message: StoredMessage, request: CognitiveRequest) -> str:
        """把一条历史消息渲染成「说话人：正文」。

        :param message: 记忆库返回的消息记录。
        :param request: 当前请求，提供 stream 维度与会话类型。
        :return: 群聊带说话人显示名、私聊只给正文的单行文本。
        :raises RuntimeError: 群聊 user 消息缺少发送者人物 ID。
        """
        content = _clip(message.content, _ITEM_MAX_CHARS)
        if message.role == 'assistant':
            return f'你说：{content}'
        if request.stream_kind != 'group':
            return f'对方说：{content}'
        if message.sender_person_id is None:
            raise RuntimeError('群聊历史消息缺少 sender_person_id')
        name = self._speaker_name(message.sender_person_id, request.stream_id, message.message_id)
        return f'{name}：{qq_message_text(content)}'


class ConsultAction:
    """检索知识层（knowledge）：概念、定义与事实性资料。

    与 ``recall`` 的分工：recall 检索有遗忘曲线的记忆，consult 检索无衰减的知识。
    命中经 ``touch_knowledge`` 记录计数，供检索调优，不参与打分。
    """

    name = 'consult'

    def __init__(
        self,
        db: sqlite3.Connection,
        *,
        embed_query: Callable[[str], Awaitable[bytes | None]] | None = None,
        rerank: RerankScores | None = None,
        limit: int = 5,
    ) -> None:
        """保存知识检索依赖与返回条数上限。

        :param db: 当前库连接，须为 ``db.connection.Database`` 句柄：检索在线程池里
            执行，句柄按线程建连接；裸 ``sqlite3.Connection`` 不能跨线程使用。知识
            检索直接走 ``memory.knowledge`` 而不经 ``MemoryStore``——那里管的是
            「Bot 的记忆」的衰减曲线，知识没有曲线。
        :param embed_query: 可选的查询向量回调（``VectorService.embed_query``
            口径：服务禁用或失败时返回 ``None``）；为 ``None`` 时只用 BM25。
        :param rerank: 重排回调；为 ``None`` 时按融合分取前若干条、不设相关度下限。
        :param limit: 单次返回的知识条数上限，必须大于 0。
        :raises ValueError: 上限小于 1。
        """
        if limit < 1:
            raise ValueError('知识检索条数上限必须大于 0')
        self._db = db
        self._embed_query = embed_query
        self._rerank = rerank
        self._limit = limit
        # 稠密通道要在全部知识向量上打分；索引随动作实例常驻，库内向量有变化时
        # 按修订号自行重建，见 memory/dense.py。
        self._vector_index = KnowledgeVectorIndex(db)

    async def execute(self, request: CognitiveRequest) -> CognitiveObservation:
        """按检索词查知识并渲染为观察文本。

        :param request: 已校验的认知动作请求。
        :return: 含命中条目的观察；无命中时返回明确的「没找到」。
        :raises sqlite3.Error: 底层检索失败时原样上抛，由 Agent 记为失败状态。
        :raises Exception: 重排请求失败时原样上抛，不退回融合分排序。
        副作用：只读知识库；向量服务失败时退回 BM25（与 recall 的向量缺失口径
            一致）；库内知识向量有变化后的首次检索会重建常驻索引；对实际展示的
            命中记 hit_count / last_hit_at 并提交事务。装配了重排回调时发起一次
            重排请求，并写一条 ``recall_rerank`` 观察事件。
        """
        query_embedding: bytes | None = None
        if self._embed_query is not None:
            try:
                query_embedding = await self._embed_query(request.query)
            except Exception:
                # 向量服务故障不阻断检索：退回纯 BM25，与 embed.py 的既有口径一致。
                query_embedding = None
        # 经线程池检索：稠密路要在两万余条向量上整块打分（热缓存约 0.1 秒），
        # 知识向量有变化后的首次检索还要重建常驻索引（0.6～2.4 秒），放在事件
        # 循环上会让所有会话一起卡住。数据库句柄按线程建连接，池线程可直接读。
        if self._rerank is None:
            hits = await run_in_thread(partial(
                search_knowledge, self._db, request.query, self._limit,
                query_embedding=query_embedding,
                vector_index=self._vector_index,
                public_only=_public_only(self._db, request.stream_id, request.stream_kind),
            ))
        else:
            hits = await self._reranked(request, query_embedding, self._rerank)
        if not hits:
            return CognitiveObservation(
                text=f'你查了查自己知道的东西，没有找到和「{request.query}」有关的知识。',
                hit_count=0,
            )
        lines = [f'关于「{request.query}」，你查到这些知识：']
        for hit in hits:
            lines.append(f'- {_clip(hit.content, _KNOWLEDGE_ITEM_MAX_CHARS)}')
        touch_knowledge(self._db, [hit.id for hit in hits], current_time())
        return CognitiveObservation(text='\n'.join(lines), hit_count=len(hits))

    async def _reranked(
        self,
        request: CognitiveRequest,
        query_embedding: bytes | None,
        rerank: RerankScores,
    ) -> list[KnowledgeHit]:
        """取整个候选池，经重排打分后按下限过滤并截取条数上限。

        :param request: 已校验的认知动作请求。
        :param query_embedding: 查询向量；为 ``None`` 时只取词面候选。
        :param rerank: 重排回调。
        :return: 按重排分数降序的命中，``score`` 换成重排分数。
        :raises Exception: 重排请求失败时原样上抛。
        副作用：一次重排请求；写一条 ``recall_rerank`` 观察事件。
        """
        pool = await run_in_thread(partial(
            knowledge_candidates, self._db, request.query, _RERANK_KNOWLEDGE_PER_CHANNEL,
            query_embedding=query_embedding,
            vector_index=self._vector_index,
            public_only=_public_only(self._db, request.stream_id, request.stream_kind),
        ))
        # 与展示同一个截断长度：重排看到的就是模型将要读到的内容。
        scores = await rerank(
            request.query, [_clip(hit.content, _KNOWLEDGE_ITEM_MAX_CHARS) for hit in pool],
        )
        floor = rerank_min_score()
        qualified = sorted(
            (replace(hit, score=score) for hit, score in zip(pool, scores) if score >= floor),
            key=lambda hit: hit.score, reverse=True,
        )
        hits = await run_in_thread(
            partial(balance_release_hits, self._db, request.query, qualified, self._limit)
        )
        trace.emit(
            'recall_rerank',
            action=self.name,
            query=request.query,
            candidates=len(scores),
            kept=len(hits),
            floor=floor,
            topScore=round(max(scores), 3) if scores else None,
        )
        return hits
