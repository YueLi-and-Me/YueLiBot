/** 大图按直接关联分组排布，避免全量粒子反复做两两斥力计算。 */
import type { MemoryEdge, MemoryNode } from '../../hooks/use-memory-graph'
import type { Particle } from './force-layout'
import { indexGraph } from './graph-neighbours'

const ANGLE = Math.PI * (3 - Math.sqrt(5))

/**
 * 从连接较多的节点向外遍历，优先把有效且留存度高的邻居放在同一片区域。
 * 组内和组间分别用黄金角布点。固定角度扰动让重新打开时仍能找到同一条记忆。
 * 分组只决定坐标，所有连线始终取自原始数据。
 */
export function placeStars(nodes: MemoryNode[], edges: MemoryEdge[]): Particle[] {
  const { ranked, adjacent } = indexGraph(nodes, edges)
  const queued = new Set<number>()
  const order: number[] = []
  for (const start of ranked) {
    if (queued.has(start.id)) continue
    let head = order.length
    queued.add(start.id)
    order.push(start.id)
    while (head < order.length) {
      const id = order[head++]!
      for (const { node } of adjacent.get(id)!) {
        if (queued.has(node.id)) continue
        queued.add(node.id)
        order.push(node.id)
      }
    }
  }
  const size = Math.ceil(Math.sqrt(nodes.length) * 1.25)
  const points: Particle[] = []
  for (const [i, id] of order.entries()) {
    const group = Math.floor(i / size)
    const angle = group * ANGLE + 0.68
    const distance = Math.sqrt(group * size) * 44
    const slot = i % size
    const theta = slot * ANGLE + group * 1.5 + 0.13 * Math.sin(id * 13)
    const radius = Math.sqrt(slot) * (36 + 8 * Math.cos(i * 47))
    const x = (distance * Math.cos(angle) + radius * Math.cos(theta)) * 1.17
    const y = distance * Math.sin(angle) + radius * Math.sin(theta)
    const point = { id, x, y, vx: 0, vy: 0, fixed: false }
    // 相邻区域的外缘可能重合，沿螺旋在原坐标附近寻找能单独点选的空位。
    for (let attempt = 1; points.some((p) => (p.x - point.x) ** 2 + (p.y - point.y) ** 2 < 32 ** 2); attempt++) {
      const offset = 14 * Math.sqrt(attempt)
      point.x = x + offset * Math.cos(attempt * ANGLE)
      point.y = y + offset * Math.sin(attempt * ANGLE)
    }
    points.push(point)
  }
  return points
}

/** 每个节点优先保留两条短而强的连线。聚焦时补回该节点被省略的所有连线。 */
export function overviewEdges(edges: MemoryEdge[], positions: Map<number, Particle>): Set<number> {
  const best = new Map<number, { id: number; score: number }[]>()
  for (const edge of edges) {
    const a = positions.get(edge.source)
    const b = positions.get(edge.target)
    if (!a || !b) continue
    const distance = Math.hypot(a.x - b.x, a.y - b.y)
    const score = Number(edge.active) + (0.2 + edge.retention) / (1 + distance / 80)
    for (const id of [a.id, b.id]) {
      const links = best.get(id) ?? []
      links.push({ id: edge.id, score })
      links.sort((a, b) => b.score - a.score)
      if (links.length > 2) links.pop()
      best.set(id, links)
    }
  }
  return new Set([...best.values()].flatMap((links) => links.map((link) => link.id)))
}
