/**
 * 联想网络星图。颜色区分记忆类型，大小表示直接关联数，亮度表示留存度。
 * 小图用力导向布局，大图按关联分组。线宽表示存量强度，透明度表示衰减后的实际强度。
 */
import { Maximize, Minus, Plus } from 'lucide-react'
import { useCallback, useEffect, useMemo, useReducer, useRef, useState } from 'react'

import type { MemoryEdge, MemoryKind, MemoryNode } from '@/hooks/use-memory-graph'

import {
  DRAG_TICKS,
  RELAX_TICKS,
  SETTLE_TICKS,
  fitViewBox,
  seedParticles,
  settleLayout,
  stepLayout,
  type Particle,
  type Spring,
  type ViewBox,
} from './force-layout'

import { overviewEdges, placeStars } from './star-layout'

/** 深色画布与侧栏共用同一套记忆类型色。 */
export const KIND_COLOR: Record<MemoryKind, string> = {
  fact: '#ffbd75',
  episode: '#66cfff',
  knowledge: '#bc9aff',
}

/** 三层记忆的中文名，图例与详情面板共用。 */
export const KIND_LABEL: Record<MemoryKind, string> = {
  fact: '事实',
  episode: '情节',
  knowledge: '知识',
}

/** 节点标签的字符数上限，超出以省略号截断。 */
const LABEL_MAX_CHARS = 8
const FORCE_LIMIT = 90
/** 视口留白（像素），需容纳最大节点半径与标签高度。 */
const VIEW_PADDING = 96
/** 缩放的上下限，相对自动适配后的视口。 */
const ZOOM_MIN = 0.35
const ZOOM_MAX = 4
/** 一次滚轮的缩放步进比例。 */
const ZOOM_STEP = 1.14
/** 按下到松开之间超过这个像素位移就算拖拽，不再触发选中。 */
const CLICK_SLOP = 4

interface AssociationGraphProps {
  nodes: MemoryNode[]
  edges: MemoryEdge[]
  /** 大图默认精简连线，聚焦节点时显示它的所有直接关联。 */
  simplify: boolean
  showLabels: boolean
  /** 当前选中的节点 ID；`null` 表示未选中。 */
  selectedId: number | null
  /** 点击节点的回调。 */
  onSelect: (node: MemoryNode) => void
  /** 扩散预览命中的节点 ID 集合，会在图上高亮为「顺带想起」。 */
  spreadIds: ReadonlySet<number>
  /** 扩散预览的种子节点 ID。 */
  seedId: number | null
}

/**
 * 把正文截成节点标签。
 *
 * @param text 记忆正文。
 * @returns 截断后的短标签。
 */
function shortLabel(text: string): string {
  const clean = text.replace(/\s+/g, ' ').trim()
  return clean.length > LABEL_MAX_CHARS ? `${clean.slice(0, LABEL_MAX_CHARS)}…` : clean
}

/**
 * 按度数算节点半径。
 *
 * @param degree 连接的边数。
 * @returns 半径（视口单位）。
 * @remarks 用平方根而不是线性：度数分布长尾，线性会让一个枢纽节点把其余全部
 * 压成看不见的小点。
 */
function nodeRadius(degree: number): number {
  return Math.min(6.4, 1.65 + 0.61 * Math.sqrt(degree))
}

/** 背景星尘与交互节点分层，拖拽时无需重绘。 */
const STAR_FIELD = (
  <svg className="pointer-events-none absolute inset-0 h-full w-full" aria-hidden="true">
    <defs>
      <pattern id="sky-dust" width="439" height="379" patternUnits="userSpaceOnUse">
        {Array.from({ length: 230 }, (_, i) => (
          <circle
            key={i}
            cx={(i * 171.7 + i * i * 3.21) % 439}
            cy={(i * i * 14.3 + 31.1 * i) % 379}
            r={i % 23 === 0 ? 1 : 0.52}
            fill="#b6d9ff"
            opacity={0.17 + (i % 9) * 0.045}
          />
        ))}
      </pattern>
    </defs>
    <rect width="100%" height="100%" fill="url(#sky-dust)" />
  </svg>
)

/**
 * 渲染联想网络图。
 *
 * @param props 见 {@link AssociationGraphProps}。
 * @returns 铺满容器的 SVG 图元素。
 */
export function AssociationGraph({
  nodes,
  edges,
  selectedId,
  simplify,
  showLabels,
  onSelect,
  spreadIds,
  seedId,
}: AssociationGraphProps) {
  const svgRef = useRef<SVGSVGElement | null>(null)
  const particlesRef = useRef<Particle[]>([])
  const springsRef = useRef<Spring[]>([])
  /** 跨数据刷新保留的坐标：切换「包含已冻结的边」时图不该整个跳一次。 */
  const positionsRef = useRef(new Map<number, { x: number; y: number }>())
  const rafRef = useRef(0)
  const dragRef = useRef<{ id: number; moved: number; x: number; y: number } | null>(null)
  const panRef = useRef<{ x: number; y: number; viewX: number; viewY: number } | null>(null)
  const [, repaint] = useReducer((count: number) => count + 1, 0)
  const [viewBox, setViewBox] = useState<ViewBox>({ x: -200, y: -150, width: 400, height: 300 })
  /** 自动适配得到的基准视口，缩放与平移都相对它计算。 */
  const baseRef = useRef<ViewBox>(viewBox)
  // SVG 默认等比居中。指针、拖拽与缩放都必须使用实际比例，不能按容器的宽高分别换算。
  const [viewport, setViewport] = useState({ width: 0, height: 0 })
  useEffect(() => {
    const svg = svgRef.current
    if (!svg) return
    const observer = new ResizeObserver(([entry]) => {
      if (entry) setViewport({ width: entry.contentRect.width, height: entry.contentRect.height })
    })
    observer.observe(svg)
    return () => observer.disconnect()
  }, [])
  const scale = Math.min(viewport.width / viewBox.width, viewport.height / viewBox.height)
  const unit = scale > 0 ? 1 / scale : 1
  const zoom = baseRef.current.width / viewBox.width
  const dense = nodes.length > FORCE_LIMIT
  const [overview, setOverview] = useState(() => new Set<number>())
  const [hoverId, setHoverId] = useState<number | null>(null)

  const nodeById = useMemo(() => {
    const map = new Map<number, MemoryNode>()
    for (const node of nodes) map.set(node.id, node)
    return map
  }, [nodes])

  /** 与选中/悬停节点直接相连的节点，聚焦时其余节点淡出。 */
  const neighbours = useMemo(() => {
    const focus = hoverId ?? selectedId
    if (focus === null) return null
    const set = new Set<number>([focus])
    for (const edge of edges) {
      if (edge.source === focus) set.add(edge.target)
      if (edge.target === focus) set.add(edge.source)
    }
    return set
  }, [edges, hoverId, selectedId])

  // 数据变化时重建粒子并同步收敛。同步跑完再渲染，用户看到的是已经成形的图，
  // 而不是一团从原点炸开的动画。
  useEffect(() => {
    const seeded = dense ? placeStars(nodes, edges) : seedParticles(nodes.map((node) => node.id))
    for (const particle of seeded) {
      const remembered = positionsRef.current.get(particle.id)
      if (remembered) {
        particle.x = remembered.x
        particle.y = remembered.y
      }
    }
    particlesRef.current = seeded
    springsRef.current = edges.map((edge) => ({
      source: edge.source,
      target: edge.target,
      // 用衰减之后的实际强度而非存量强度：久未被一起点亮的两条记忆理应离得更远。
      strength: edge.retention,
    }))
    if (!dense) settleLayout(seeded, springsRef.current, SETTLE_TICKS)
    setOverview(overviewEdges(edges, new Map(seeded.map((point) => [point.id, point]))))
    for (const particle of seeded) {
      positionsRef.current.set(particle.id, { x: particle.x, y: particle.y })
    }
    const fitted = fitViewBox(seeded, VIEW_PADDING)
    baseRef.current = fitted
    setViewBox(fitted)
    repaint()
  }, [nodes, edges, dense])

  useEffect(() => () => cancelAnimationFrame(rafRef.current), [])

  /**
   * 把浏览器坐标换算到视口坐标。
   *
   * @param clientX 浏览器 X。
   * @param clientY 浏览器 Y。
   * @returns 视口坐标；SVG 尚未挂载时返回原点。
   */
  const toViewPoint = useCallback((clientX: number, clientY: number) => {
    const svg = svgRef.current
    if (!svg) return { x: 0, y: 0 }
    const matrix = svg.getScreenCTM()
    if (!matrix) return { x: 0, y: 0 }
    return new DOMPoint(clientX, clientY).matrixTransform(matrix.inverse())
  }, [])

  /**
   * 以指针位置为锚点缩放视口。
   *
   * @remarks 非被动监听器，需要 `preventDefault` 阻止页面跟着滚动；React 的
   * onWheel 在根节点上注册为被动监听，在其中调用 preventDefault 无效并告警，
   * 因此这里直接向元素注册。
   */
  useEffect(() => {
    const svg = svgRef.current
    if (!svg) return
    const onWheel = (event: WheelEvent) => {
      event.preventDefault()
      const rect = svg.getBoundingClientRect()
      const ratio = event.deltaY > 0 ? ZOOM_STEP : 1 / ZOOM_STEP
      setViewBox((current) => {
        const base = baseRef.current
        const nextWidth = current.width * ratio
        // 以基准视口为参照夹住缩放级别，避免无限放大后再也找不回原图。
        const level = base.width / nextWidth
        if (level < ZOOM_MIN || level > ZOOM_MAX) return current
        const nextHeight = current.height * ratio
        const ratioToScreen = Math.min(rect.width / current.width, rect.height / current.height)
        const px = 0.5 + (event.clientX - rect.left - rect.width / 2) / (current.width * ratioToScreen)
        const py = 0.5 + (event.clientY - rect.top - rect.height / 2) / (current.height * ratioToScreen)
        return {
          x: current.x + (current.width - nextWidth) * px,
          y: current.y + (current.height - nextHeight) * py,
          width: nextWidth,
          height: nextHeight,
        }
      })
    }
    svg.addEventListener('wheel', onWheel, { passive: false })
    return () => svg.removeEventListener('wheel', onWheel)
  }, [])

  /** 拖拽期间每帧补跑几步迭代，让邻居跟着被拖的节点移动。 */
  const runDragFrame = useCallback(() => {
    if (particlesRef.current.length <= FORCE_LIMIT)
      stepLayoutTimes(particlesRef.current, springsRef.current, DRAG_TICKS)
    repaint()
    rafRef.current = requestAnimationFrame(runDragFrame)
  }, [])

  const onNodePointerDown = useCallback((event: React.PointerEvent, id: number) => {
    // 不做 setPointerCapture：拖拽的移动与松手都监听在 svg 上，指针离开画布时
    // onPointerLeave 会收尾。捕获只在「拖到画布之外还要继续」时才有意义，而那
    // 时节点已经跑出视口，继续跟随并没有价值。
    event.stopPropagation()
    const particle = particlesRef.current.find((item) => item.id === id)
    if (!particle) return
    particle.fixed = true
    dragRef.current = { id, moved: 0, x: event.clientX, y: event.clientY }
    cancelAnimationFrame(rafRef.current)
  }, [])

  const onPointerMove = useCallback(
    (event: React.PointerEvent) => {
      const drag = dragRef.current
      if (drag) {
        const point = toViewPoint(event.clientX, event.clientY)
        const particle = particlesRef.current.find((item) => item.id === drag.id)
        if (particle) {
          drag.moved = Math.max(drag.moved, Math.hypot(event.clientX - drag.x, event.clientY - drag.y))
          if (drag.moved <= CLICK_SLOP) return
          if (!rafRef.current) rafRef.current = requestAnimationFrame(runDragFrame)
          particle.x = point.x
          particle.y = point.y
        }
        return
      }
      const pan = panRef.current
      if (pan) {
        const svg = svgRef.current
        if (!svg) return
        const rect = svg.getBoundingClientRect()
        const ratioToScreen = Math.min(rect.width / viewBox.width, rect.height / viewBox.height)
        const dx = (event.clientX - pan.x) / ratioToScreen
        const dy = (event.clientY - pan.y) / ratioToScreen
        setViewBox((current) => ({ ...current, x: pan.viewX - dx, y: pan.viewY - dy }))
      }
    },
    [toViewPoint, viewBox.width, viewBox.height, runDragFrame],
  )

  const onPointerUp = useCallback(
    (cancelled = false) => {
      const drag = dragRef.current
      panRef.current = null
      if (!drag) return
      dragRef.current = null
      cancelAnimationFrame(rafRef.current)
      rafRef.current = 0
      const particle = particlesRef.current.find((item) => item.id === drag.id)
      if (particle) particle.fixed = false
      // 松手后回稳一小段，把拖拽期间的形变收敛掉；温度取一个低值，避免整张图重排。
      if (drag.moved > CLICK_SLOP && particlesRef.current.length <= FORCE_LIMIT)
        settleLayout(particlesRef.current, springsRef.current, RELAX_TICKS, 0.45)
      for (const item of particlesRef.current) {
        positionsRef.current.set(item.id, { x: item.x, y: item.y })
      }
      repaint()
      // 位移没超过阈值就当成一次点击：拖拽和选中共用同一个按下动作。
      if (!cancelled && drag.moved <= CLICK_SLOP) {
        const node = nodeById.get(drag.id)
        if (node) onSelect(node)
      }
    },
    [nodeById, onSelect],
  )

  const onBackgroundPointerDown = useCallback(
    (event: React.PointerEvent) => {
      panRef.current = {
        x: event.clientX,
        y: event.clientY,
        viewX: viewBox.x,
        viewY: viewBox.y,
      }
    },
    [viewBox.x, viewBox.y],
  )

  /** 恢复到自动适配的视口。 */
  const resetView = useCallback(() => {
    const fitted = fitViewBox(particlesRef.current, VIEW_PADDING)
    baseRef.current = fitted
    setViewBox(fitted)
  }, [])

  // 从右侧索引选中视口外的节点时保留缩放级别，只移动取景位置。
  useEffect(() => {
    const point = particlesRef.current.find((p) => p.id === selectedId)
    if (!point) return
    setViewBox((box) => {
      if (point.x >= box.x && point.x <= box.x + box.width && point.y >= box.y && point.y <= box.y + box.height)
        return box
      return { ...box, x: point.x - box.width / 2, y: point.y - box.height / 2 }
    })
  }, [selectedId])

  const zoomBy = (ratio: number) => {
    setViewBox((box) => {
      const level = baseRef.current.width / (box.width * ratio)
      if (level < ZOOM_MIN || level > ZOOM_MAX) return box
      return {
        x: box.x + (box.width * (1 - ratio)) / 2,
        y: box.y + (box.height * (1 - ratio)) / 2,
        width: box.width * ratio,
        height: box.height * ratio,
      }
    })
  }

  // 每次渲染重建一次坐标索引：粒子数组是原地迭代的，缓存住引用就读不到新坐标，
  // 而节点上限只有 1000，重建一个 Map 的代价远低于一次误判的缓存。
  const positionOf = new Map<number, Particle>()
  for (const particle of particlesRef.current) positionOf.set(particle.id, particle)
  const focus = hoverId ?? selectedId
  const isDirect = (edge: MemoryEdge) => edge.source === focus || edge.target === focus
  const visibleEdges = simplify ? edges.filter((edge) => overview.has(edge.id) || isDirect(edge)) : edges
  const size =
    Math.min(
      1.5,
      Math.max(0.55, Math.sqrt((viewport.width * viewport.height) / Math.max(1, nodes.length) / 1600)),
    ) *
    zoom ** 0.35
  const radiusOf = (node: MemoryNode) =>
    unit * (node.id === focus || node.id === selectedId ? 6.5 : nodeRadius(node.degree) * size)

  // 标签按屏幕像素留白，优先展示焦点、直接邻居和连接较多的节点。
  const labels: React.ReactNode[] = []
  if (showLabels && scale > 0) {
    const seen = new Set<string>()
    const boxes: { x: number; y: number; w: number }[] = []
    const priority = (node: MemoryNode) =>
      node.id === focus ? Infinity : node.id === selectedId ? 1e6 : node.degree
    const candidates = nodes.filter((node) => !neighbours || neighbours.has(node.id) || node.id === selectedId)
    const limit =
      nodes.length <= 18 ? 18 : Math.max(3, Math.round(((viewport.width * viewport.height) / 80000) * zoom))
    for (const node of candidates.sort((a, b) => priority(b) - priority(a))) {
      if (labels.length >= limit) break
      const p = positionOf.get(node.id)
      const text = shortLabel(node.text)
      if (!p || !text || seen.has(text)) continue
      const x = (p.x - viewBox.x - viewBox.width / 2) * scale + viewport.width / 2
      const y = (p.y - viewBox.y - viewBox.height / 2) * scale + viewport.height / 2
      const w = text.length * 12 + 8
      const important = node.id === focus || node.id === selectedId
      const gap = important ? 27 : radiusOf(node) * scale + 11
      const cx = Math.max(w / 2 + 5, Math.min(viewport.width - w / 2 - 5, x))
      if (x < 0 || x > viewport.width || y < 0 || y > viewport.height) continue
      const outward = y < viewport.height / 2 ? -gap : gap
      const dy = [outward, -outward].find((offset) => {
        const cy = y + offset
        if (
          cy < 15 ||
          cy > viewport.height - 15 ||
          (cy > viewport.height - 58 && cx + w / 2 > viewport.width - 174)
        )
          return false
        if (
          boxes.some(
            (box) => Math.abs(box.x - cx) < (w + box.w) / 2 + 10 && Math.abs(box.y - cy) < (dense ? 56 : 22),
          )
        )
          return false
        if (important) return true
        return !particlesRef.current.some(
          (q) =>
            q.id !== node.id &&
            Math.abs((q.x - p.x) * scale + x - cx) < w / 2 &&
            Math.abs((q.y - p.y) * scale - offset) < 11,
        )
      })
      if (dy === undefined) continue
      boxes.push({ x: cx, y: y + dy, w })
      seen.add(text)
      labels.push(
        <text
          key={node.id}
          x={p.x + (cx - x) * unit}
          y={p.y + (dy + 4) * unit}
          fill={important ? '#fff' : '#d0e1fc'}
        >
          {text}
        </text>,
      )
    }
  }
  return (
    <div
      className="relative h-full w-full overflow-hidden"
      style={{
        background:
          'radial-gradient(ellipse at 26% 33%,#13335a88,transparent 55%),radial-gradient(ellipse at 75% 70%,#32235b88,transparent 55%),linear-gradient(155deg,#050d1e,#0b1731 55%,#060b1c)',
      }}
    >
      {STAR_FIELD}
      <svg
        ref={svgRef}
        viewBox={`${viewBox.x} ${viewBox.y} ${viewBox.width} ${viewBox.height}`}
        className="relative h-full w-full cursor-grab touch-none select-none active:cursor-grabbing"
        onPointerDown={onBackgroundPointerDown}
        onPointerMove={onPointerMove}
        onPointerUp={() => onPointerUp()}
        onPointerLeave={() => {
          onPointerUp(true)
          setHoverId(null)
        }}
        onPointerCancel={() => {
          onPointerUp(true)
          setHoverId(null)
        }}
        role="img"
        aria-label={`联想网络：${nodes.length} 个节点，${edges.length} 条关联`}
      >
        <defs>
          {Object.entries(KIND_COLOR).map(([kind, color]) => (
            <radialGradient key={kind} id={`halo-${kind}`}>
              <stop stopColor={color} stopOpacity=".94" />
              <stop offset=".22" stopColor={color} stopOpacity=".38" />
              <stop offset=".52" stopColor={color} stopOpacity=".095" />
              <stop offset="1" stopColor={color} stopOpacity="0" />
            </radialGradient>
          ))}
        </defs>
        <g pointerEvents="none">
          {visibleEdges.map((edge) => {
            const a = positionOf.get(edge.source)
            const b = positionOf.get(edge.target)
            if (!a || !b) return null
            const direct = isDirect(edge)
            const distance = Math.hypot(a.x - b.x, a.y - b.y) * scale
            const fade = direct ? 1 : focus !== null ? 0.18 : dense ? Math.min(1, 112 / Math.max(1, distance)) : 1
            return (
              <line
                key={edge.id}
                x1={a.x}
                y1={a.y}
                x2={b.x}
                y2={b.y}
                stroke={direct ? '#a3e6ff' : '#9fc7ff'}
                // 冻结的边画成虚线，它们不再参与扩散。
                strokeDasharray={edge.active ? undefined : '4 5'}
                vectorEffect="non-scaling-stroke"
                strokeWidth={(direct ? 0.8 : 0.45) + 0.6 * edge.strength}
                strokeOpacity={fade * ((direct ? 0.38 : 0.24) + 0.39 * edge.retention)}
              />
            )
          })}
        </g>
        {nodes.map((node) => {
          const p = positionOf.get(node.id)
          if (!p) return null
          const r = radiusOf(node)
          const selected = selectedId === node.id
          const lit = selected || focus === node.id
          const seed = seedId === node.id
          const hit = spreadIds.has(node.id)
          const color = KIND_COLOR[node.kind]
          const dim = neighbours && !neighbours.has(node.id) && !hit && !seed && !selected
          const opacity = node.alive ? 0.45 + 0.55 * node.retention : 0.25
          return (
            <g
              key={node.id}
              transform={`translate(${p.x} ${p.y})`}
              className="cursor-pointer"
              onPointerDown={(event) => onNodePointerDown(event, node.id)}
              onPointerEnter={(event) => {
                if (event.pointerType !== 'touch' && !dragRef.current && !panRef.current) setHoverId(node.id)
              }}
              onPointerLeave={() => setHoverId(null)}
              opacity={dim ? 0.24 : opacity}
            >
              <title>{`${KIND_LABEL[node.kind]} #${node.refId}｜${node.text}`}</title>
              <circle r={Math.max(8 * unit, r + unit * 3)} fill="transparent" />
              <g pointerEvents="none">
                <circle r={r * (lit ? 6 : 4.3)} fill={`url(#halo-${node.kind})`} />
                {(lit || node.degree >= 14 || (dense && node.id % 17 === 0)) && (
                  <path
                    d="M0 -3.5 L.23 -.23 2.7 0 .23 .23 0 3.5 -.23 .23 -2.7 0 -.23 -.23Z"
                    transform={`scale(${r})`}
                    fill={color}
                    opacity={lit ? 1 : 0.8}
                  />
                )}
                <circle r={r} fill={color} />
                <circle r={r * 0.54} fill="#fff" opacity={lit ? 1 : 0.9} />
                {lit && <circle r={r + unit * 7} fill="none" stroke={color} strokeWidth={unit * 1.3} />}
                {/* 种子与扩散命中分别用实线和虚线外环标出。 */}
                {(seed || hit) && (
                  <circle
                    r={r + unit * (seed ? 12 : 5)}
                    fill="none"
                    stroke={seed ? 'white' : color}
                    strokeWidth={unit * 1.5}
                    strokeDasharray={seed ? undefined : `${unit * 3} ${unit * 2}`}
                  />
                )}
              </g>
            </g>
          )
        })}
        <g
          pointerEvents="none"
          textAnchor="middle"
          fontSize={12 * unit}
          style={{ paintOrder: 'stroke' }}
          stroke="#09162d"
          strokeWidth={4 * unit}
          strokeLinejoin="round"
        >
          {labels}
        </g>
      </svg>
      <div className="absolute right-3 bottom-3 flex items-center gap-1 rounded-xl border border-white/15 bg-[#0c182d]/90 p-1 text-blue-100 shadow-lg backdrop-blur [&_button]:grid [&_button]:size-8 [&_button]:cursor-pointer [&_button]:place-items-center [&_button]:rounded-lg [&_button:hover]:bg-white/10">
        <button type="button" title="缩小" aria-label="缩小" onClick={() => zoomBy(1.25)}>
          <Minus size={15} />
        </button>
        <span className="w-10 text-center text-xs tabular-nums">{Math.round(zoom * 100)}%</span>
        <button type="button" title="放大" aria-label="放大" onClick={() => zoomBy(0.8)}>
          <Plus size={15} />
        </button>
        <div className="h-4 w-px bg-white/20" />
        <button type="button" title="复位视图" aria-label="复位视图" onClick={resetView}>
          <Maximize size={15} />
        </button>
      </div>
    </div>
  )
}

/**
 * 连续推进若干步布局迭代。
 *
 * @param particles 粒子数组，原地修改。
 * @param springs 边列表。
 * @param times 迭代次数。
 * @remarks 拖拽期间用固定的低温推进，不做温度衰减：拖拽是持续输入，温度衰减
 * 会让拖到后面邻居逐渐不再跟随。
 */
function stepLayoutTimes(particles: Particle[], springs: readonly Spring[], times: number): void {
  for (let i = 0; i < times; i += 1) stepLayout(particles, springs, 0.6)
}
