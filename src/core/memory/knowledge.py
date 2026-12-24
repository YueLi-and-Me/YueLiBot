"""知识层（L3）的索引维护与向量重算读写。

knowledge 不是「Bot 的记忆」而是「Bot 知道的事」：没有衰减，不参与遗忘曲线。
本模块的写侧服务于两件事——

- 全文索引补齐：``knowledge_fts`` 是 ``content=''`` 的外部内容表，``rowid``
  必须与 ``knowledge.id`` 显式对齐（这个项目在 ``facts_fts`` 上踩过一次：
  对不齐会让检索结果指向错误的行，而且行数看起来完全正常）；
- 向量重算：待办集合就是 ``embedding IS NULL``，无需游标表即可断点续跑。

检索侧（``search_knowledge`` / ``knowledge_candidates`` / ``related_concepts`` /
``touch_knowledge``）在同模块的检索一节；两个检索入口的稠密向量路依赖 ``dense.py``
的 SQ8 打分与常驻索引，由 ``agent/cognition.py`` 的 ``ConsultAction`` 调用：未配置
重排时用 ``search_knowledge``，配置了重排时用 ``knowledge_candidates`` 取整个候选池。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, List, Sequence, Tuple

import re
import sqlite3

import numpy as np

from .decay import relevance_from_bm25, retention_weight
from .dense import (
    KnowledgeVectorIndex,
    cosine_scores,
    fused_relevance,
    query_unit_vector,
    top_k,
)
from .similarity import exact_key
from .tokenize import index_tokens, match_query


def knowledge_without_fts(db: sqlite3.Connection, limit: int) -> list[tuple[int, str]]:
    """读取尚未进入 ``knowledge_fts`` 的知识行，供索引补齐。

    :param db: 当前库连接。
    :param limit: 最多返回的行数。
    :return: ``(id, content)`` 列表，按主键正序。
    :raises sqlite3.Error: 查询失败。
    副作用：只读 knowledge 与 knowledge_fts。
    """
    rows = db.execute(
        '''SELECT k.id, k.content FROM knowledge k
           WHERE NOT EXISTS (SELECT 1 FROM knowledge_fts WHERE knowledge_fts.rowid = k.id)
           ORDER BY k.id LIMIT ?''',
        (limit,),
    ).fetchall()
    return [(r[0], r[1]) for r in rows]


def index_knowledge(db: sqlite3.Connection, limit: int = 1000) -> int:
    """为尚未索引的知识行补建 FTS 索引，``rowid`` 显式对齐主键。

    同时回填 ``knowledge.tokens_v2``，与 facts 的口径一致（索引文本与预分词
    列内容相同）。可反复调用：已索引的行不会被选中，天然幂等。

    :param db: 当前库连接。
    :param limit: 单次最多处理的行数；调用方循环调用直至返回 0。
    :return: 本次建入索引的行数。
    :raises sqlite3.Error: 查询、写入或提交失败。
    副作用：写入 knowledge_fts 与 knowledge.tokens_v2 并提交事务。
    """
    rows = knowledge_without_fts(db, limit)
    for kid, content in rows:
        tokens = index_tokens(content)
        # 外部内容表不会感知主表行的存在，rowid 必须显式给足，漏对齐会让
        # 检索结果指向错误的行。
        db.execute(
            'INSERT INTO knowledge_fts (rowid, tokens) VALUES (?, ?)', (kid, tokens)
        )
        db.execute('UPDATE knowledge SET tokens_v2 = ? WHERE id = ?', (tokens, kid))
    if rows:
        db.commit()
    return len(rows)


def add_knowledge(
    db: sqlite3.Connection,
    content: str,
    source: str,
    now: int,
    batch_id: int | None = None,
) -> int:
    """写入一条知识并同步建好全文索引，返回其主键。

    索引必须当场建，不能留给离线重算：``search_knowledge`` 是
    ``knowledge_fts JOIN knowledge`` 的形态，没有 FTS 行的知识不是排名靠后，
    而是整行检索不到，且该缺失不易察觉。

    向量由上层写入链路在本函数返回 ID 后生成；启动期补算与
    ``scripts/maintain/knowledge_reindex.py`` 负责历史缺口。缺向量时检索仍可使用 BM25。

    去重靠 ``content_key`` 唯一约束，与 ``facts.content_key`` 同口径
    （``similarity.exact_key``）。重复内容直接返回既有行 ID，不新增、不报错——
    同一件事被不同批次的对话反复提到是常态，不是异常。

    :param db: 当前库连接。
    :param content: 知识正文；首尾空白会去掉，规范化后为空时返回 0。
    :param source: 来源标识，例如 ``fact_extract``。
    :param now: 当前毫秒时间戳。
    :param batch_id: 导入来源批次 ID；仅新建行时落库，重复命中既有行不回填——
        已存在的知识不属于后来导入它的那个批次。
    :return: 新建或既有知识行的 ID；``content`` 为空时返回 0。
    :raises sqlite3.Error: 写入或提交失败。
    副作用：写入 knowledge 与 knowledge_fts 并提交事务。
    """
    text = (content or '').strip()
    if not text:
        return 0
    key = exact_key(text)
    row = db.execute('SELECT id FROM knowledge WHERE content_key = ?', (key,)).fetchone()
    if row is not None:
        return int(row[0])
    cursor = db.execute(
        '''INSERT INTO knowledge (content, content_key, source, created_at, import_batch_id)
           VALUES (?, ?, ?, ?, ?)''',
        (text, key, source, now, batch_id),
    )
    kid = int(cursor.lastrowid)
    tokens = index_tokens(text)
    # 外部内容表不感知主表行，rowid 必须显式对齐主键——这个项目在 facts_fts 上
    # 踩过一次：对不齐会让检索结果指向错误的行，而行数看起来完全正常。
    db.execute('INSERT INTO knowledge_fts (rowid, tokens) VALUES (?, ?)', (kid, tokens))
    db.execute('UPDATE knowledge SET tokens_v2 = ? WHERE id = ?', (tokens, kid))
    db.commit()
    return kid


def knowledge_without_embedding(db: sqlite3.Connection, limit: int) -> list[tuple[int, str]]:
    """读取尚未计算向量的知识行，供启动期或离线重算。

    :param db: 当前库连接。
    :param limit: 最多返回的行数。
    :return: ``(id, content)`` 列表，按主键正序。
    :raises sqlite3.Error: 查询失败。
    副作用：只读 knowledge 表。
    """
    rows = db.execute(
        'SELECT id, content FROM knowledge WHERE embedding IS NULL ORDER BY id LIMIT ?',
        (limit,),
    ).fetchall()
    return [(r[0], r[1]) for r in rows]


# ---------------------------------------------------------------- 检索


@dataclass
class KnowledgeHit:
    """一条知识检索命中。

    :ivar id: ``knowledge`` 表主键。
    :ivar content: 知识正文。
    :ivar score: 排序分数；词面与向量融合后的相关度。知识没有衰减（它不是
        「Bot 的记忆」而是「Bot 知道的事」），``retention`` 项恒取 1。
    """

    id: int
    content: str
    score: float


# 全局可用的来源仅含主动导入的资料以及明确出自群聊的抽取结果。
# 老版自动抽取没有会话标记，不能由当前查询者的身份反推出原始来源。
PUBLIC_KNOWLEDGE_SQL = "source IN ('import_center','migrate-m4','fact_extract:group')"
# 公告只由开发者插件授权查询，不通过联想扩散绕过通道筛选。
RELEASE_SOURCES_SQL = "source IN ('release_notes','dev_release_notes')"
release_access: Callable[[], bool] | None = None


_DEV_QUERY_RE = re.compile(r'(?<![a-z])dev(?![a-z])|开发版|开发分支', re.I)
_STABLE_QUERY_RE = re.compile(r'(?<![a-z])(?:stable|main)(?![a-z])|正式版|稳定版', re.I)
_VERSION_IN_QUERY_RE = re.compile(
    r'(?<![0-9.])[0-9]+\.[0-9]+\.[0-9]+(?:-dev\.[0-9]+)?(?![0-9.])'
)
_RECENT_QUERY_RE = re.compile(r'最新|最近|上次|这次|本次')


def is_dual_release_query(query: str) -> bool:
    """判断检索词是否同时指向正式版与开发版两个公告通道。"""
    return bool(_DEV_QUERY_RE.search(query) and _STABLE_QUERY_RE.search(query))


def _latest_source_clause(source: str) -> Tuple[str, List[str]]:
    """构造限定某个公告来源只命中其最新写入版本的 SQL 子句。"""
    clause = """ AND (source != ? OR content LIKE (
        SELECT substr(content, 1, instr(content, ' 版本')) || '版本%'
        FROM knowledge WHERE source = ? ORDER BY id DESC LIMIT 1
    ))"""
    return clause, [source, source]


def _release_scope(query: str) -> Tuple[str, List[str]]:
    """只约束发布说明。默认查正式版，明确对比时保留两个通道并收敛提及的版本。

    公告按各自通道递增写入，每条以同一项目名和完整版本号开头。
    最新版本按该来源最后写入的前缀定位，不能用字符串排序开发版序号。
    """
    dev = _DEV_QUERY_RE.search(query)
    stable = _STABLE_QUERY_RE.search(query)
    versions = list(dict.fromkeys(_VERSION_IN_QUERY_RE.findall(query.lower())))
    recent = _RECENT_QUERY_RE.search(query)
    if dev and stable:
        stable_versions = [ver for ver in versions if '-dev.' not in ver]
        dev_versions = [ver for ver in versions if '-dev.' in ver]
        scope = ''
        args: List[str] = []
        if stable_versions:
            likes = ' OR '.join('content LIKE ?' for _ in stable_versions)
            scope += f' AND (source != ? OR ({likes}))'
            args.append('release_notes')
            args.extend(f'YueLiBot {ver} 版本%' for ver in stable_versions)
        elif recent:
            clause, extra = _latest_source_clause('release_notes')
            scope += clause
            args.extend(extra)
        if dev_versions:
            likes = ' OR '.join('content LIKE ?' for _ in dev_versions)
            scope += f' AND (source != ? OR ({likes}))'
            args.append('dev_release_notes')
            args.extend(f'YueLiBot {ver} 版本%' for ver in dev_versions)
        elif recent:
            clause, extra = _latest_source_clause('dev_release_notes')
            scope += clause
            args.extend(extra)
        return scope, args
    selected, excluded = ('dev_release_notes', 'release_notes') if dev else ('release_notes', 'dev_release_notes')
    scope = ' AND source != ?'
    args = [excluded]
    if len(versions) == 1:
        version = versions[0]
        prefix = f'YueLiBot {version}'
        pattern = prefix + ('-dev.% 版本%' if dev and '-dev.' not in version else ' 版本%')
        scope += ' AND (source != ? OR content LIKE ?)'
        args.extend([selected, pattern])
    elif not versions and recent and (
        dev or stable or re.search(r'月璃|yuelibot|版本更新', query, re.I)
    ):
        clause, extra = _latest_source_clause(selected)
        scope += clause
        args.extend(extra)
    return scope, args


def balance_release_hits(
    db: sqlite3.Connection,
    query: str,
    hits: Sequence[KnowledgeHit],
    limit: int,
) -> list[KnowledgeHit]:
    """在双通道公告对比检索截断时为正式版与开发版各自保留保底名额。

    原因：双通道对比查询中，若开发版条目的词面或重排相关度整体略高于正式版，
    单纯按总分取前 ``limit`` 条会将正式版条目全部挤出，导致模型无法对比两版。
    仅当开发者公告权限已启用、查询同时提及两通道、总命中超出 ``limit`` 且候选池中
    确实同时存在两通道命中时介入，其余检索路径保持原排序切片不变。

    :param db: 当前库连接。
    :param query: 原始查询词。
    :param hits: 已按分数降序排列的候选命中序列。
    :param limit: 返回条数上限。
    :return: 长度不超过 ``limit``、按分数降序排列的命中列表。
    """
    if limit < 1:
        return []
    ordered = list(hits)
    if len(ordered) <= limit or limit < 2:
        return ordered[:limit]
    access = release_access
    if access is None or not access() or not is_dual_release_query(query):
        return ordered[:limit]
    placeholders = ','.join('?' * len(ordered))
    sources = {
        int(row[0]): str(row[1])
        for row in db.execute(
            f'SELECT id, source FROM knowledge WHERE id IN ({placeholders})',
            [hit.id for hit in ordered],
        ).fetchall()
    }
    stable_hits = [hit for hit in ordered if sources.get(hit.id) == 'release_notes']
    dev_hits = [hit for hit in ordered if sources.get(hit.id) == 'dev_release_notes']
    if not stable_hits or not dev_hits:
        return ordered[:limit]
    per_side = min(max(1, limit // 2), len(stable_hits), len(dev_hits))
    chosen: List[KnowledgeHit] = []
    chosen_ids: set[int] = set()
    for hit in (*stable_hits[:per_side], *dev_hits[:per_side]):
        if hit.id not in chosen_ids:
            chosen.append(hit)
            chosen_ids.add(hit.id)
    for hit in ordered:
        if len(chosen) >= limit:
            break
        if hit.id not in chosen_ids:
            chosen.append(hit)
            chosen_ids.add(hit.id)
    chosen.sort(key=lambda item: item.score, reverse=True)
    return chosen


def search_knowledge(
    db: sqlite3.Connection,
    query: str,
    limit: int,
    *,
    query_embedding: bytes | None = None,
    vector_index: KnowledgeVectorIndex | None = None,
    public_only: bool = False,
) -> list[KnowledgeHit]:
    """按 BM25 与 SQ8 稠密向量两路取候选、融合打分检索知识。

    两路各取 ``limit * 3`` 条候选，取并集后按融合分截取前 ``limit`` 条，候选池的
    构成见 :func:`knowledge_candidates`。

    :param db: 当前库连接。
    :param query: 待检索的自然语言查询。
    :param limit: 最多返回的条数；小于 1 时返回空列表。
    :param query_embedding: 查询文本的小端 float32 packed 向量；``None`` 时只走词面路。
    :param vector_index: 常驻的知识向量索引，含义同 :func:`knowledge_candidates`。
    :return: 按相关度降序的命中列表。
    :raises ValueError: 查询向量非法，或其维度与库内 SQ8 向量不一致。
    :raises RuntimeError: meta 表缺少知识向量修订号。
    :raises sqlite3.Error: 查询失败。
    副作用：只读，不提交事务。
    """
    if limit < 1:
        return []
    candidates = knowledge_candidates(
        db, query, limit * 3, query_embedding=query_embedding, vector_index=vector_index,
        public_only=public_only,
    )
    return balance_release_hits(db, query, candidates, limit)


def knowledge_candidates(
    db: sqlite3.Connection,
    query: str,
    per_channel: int,
    *,
    query_embedding: bytes | None = None,
    vector_index: KnowledgeVectorIndex | None = None,
    public_only: bool = False,
) -> list[KnowledgeHit]:
    """取知识检索的整个候选池，按融合分降序、不截断。

    两路各取 ``per_channel`` 条候选后取并集：

    1. 词面路：FTS5 按 BM25 取前若干条；
    2. 稠密路：查询向量与全部知识的 SQ8 向量算余弦取前若干条。用词不同、
       BM25 排不进前列的条目由这一路补进候选池。

    并集内每条按 ``dense.fused_relevance`` 打分，与事实召回同一个公式。只在
    稠密路出现的条目按同一检索式补算真实 BM25，而不是记作零：
    ``relevance_from_bm25`` 在高分段趋于饱和，词面路的条目普遍在 0.8 以上，
    记零会让稠密路的条目在融合分上几乎不可能胜出，这条通道等于没接。
    行内没有 SQ8（刚写入、尚未补算向量）的条目只取词面相关度。知识不衰减，
    留存度恒取 1。

    :param db: 当前库连接。
    :param query: 待检索的自然语言查询。
    :param per_channel: 每一路取的候选条数；小于 1 时返回空列表。
    :param query_embedding: 查询文本的小端 float32 packed 向量；``None`` 时
        只走词面路，结果与引入稠密路之前一致。
    :param vector_index: 常驻的知识向量索引，长期存活的调用方（``ConsultAction``）
        应持有一个复用；省略时本次临时整表读取 SQ8，只适合脚本与用例。
    :return: 按融合分降序的全部候选；查询既无有效词又无查询向量时返回空列表。
    :raises ValueError: 查询向量非法，或其维度与库内 SQ8 向量不一致。
    :raises RuntimeError: meta 表缺少知识向量修订号。
    :raises sqlite3.Error: 查询失败。
    副作用：只读 knowledge_fts、knowledge 与 meta；不写任何列、不提交事务。
        命中计数由调用方在确认采用后经 :func:`touch_knowledge` 单独记录。
    """
    if per_channel < 1:
        return []
    match = match_query(query)
    if not match and query_embedding is None:
        return []
    access = release_access
    allowed = access is not None and access()
    scope = ''
    if public_only:
        scope = f' AND {PUBLIC_KNOWLEDGE_SQL}'
        if allowed:
            scope = f' AND ({PUBLIC_KNOWLEDGE_SQL} OR {RELEASE_SOURCES_SQL})'
    elif not allowed:
        scope = f' AND NOT ({RELEASE_SOURCES_SQL})'
    # 全文和向量查正文共用同一来源条件，避免重排重新带回另一通道。
    release_scope, release_args = _release_scope(query) if allowed else ('', [])
    scope += release_scope
    lexical: dict[int, float] = {}
    contents: dict[int, str] = {}
    if match:
        for row in db.execute(
            f'''SELECT k.id, k.content, bm25(knowledge_fts) AS bm
               FROM knowledge_fts JOIN knowledge k ON k.id = knowledge_fts.rowid
               WHERE knowledge_fts MATCH ?{scope}
               ORDER BY bm ASC LIMIT ?''',
            (match, *release_args, per_channel),
        ):
            lexical[int(row[0])] = relevance_from_bm25(row[2])
            contents[int(row[0])] = row[1]
    cosines: dict[int, float] = {}
    if query_embedding is not None:
        index = vector_index if vector_index is not None else KnowledgeVectorIndex(db)
        matrix = index.matrix()
        scores = cosine_scores(matrix, query_unit_vector(query_embedding))
        dense_only = [
            kid for kid, _ in top_k(matrix, scores, per_channel) if kid not in lexical
        ]
        if dense_only:
            placeholders = ','.join('?' * len(dense_only))
            for row in db.execute(
                f'SELECT id, content FROM knowledge WHERE id IN ({placeholders}){scope}',
                (*dense_only, *release_args),
            ):
                contents[int(row[0])] = row[1]
            if match:
                for row in db.execute(
                    f'''SELECT rowid, bm25(knowledge_fts) FROM knowledge_fts
                        WHERE knowledge_fts MATCH ? AND rowid IN ({placeholders})''',
                    (match, *dense_only),
                ):
                    lexical[int(row[0])] = relevance_from_bm25(row[1])
            for kid in dense_only:
                lexical.setdefault(kid, 0.0)
        # 两路候选的余弦都取自同一次整库打分；矩阵行按 id 升序，二分定位行号。
        candidate_ids = np.fromiter(lexical, dtype=np.int64, count=len(lexical))
        rows_at = np.searchsorted(matrix.ids, candidate_ids)
        for kid, at in zip(candidate_ids.tolist(), rows_at.tolist()):
            if at < len(matrix) and int(matrix.ids[at]) == kid:
                cosines[kid] = float(scores[at])
    scored: list[KnowledgeHit] = []
    for kid, relevance in lexical.items():
        # 稠密路命中的行可能在打分与取正文之间被删除，取不到正文即视为已不存在。
        if kid not in contents:
            continue
        if kid in cosines:
            relevance = fused_relevance(relevance, cosines[kid])
        scored.append(KnowledgeHit(
            id=kid, content=contents[kid], score=relevance * retention_weight(1.0),
        ))
    scored.sort(key=lambda hit: hit.score, reverse=True)
    return scored


def related_concepts(db: sqlite3.Connection, concept: str, limit: int) -> list[str]:
    """沿 ``knowledge_edges`` 走一跳，返回与概念直接相连的相邻概念。

    边在库里是有向存储，但「相关」的语义不看方向——A→B 与 B→A 都让两者相邻，
    因此两个方向都走，同一邻居按最强的一条边计。多跳扩散由联想层负责，这里不做。

    :param db: 当前库连接。
    :param concept: 起点概念名；不在 ``knowledge_nodes`` 里时返回空列表。
    :param limit: 最多返回的概念数。
    :return: 按边 ``strength`` 降序的概念名列表。
    :raises sqlite3.Error: 查询失败。
    副作用：只读 knowledge_nodes 与 knowledge_edges。
    """
    name = concept.strip()
    if not name or limit < 1:
        return []
    row = db.execute(
        'SELECT id FROM knowledge_nodes WHERE concept = ?', (name,)
    ).fetchone()
    if row is None:
        return []
    node_id = row[0]
    rows = db.execute(
        '''SELECT concept, MAX(strength) AS s FROM (
               SELECT n.concept AS concept, e.strength AS strength
               FROM knowledge_edges e JOIN knowledge_nodes n ON n.id = e.target_id
               WHERE e.source_id = ? AND e.target_id != ?
               UNION ALL
               SELECT n.concept AS concept, e.strength AS strength
               FROM knowledge_edges e JOIN knowledge_nodes n ON n.id = e.source_id
               WHERE e.target_id = ? AND e.source_id != ?
           ) GROUP BY concept ORDER BY s DESC, concept LIMIT ?''',
        (node_id, node_id, node_id, node_id, limit),
    ).fetchall()
    return [r[0] for r in rows]


def touch_knowledge(db: sqlite3.Connection, ids: Sequence[int], now: int) -> None:
    """记录一批知识被命中：``hit_count`` 加一、``last_hit_at`` 更新。

    只落数据供后续检索调优，不参与本轮打分：知识没有衰减曲线可改写，
    计数仅用于观测。与 facts 的命中回补不同源：那边的写回驱动遗忘曲线，
    这边只是账本。

    :param db: 当前库连接。
    :param ids: 被命中的 ``knowledge.id`` 序列；同一次调用里的重复 id 只计一次。
    :param now: 命中时刻的 Unix 毫秒时间戳。
    :raises sqlite3.Error: 更新或提交失败。
    副作用：更新 knowledge 表并提交事务；不存在的 id 被静默忽略。
    """
    unique = list(dict.fromkeys(ids))
    if not unique:
        return
    db.executemany(
        'UPDATE knowledge SET hit_count = hit_count + 1, last_hit_at = ? WHERE id = ?',
        [(now, kid) for kid in unique],
    )
    db.commit()
