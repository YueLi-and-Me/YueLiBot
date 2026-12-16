/**
 * 记忆联想网络页：把「哪些记忆总是一起被想起」画出来。
 *
 * 三层记忆（事实 / 情节 / 知识）本身在别的页面已经能逐条看，唯独把它们连起来
 * 的那张边一直只存在于库里。本页负责两件在别处看不到的事：
 *
 * 1. 网络的当前形状——谁是枢纽、哪些记忆抱成一团、哪些边正在被遗忘；
 * 2. 扩散的实际结果——选中一条记忆，跑一次真实的扩散，看她会顺带想起什么。
 *
 * 扩散预览调用的是运行时同一份实现（`/api/memory/spread`），不是另写一套近似，
 * 因此看到的就是她真会想起的东西。数据来自 `@/hooks/use-memory-graph`，图形
 * 渲染在 `./AssociationGraph`。
 */
import { ArrowLeft, RefreshCw, Sparkles } from 'lucide-react'
import { useMemo, useState } from 'react'
import { Link } from 'react-router'

import { PageFrame } from '@/components/layout/PageFrame'
import { ListSearch, Pane, PaneHeader, PaneTitle, Panes, ScrollArea, Toolbar } from '@/components/layout/panes'
import { Button, Chip, Empty, ErrorText, Loading, SegmentedTabs, Toggle } from '@/components/ui'
import { useMemoryGraph, useSpreadPreview, type MemoryKind, type MemoryNode } from '@/hooks/use-memory-graph'
import { dateTime } from '@/lib/format'

import { AssociationGraph, KIND_COLOR, KIND_LABEL } from './AssociationGraph'
import { indexGraph } from './graph-neighbours'

/** 图例条目：三层记忆各一条。 */
const LEGEND_KINDS: MemoryKind[] = ['fact', 'episode', 'knowledge']

/** 三层记忆在图例上的一句话解释。 */
const KIND_HINT: Record<MemoryKind, string> = {
  fact: '人物信息和偏好',
  episode: '过往对话片段',
  knowledge: '与具体某个人无关的概念与常识',
}

/**
 * 渲染一个圆点色块。
 *
 * @param props.kind 记忆所在层。
 * @returns 与图上节点同色的小圆点。
 */
function KindDot({ kind }: { kind: MemoryKind }) {
  return (
    <span
      className="inline-block size-2.5 flex-none rounded-full"
      style={{
        background: KIND_COLOR[kind],
        boxShadow: `0 0 0 1px color-mix(in srgb, ${KIND_COLOR[kind]}, #263758 26%)`,
      }}
      aria-hidden="true"
    />
  )
}

/**
 * 渲染图例与读图说明。
 *
 * @returns 未选中节点时展示在右栏的说明卡片内容。
 */
function GraphLegend() {
  return (
    <div className="flex flex-col gap-4">
      <ul className="flex flex-col gap-2">
        {LEGEND_KINDS.map((kind) => (
          <li key={kind} className="flex items-baseline gap-2 text-[13px]">
            <KindDot kind={kind} />
            <span className="font-medium">{KIND_LABEL[kind]}</span>
            <span className="text-xs text-muted-foreground">{KIND_HINT[kind]}</span>
          </li>
        ))}
      </ul>
      <dl className="flex flex-col gap-1.5 border-t border-border pt-3 text-xs text-muted-foreground">
        <div className="flex gap-2">
          <dt className="w-16 flex-none font-medium text-foreground">星点大小</dt>
          <dd>星点越大，直接关联越多。</dd>
        </div>
        <div className="flex gap-2">
          <dt className="w-16 flex-none font-medium text-foreground">星点亮度</dt>
          <dd>越亮，当前留存度越高。</dd>
        </div>
        <div className="flex gap-2">
          <dt className="w-16 flex-none font-medium text-foreground">连线粗细</dt>
          <dd>线越粗，关联越强。</dd>
        </div>
        <div className="flex gap-2">
          <dt className="w-16 flex-none font-medium text-foreground">虚线</dt>
          <dd>冻结关联，暂不参与联想。</dd>
        </div>
      </dl>
      <p className="text-xs leading-relaxed text-muted-foreground">
        悬停点亮关联，点击查看完整记忆。滚轮缩放，拖动空白处平移，拖动节点调整位置。
      </p>
    </div>
  )
}

/**
 * 渲染一条记忆的紧凑行，用于邻居列表与扩散结果。
 *
 * @param props.node 记忆节点。
 * @param props.badge 行尾的标注文本（边强度或扩散打分）。
 * @param props.onClick 点击回调。
 * @returns 一行可点击的记忆条目。
 */
function MemoryRow({ node, badge, onClick }: { node: MemoryNode; badge: string; onClick: () => void }) {
  return (
    <li>
      <button
        type="button"
        onClick={onClick}
        className="-mx-2 flex w-[calc(100%+1rem)] cursor-pointer items-baseline gap-2 rounded-md px-2 py-1.5 text-left transition-colors hover:bg-muted"
      >
        <KindDot kind={node.kind} />
        <span className="min-w-0 flex-1 text-[13px] leading-relaxed [overflow-wrap:anywhere]" title={node.text}>
          {node.text}
        </span>
        <span className="flex-none font-mono text-[11px] text-muted-foreground">{badge}</span>
      </button>
    </li>
  )
}

/**
 * 渲染工具栏里的一项网络统计。
 *
 * @param props.label 统计名。
 * @param props.value 统计值。
 * @param props.detail 悬停时显示的口径说明。
 * @returns 「名称 值」的行内片段。
 */
function GraphStat({ label, value, detail }: { label: string; value: number | string; detail: string }) {
  return (
    <span title={detail} className="whitespace-nowrap">
      {label} <strong className="font-mono text-[13px] font-semibold text-foreground tabular-nums">{value}</strong>
    </span>
  )
}

/**
 * 渲染记忆联想网络页。
 *
 * @returns 页面容器元素。
 */
export function MemoryGraphPage() {
  const [includeFrozen, setIncludeFrozen] = useState(false)
  const { nodes, edges, stats, loading, error, reload } = useMemoryGraph(includeFrozen)
  const spread = useSpreadPreview()
  const [local, setLocal] = useState(false)
  const [trail, setTrail] = useState<number[]>([])
  const [showAllEdges, setShowAllEdges] = useState(false)
  const [showLabels, setShowLabels] = useState(true)
  const { byId, adjacent, ranked } = useMemo(() => indexGraph(nodes, edges), [nodes, edges])
  const [query, setQuery] = useState('')
  const matches = useMemo(() => {
    const needle = query.trim().toLowerCase()
    if (!needle) return []
    return ranked.filter((node) =>
      /^#\d+$/.test(needle)
        ? `#${node.refId}` === needle
        : [node.text, node.label, KIND_LABEL[node.kind], `#${node.refId}`].some((value) =>
            value.toLowerCase().includes(needle),
          ),
    )
  }, [ranked, query])
  const [selectedId, setSelectedId] = useState<number | null>(null)
  const selected = selectedId === null ? null : (byId.get(selectedId) ?? null)
  const neighbours = selected ? (adjacent.get(selected.id) ?? []) : []
  const nearby = useMemo(() => {
    if (!local || !selected) return null
    const links = adjacent.get(selected.id) ?? []
    return { nodes: [selected, ...links.map((link) => link.node)], edges: links.map((link) => link.edge) }
  }, [local, selected, adjacent])
  const dense = nodes.length > 60 || edges.length > 120

  const spreadIds = useMemo(() => new Set(spread.hits.map((hit) => hit.id)), [spread.hits])

  const selectNode = (node: MemoryNode) => {
    if (!byId.has(node.id)) return
    if (selected && selected.id !== node.id) setTrail((prev) => [...prev, selected.id].slice(-100))
    setSelectedId(node.id)
    setQuery('')
    // 切换选中就清掉上一次的扩散结果：留着会让高亮圈指向另一个种子的命中，
    // 看起来像是新选中的节点牵出了它们。
    if (spread.seedNodeId !== node.id) spread.clear()
  }

  const previousIndex = trail.findLastIndex((id) => byId.has(id))
  const goBack = () => {
    if (previousIndex < 0) return
    setSelectedId(trail[previousIndex]!)
    setTrail(trail.slice(0, previousIndex))
    setQuery('')
    spread.clear()
  }

  return (
    <PageFrame
      hint="悬停查看关联，点选查看正文。密集星图默认精简连线，选中后显示该节点的全部直接关联。"
      actions={
        <>
          <Toggle checked={includeFrozen} onChange={setIncludeFrozen} label="显示冻结关联" />
          <Button variant="secondary" onClick={reload} disabled={loading}>
            <RefreshCw className="size-4" aria-hidden="true" />
            刷新
          </Button>
        </>
      }
    >
      <Panes>
        <Pane aria-label="联想网络" className="max-lg:shrink-0">
          <Toolbar className="gap-3 px-4">
            <SegmentedTabs
              label="网络视图"
              value={nearby ? 'local' : 'all'}
              onChange={(value) => {
                if (value === 'local' && !selected && ranked[0]) selectNode(ranked[0])
                setLocal(value === 'local')
              }}
              tabs={[
                { value: 'all', label: '全部记忆' },
                { value: 'local', label: '直接关联' },
              ]}
            />
            {previousIndex >= 0 && (
              <Button variant="ghost" size="sm" onClick={goBack}>
                <ArrowLeft className="size-3.5" />
                上一步
              </Button>
            )}
            <div className="ml-auto flex flex-wrap items-center gap-3">
              {dense && !nearby && <Toggle checked={showAllEdges} onChange={setShowAllEdges} label="全部连线" />}
              <Toggle checked={showLabels} onChange={setShowLabels} label="标签" />
            </div>
          </Toolbar>
          {stats.spreadRuns === 0 && stats.edgeTotal > 0 ? (
            <div className="flex-none border-b border-border bg-warning-soft px-6 py-2.5 text-[13px] leading-relaxed text-muted-foreground">
              已建立 {stats.edgeTotal} 条关联，事件记录中暂无扩散记录。选择一个节点即可预览关联记忆。
            </div>
          ) : null}

          {error ? (
            <div className="flex-none px-6 pt-3">
              <ErrorText>{error}</ErrorText>
            </div>
          ) : null}

          <div className="relative min-h-[min(68dvh,560px)] flex-1 lg:min-h-0">
            {loading ? (
              <div className="absolute inset-0 grid place-items-center">
                <Loading>正在读取联想网络…</Loading>
              </div>
            ) : nodes.length === 0 ? (
              <div className="absolute inset-0 grid place-items-center px-6">
                <Empty>暂无记忆节点。同批提取或在一次回忆中共同进入提示词的记忆会建立关联。</Empty>
              </div>
            ) : (
              <div className="absolute inset-0">
                <AssociationGraph
                  key={nearby ? selectedId : 'overview'}
                  nodes={nearby?.nodes ?? nodes}
                  edges={nearby?.edges ?? edges}
                  showLabels={showLabels}
                  selectedId={selected?.id ?? null}
                  simplify={dense && !nearby && !showAllEdges}
                  onSelect={selectNode}
                  spreadIds={spreadIds}
                  seedId={spread.seedNodeId}
                />
              </div>
            )}
          </div>
          <div className="flex flex-none flex-wrap items-center gap-x-4 gap-y-1 border-t border-border px-4 py-3 text-xs text-muted-foreground">
            <GraphStat label="节点" value={stats.nodeTotal} detail="人物事实、情节和知识" />
            <GraphStat label="关联" value={stats.edgeTotal} detail="共同出现的记忆对" />
            <GraphStat label="有效" value={stats.activeEdges} detail="正在参与扩散的关联" />
            <GraphStat label="冻结" value={stats.frozenEdges} detail="暂停参与，未删除" />
            <GraphStat label="孤立节点" value={stats.isolated} detail="没有关联的记忆" />
            <GraphStat label="扩散次数" value={stats.spreadRuns} detail="事件记录中的扩散次数" />
            {stats.truncated && <span className="text-warning">仅加载关联最多的 {nodes.length} 个节点</span>}
          </div>
        </Pane>

        <Pane width="inspector" aria-label="节点详情" className="max-lg:shrink-0">
          <PaneHeader>
            <PaneTitle>{selected ? `${KIND_LABEL[selected.kind]} #${selected.refId}` : '记忆索引'}</PaneTitle>
            {selected ? (
              <span className="truncate text-xs text-subtle-foreground">{selected.label || '未分类'}</span>
            ) : null}
          </PaneHeader>
          <div className="border-b border-border p-4">
            <ListSearch label="在图中搜索内容或编号" value={query} onChange={setQuery} />
          </div>
          <ScrollArea key={selected?.id} className="px-6 py-4">
            {query.trim() && (
              <div className="mb-4 border-b border-border pb-3">
                <p className="text-xs text-muted-foreground">找到 {matches.length} 条记忆</p>
                <ul className="max-h-64 overflow-auto">
                  {matches.map((node) => (
                    <MemoryRow
                      key={node.id}
                      node={node}
                      badge={`#${node.refId}`}
                      onClick={() => {
                        selectNode(node)
                        setQuery('')
                      }}
                    />
                  ))}
                </ul>
              </div>
            )}
            {selected === null ? (
              <>
                <GraphLegend />
                {!query.trim() && (
                  <div className="mt-4 border-t border-border pt-4">
                    <h3 className="mb-2 text-[13px] font-semibold">关联较多的记忆</h3>
                    <ul>
                      {ranked.slice(0, 8).map((node) => (
                        <MemoryRow
                          key={node.id}
                          node={node}
                          badge={`${adjacent.get(node.id)?.length} 条`}
                          onClick={() => selectNode(node)}
                        />
                      ))}
                    </ul>
                  </div>
                )}
              </>
            ) : (
              <div className="flex flex-col gap-4">
                <p className="text-[13px] leading-relaxed">{selected.text}</p>
                <div className="flex flex-wrap gap-1.5">
                  <Chip label="留存" value={selected.retention.toFixed(2)} />
                  <Chip label="直接关联" value={`${selected.degree} 条`} />
                  {selected.hits !== null ? <Chip label="命中" value={`${selected.hits} 次`} /> : null}
                  {selected.personId !== null ? <Chip label="人物" value={`#${selected.personId}`} /> : null}
                  <Chip label="更新" value={dateTime(selected.updatedAt)} />
                </div>
                {selected.alive && selected.kind === 'fact' && selected.personId !== null && (
                  <Link
                    className="text-[13px] text-primary-strong hover:underline"
                    to={`/memory/manage?person=${selected.personId}&fact=${selected.refId}`}
                  >
                    在记忆管理中查看
                  </Link>
                )}
                <div className="flex flex-wrap gap-2">
                  <Button variant="secondary" onClick={() => setLocal(!local)}>
                    {nearby ? '查看全图' : '只看直接关联'}
                  </Button>
                  <Button
                    variant="ghost"
                    onClick={() => {
                      setLocal(false)
                      setSelectedId(null)
                      setTrail([])
                      spread.clear()
                    }}
                  >
                    取消选择
                  </Button>
                </div>
                {!selected.alive ? <ErrorText>这条记忆已被删除，图上只剩下指向它的指针。</ErrorText> : null}

                <div className="border-t border-border pt-4">
                  <Button
                    onClick={() => spread.run(selected)}
                    disabled={spread.loading || !selected.alive}
                    className="w-full"
                  >
                    <Sparkles className="size-4" aria-hidden="true" />
                    预览关联记忆
                  </Button>
                  <p className="mt-1.5 text-[11px] leading-relaxed text-subtle-foreground">
                    预览使用实际的扩散算法，不写入新关联。由于没有对话上下文，结果不含近期话题加权。
                  </p>
                </div>

                {spread.error ? <ErrorText>{spread.error}</ErrorText> : null}
                {spread.seedNodeId === selected.id && !spread.loading ? (
                  <div>
                    <h3 className="mb-1 text-[11px] font-semibold tracking-[0.04em] text-subtle-foreground">
                      扩散结果
                    </h3>
                    {spread.hits.length === 0 ? (
                      <p className="text-xs text-muted-foreground">未检索到符合条件的关联记忆。</p>
                    ) : (
                      <ul className="flex flex-col">
                        {spread.hits.map((hit) => (
                          <MemoryRow
                            key={hit.id}
                            node={hit}
                            badge={`${hit.hops} 跳 · ${hit.score.toFixed(3)}`}
                            onClick={() => {
                              if (byId.has(hit.id)) selectNode(hit)
                              else setQuery(`#${hit.refId}`)
                            }}
                          />
                        ))}
                      </ul>
                    )}
                  </div>
                ) : null}

                <div>
                  <h3 className="mb-1 text-[11px] font-semibold tracking-[0.04em] text-subtle-foreground">
                    直接相连（{neighbours.length}）
                  </h3>
                  <ul className="flex max-h-64 flex-col overflow-y-auto">
                    {neighbours.map(({ node, edge }) => (
                      <MemoryRow
                        key={edge.id}
                        node={node}
                        badge={edge.active ? edge.retention.toFixed(2) : '已冻结'}
                        onClick={() => selectNode(node)}
                      />
                    ))}
                  </ul>
                </div>
              </div>
            )}
          </ScrollArea>
        </Pane>
      </Panes>
    </PageFrame>
  )
}
