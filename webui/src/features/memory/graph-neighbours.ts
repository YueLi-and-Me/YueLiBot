/** 从当前已加载的边建立双向索引。详情、关联视图和起点选择使用同一范围。 */
import type { MemoryEdge, MemoryNode } from '../../hooks/use-memory-graph'

export interface Neighbour {
  node: MemoryNode
  edge: MemoryEdge
}

export function indexGraph(nodes: MemoryNode[], edges: MemoryEdge[]) {
  const byId = new Map(nodes.map((node) => [node.id, node]))
  const adjacent = new Map<number, Neighbour[]>()
  for (const node of nodes) adjacent.set(node.id, [])
  for (const edge of edges) {
    const source = byId.get(edge.source)
    const target = byId.get(edge.target)
    if (!source || !target || source.id === target.id) continue
    adjacent.get(source.id)?.push({ node: target, edge })
    adjacent.get(target.id)?.push({ node: source, edge })
  }
  for (const links of adjacent.values()) {
    links.sort(
      (a, b) =>
        Number(b.edge.active) - Number(a.edge.active) ||
        b.edge.retention - a.edge.retention ||
        a.node.id - b.node.id,
    )
  }
  const ranked = [...nodes].sort(
    (a, b) =>
      Number(b.alive) - Number(a.alive) ||
      (adjacent.get(b.id)?.length ?? 0) - (adjacent.get(a.id)?.length ?? 0) ||
      b.updatedAt - a.updatedAt ||
      a.id - b.id,
  )
  return { byId, adjacent, ranked }
}
