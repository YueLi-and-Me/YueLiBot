"""W4 知识检索验收。

对应 开发文档 memory-w4-knowledge.md（不随代码分发） 第三节与第五节：
- ★W4-3：向量服务整批失败（embedding 留 NULL）时 search_knowledge 仍能靠
  BM25 返回结果，不抛异常、不中断调用方；
- ★W4-4：knowledge_fts 的 rowid 与 knowledge.id 对齐——按第二条的关键词检索，
  返回的必须是第二条；
- BM25 + 向量联合打分复用 decay.py 的 relevance_from_bm25() 与 score()，
  知识无衰减（retention 恒取 1）；related_concepts 一跳按 strength 排序；
  touch_knowledge 只做命中计数，不参与打分。
"""

from __future__ import annotations

import sqlite3
import struct

from src.core.memory import knowledge
from src.core.memory.knowledge import (
    index_knowledge,
    related_concepts,
    search_knowledge,
    touch_knowledge,
)
from src.core.memory.quantize import store_knowledge_vector_pair
from src.core.memory.similarity import exact_key
from src.core.memory.store import MemoryStore

_NOW = 1_750_000_000_000


def _seed(db: sqlite3.Connection, contents: list[str]) -> list[int]:
    """播种知识行并补建 FTS，返回 id 列表。"""
    ids = []
    for content in contents:
        cur = db.execute(
            'INSERT INTO knowledge (content, content_key, source, created_at)'
            ' VALUES (?, ?, ?, ?)',
            (content, exact_key(content), 'migrate-m4', _NOW),
        )
        ids.append(cur.lastrowid)
    db.commit()
    index_knowledge(db, limit=1000)
    return ids


def _vec(*values: float) -> bytes:
    return struct.pack(f'{len(values)}f', *values)


def test_search_hits_the_row_its_tokens_belong_to(db) -> None:
    """★W4-4：两条内容不同的知识，按第二条的关键词检索，返回的必须是第二条。"""
    MemoryStore(db)
    ids = _seed(db, ['光年之外的殖民船仍在航行', '幻影坦克擅长光学迷彩伏击'])

    hits = search_knowledge(db, '光学迷彩', 5)

    assert [h.id for h in hits] == [ids[1]]
    assert '幻影坦克' in hits[0].content


def test_search_returns_results_when_vectors_missing(db) -> None:
    """★W4-3：向量重算整批失败（embedding 留 NULL）时，带查询向量检索仍走 BM25。"""
    MemoryStore(db)
    _seed(db, ['勾股定理：直角三角形两直角边的平方和等于斜边的平方'])
    query_embedding = _vec(1.0, 0.0, 0.0, 0.0)

    hits = search_knowledge(db, '勾股定理', 5, query_embedding=query_embedding)

    assert len(hits) == 1, 'embedding 为 NULL 不允许拖垮 BM25 召回'
    assert hits[0].score > 0


def test_search_ignores_raw_embedding_column(db) -> None:
    """检索只读 SQ8：原 float32 列损坏（且无 SQ8）时照常走词面相关度。"""
    MemoryStore(db)
    ids = _seed(db, ['折射率匹配是光学迷彩的原理'])
    db.execute('UPDATE knowledge SET embedding = ? WHERE id = ?', (b'\x00', ids[0]))
    db.commit()

    hits = search_knowledge(db, '折射率', 5, query_embedding=_vec(1.0, 0.0, 0.0, 0.0))

    assert [h.id for h in hits] == [ids[0]]


def test_vector_fusion_can_overrule_lexical_order(db) -> None:
    """联合打分真实生效：词面更优的 A 与语义更优的 B，给查询向量后 B 排到前面。"""
    MemoryStore(db)
    ids = _seed(db, ['迷彩迷彩迷彩，满屏都是迷彩', '迷彩涂层与光学折射原理'])
    query_embedding = _vec(1.0, 0.0, 0.0, 0.0)
    # A 的向量与查询相反（余弦 -1），B 的向量与查询相同（余弦 1）；按生产链路同写原向量与 SQ8。
    store_knowledge_vector_pair(db, ids[0], _vec(-1.0, 0.0, 0.0, 0.0))
    store_knowledge_vector_pair(db, ids[1], _vec(1.0, 0.0, 0.0, 0.0))

    lexical = search_knowledge(db, '迷彩', 5)
    fused = search_knowledge(db, '迷彩', 5, query_embedding=query_embedding)

    assert lexical[0].id == ids[0], '前置条件：词面上 A 必须更优，否则这个用例什么也没证明'
    assert fused[0].id == ids[1], '向量融合后语义更优的 B 必须反超'
    assert all(0.0 <= h.score <= 1.0 for h in fused)


def test_search_rejects_empty_query(db) -> None:
    """无有效检索词时返回空列表，不让 FTS 收到空 MATCH。"""
    MemoryStore(db)
    _seed(db, ['任何东西'])
    assert search_knowledge(db, '的了和', 5) == []
    assert search_knowledge(db, '', 5) == []


def test_related_concepts_walks_one_hop_ordered_by_strength(db) -> None:
    """沿 knowledge_edges 走一跳，两个方向都算相关，按 strength 降序。"""
    MemoryStore(db)
    now = _NOW
    for concept in ('幻影坦克', '天启坦克', '光棱塔', '磁暴线圈'):
        db.execute('INSERT INTO knowledge_nodes (concept, created_at) VALUES (?, ?)',
                   (concept, now))
    node = {r[1]: r[0] for r in db.execute('SELECT id, concept FROM knowledge_nodes')}
    edges = [
        ('幻影坦克', '天启坦克', 18.0),
        ('光棱塔', '幻影坦克', 200.0),   # 反向边同样算相关
        ('幻影坦克', '磁暴线圈', 5.0),
        ('天启坦克', '光棱塔', 99.0),    # 与幻影坦克无关，不许出现（那是两跳）
    ]
    for source, target, strength in edges:
        db.execute(
            'INSERT INTO knowledge_edges (source_id, target_id, strength, updated_at)'
            ' VALUES (?, ?, ?, ?)',
            (node[source], node[target], strength, now),
        )
    db.commit()

    related = related_concepts(db, '幻影坦克', 10)
    assert related == ['光棱塔', '天启坦克', '磁暴线圈']
    assert related_concepts(db, '幻影坦克', 2) == ['光棱塔', '天启坦克']
    assert related_concepts(db, '不存在的概念', 10) == []
    assert related_concepts(db, '  ', 10) == []


def test_touch_knowledge_counts_hits(db) -> None:
    """命中计数：hit_count 累加、last_hit_at 更新；不影响任何打分字段。"""
    MemoryStore(db)
    ids = _seed(db, ['第一条知识', '第二条知识'])

    touch_knowledge(db, [ids[0], ids[1], ids[0]], now=_NOW)
    touch_knowledge(db, [ids[0]], now=_NOW + 1000)

    rows = {
        r[0]: (r[1], r[2])
        for r in db.execute('SELECT id, hit_count, last_hit_at FROM knowledge')
    }
    assert rows[ids[0]] == (2, _NOW + 1000)
    assert rows[ids[1]] == (1, _NOW), '同一次调用里的重复 id 只计一次'

    before = db.execute('SELECT COUNT(*) FROM knowledge').fetchone()[0]
    touch_knowledge(db, [], now=_NOW)
    touch_knowledge(db, [99999], now=_NOW)
    assert db.execute('SELECT COUNT(*) FROM knowledge').fetchone()[0] == before


def test_公告检索按通道和完整版本隔离(db: sqlite3.Connection, monkeypatch) -> None:
    """即使向量完全相同，另一通道、旧版本及非公开知识也不能混入结果。"""
    ids = _seed(db, [
        'YueLiBot 0.3.2-dev.9 版本（dev 分支开发版）的更新：测试一',
        'YueLiBot 0.3.2-dev.10 版本（dev 分支开发版）的更新：测试二',
        'YueLiBot 0.3.2 版本【正式版】的更新：正式发布',
        'YueLiBot 0.3.2-dev.10 版本的更新：非公开内容',
    ])
    vector = _vec(1.0, 0.0, 0.0, 0.0)
    for kid, source in zip(ids, ('dev_release_notes', 'dev_release_notes', 'release_notes', 'fact_extract')):
        db.execute('UPDATE knowledge SET source = ? WHERE id = ?', (source, kid))
        store_knowledge_vector_pair(db, kid, vector)
    db.commit()
    for public in (False, True):
        hits = search_knowledge(db, '正式版和 dev 版更新', 10, query_embedding=vector, public_only=public)
        assert not set(ids[:3]).intersection(hit.id for hit in hits)
    monkeypatch.setattr(knowledge, 'release_access', lambda: True)
    for query, expected in (
        ('最新 dev 更新', {ids[1]}),
        ('0.3.2-dev.9 更新', {ids[0]}),
        ('0.3.2 更新', {ids[2]}),
        ('正式版和 dev 版更新有什么区别', set(ids[:3])),
    ):
        for embedding in (None, vector):
            hits = search_knowledge(db, query, 10, public_only=True, query_embedding=embedding)
            assert {hit.id for hit in hits} == expected, query


def test_双通道对比检索在条数受限时保留正式版与开发版各自名额(
    db: sqlite3.Connection, monkeypatch,
) -> None:
    """开发版相关度全部高于正式版时，limit=5 的对比检索仍须同时包含两个版本并排除无关旧版。"""
    old_stable = _seed(db, ['YueLiBot 0.1.5 版本（2026-10-12 发布）的更新：旧版视频理解'])
    stable_031 = _seed(db, [
        f'YueLiBot 0.3.1 版本（2026-12-16 发布）的更新：正式版功能 {index}'
        for index in range(1, 5)
    ])
    dev_032 = _seed(db, [
        f'YueLiBot 0.3.2-dev.1 版本（dev 分支开发版，2026-12-23）的更新：开发版功能区别 {index}'
        for index in range(1, 7)
    ])
    high_vec = _vec(1.0, 0.0, 0.0, 0.0)
    mid_vec = _vec(0.75, 0.66, 0.0, 0.0)
    for kid in (*old_stable, *stable_031):
        db.execute("UPDATE knowledge SET source = 'release_notes' WHERE id = ?", (kid,))
        store_knowledge_vector_pair(db, kid, mid_vec)
    for kid in dev_032:
        db.execute("UPDATE knowledge SET source = 'dev_release_notes' WHERE id = ?", (kid,))
        store_knowledge_vector_pair(db, kid, high_vec)
    db.commit()

    monkeypatch.setattr(knowledge, 'release_access', lambda: True)
    hits = search_knowledge(
        db,
        '月璃，0.3.1 正式版和 0.3.2-dev.1 开发版有哪些区别？',
        5,
        query_embedding=high_vec,
        public_only=True,
    )
    hit_ids = {hit.id for hit in hits}
    assert len(hits) == 5
    assert not hit_ids.intersection(old_stable), '指定对比版本号时不应混入 0.1.5 旧版'
    assert len(hit_ids.intersection(stable_031)) >= 2, '正式版至少获得保底名额'
    assert len(hit_ids.intersection(dev_032)) >= 2, '开发版至少获得保底名额'
