import { describe, expect, it } from 'vitest'

import { indexGraph } from '../webui/src/features/memory/graph-neighbours'
import { overviewEdges, placeStars } from '../webui/src/features/memory/star-layout'
import type { MemoryEdge, MemoryNode } from '../webui/src/hooks/use-memory-graph'

const nodes: MemoryNode[] = Array.from({ length: 1000 }, (_, i) => ({
  id: i + 1,
  kind: 'episode',
  refId: i + 1,
  text: '星图',
  label: '',
  personId: null,
  retention: 1,
  degree: 0,
  hits: null,
  alive: true,
  updatedAt: 0,
}))

function edge(source: number, target: number, retention = 1): MemoryEdge {
  return {
    id: source * 1000 + target,
    source,
    target,
    retention,
    strength: 1,
    active: retention > 0.1,
    updatedAt: 0,
  }
}

describe('记忆星图', () => {
  it('大图保留孤立节点，相同数据能复现位置，初始星点彼此错开', () => {
    const edges = nodes.slice(1, 800).map((node) => edge(1, node.id))
    const positions = placeStars(nodes, edges)
    expect(positions).toEqual(placeStars(nodes, edges))
    expect(new Set(positions.map((p) => p.id))).toEqual(new Set(nodes.map((n) => n.id)))
    expect(
      positions.every((p, i) =>
        positions.slice(0, i).every((q) => (p.x - q.x) ** 2 + (p.y - q.y) ** 2 >= 32 ** 2),
      ),
    ).toBe(true)
  })
  it('按双向直接关联计数，冻结关联排在有效关联后，忽略缺失端点', () => {
    const { ranked, adjacent } = indexGraph(nodes.slice(0, 4), [
      edge(3, 2, 0.04),
      edge(2, 1, 0.9),
      edge(2, 4, 0.5),
      edge(2, 5),
    ])
    expect(ranked[0]?.id).toBe(2)
    expect(adjacent.get(2)?.map((link) => link.node.id)).toEqual([1, 4, 3])
    expect(adjacent.get(3)?.[0]?.node.id).toBe(2)
  })
  it('精简只隐藏真实连线，且不让有邻居的节点失去所有连线', () => {
    const sample = nodes.slice(0, 25)
    const edges = sample.flatMap((a, i) => sample.slice(i + 1).map((b) => edge(a.id, b.id)))
    const points = placeStars(sample, edges)
    const ids = overviewEdges(edges, new Map(points.map((p) => [p.id, p])))
    const drawn = edges.filter((link) => ids.has(link.id))
    expect(drawn).toHaveLength(ids.size)
    expect(ids.size).toBeLessThanOrEqual(2 * sample.length)
    expect(new Set(drawn.flatMap((e) => [e.source, e.target])).size).toBe(sample.length)
  })
})
