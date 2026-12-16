/**
 * 会话观察页：收件箱式的三栏工作区。
 *
 * - 左栏「会话流」：全部可观察的会话，合并阶段看板的实时状态（停在哪一步、
 *   停了多久），点选即切换右侧快照所读的会话；
 * - 中栏：页签切换对话记录、分阶段调用记录、提示词与实时日志；
 * - 右栏「月璃状态」：关键状态摘要与七个快照分区（精力心情、活动、方向、预算、
 *   感知、会话、语音）。
 * 数据全部来自 hooks/use-observability、use-traces 与各面板自带的 hook；本组件
 * 只负责会话流选中态、页签、自动刷新开关与三栏编排，不直接发起请求。
 */
import { ChevronDown, MessagesSquare, Monitor, PanelRight, RefreshCw, UserRound, Users } from 'lucide-react'
import { memo, useEffect, useMemo, useState } from 'react'
import { useSearchParams } from 'react-router'

import { PageFrame } from '@/components/layout/PageFrame'
import { ListSearch, Pane, PaneEmpty, PaneHeader, PaneTitle, Panes, ScrollArea } from '@/components/layout/panes'
import { Button, ErrorText, FlatCards, Loading, SegmentedTabs, Toggle, UnderlineTabs, cn } from '@/components/ui'
import { useSnapshot, useStages, useStreams, type StageEntry } from '@/hooks/use-observability'
import { useTraces } from '@/hooks/use-traces'
import { elapsedLabel, streamLabel } from '@/lib/format'
import type { ObservabilityStream } from '../../../../electron/shared/ipc.ts'
import { LogPanel } from './LogPanel'
import { PromptRecordPanel } from './PromptRecordPanel'
import { PromptWorkbench } from './PromptWorkbench'
import { SnapshotSections } from './SnapshotSections'
import { StatusStrip } from './StatusStrip'
import { TracePanel } from './TracePanel'

/*
 * 重面板 memo 化：阶段看板每秒轮询会带着 ObservePage 一起重渲染，这些面板的
 * props 全部是稳定引用（state 数组、useCallback 方法、原始值），引用不变时
 * 整体跳过 reconciliation，每秒的开销只剩会话流列表自身。
 */
const MemoStatusStrip = memo(StatusStrip)
const MemoSnapshotSections = memo(SnapshotSections)
const MemoTracePanel = memo(TracePanel)
const MemoPromptRecordPanel = memo(PromptRecordPanel)
const MemoPromptWorkbench = memo(PromptWorkbench)
const MemoLogPanel = memo(LogPanel)

/** 中栏页签。 */
type ObserveTab = 'events' | 'records' | 'prompts' | 'logs'

const TABS: Array<{ value: ObserveTab; label: string }> = [
  { value: 'events', label: '对话记录' },
  { value: 'records', label: '调用记录' },
  { value: 'prompts', label: '提示词' },
  { value: 'logs', label: '实时日志' },
]

/**
 * 计算会话流在列表里的标题与副标题。
 *
 * @param stream 后端返回的会话流。
 * @returns 标题取群名或对方昵称（未知时回落平台号）；副标题为平台、类型、平台号与
 *   内部 ID，标题已是平台号时不再重复。
 */
function describeStream(stream: ObservabilityStream): { title: string; sub: string } {
  if (stream.kind === 'desktop') return { title: '桌面', sub: `#${stream.id}` }
  const kind = stream.kind === 'direct' ? '私聊' : '群聊'
  const title = stream.displayName.trim() || stream.externalId
  const externalId = title === stream.externalId ? '' : ` · ${stream.externalId}`
  return {
    title,
    sub: `${stream.platform.toUpperCase()} ${kind}${externalId} · #${stream.id}`,
  }
}

interface StreamRowProps {
  stream: ObservabilityStream
  /** 阶段看板里这条会话的实时状态；没有记录表示当前空闲。 */
  stage: StageEntry | undefined
  selected: boolean
  onSelect: () => void
}

/**
 * 渲染会话流列表的一行。
 *
 * @param props.stream 会话流。
 * @param props.stage 实时阶段；有阶段时第二行显示阶段与详情，否则显示会话类型。
 * @param props.selected 是否为当前选中会话。
 * @param props.onSelect 点选回调。
 * @returns 可点选的一行；状态点：进行中为绿色并闪烁、失败为红色、空闲为灰色。
 */
function StreamRow({ stream, stage, selected, onSelect }: StreamRowProps) {
  const { title, sub } = describeStream(stream)
  const Icon = stream.kind === 'group' ? Users : stream.kind === 'desktop' ? Monitor : UserRound
  const tone = !stage ? 'idle' : stage.stage === 'failed' ? 'failed' : 'active'
  return (
    <button
      type="button"
      onClick={onSelect}
      aria-pressed={selected}
      title={streamLabel(stream)}
      className={cn(
        'flex w-full cursor-pointer items-center gap-3 rounded-lg px-3 py-3 text-left transition-colors',
        selected ? 'bg-primary-soft' : 'hover:bg-muted/70',
      )}
    >
      <span
        className={cn(
          'relative grid size-9 flex-none place-items-center rounded-xl',
          selected ? 'bg-primary text-primary-foreground' : 'bg-muted text-muted-foreground',
        )}
      >
        <Icon className="size-[17px]" aria-hidden="true" />
        {stage && (
          <span
            className={cn(
              'absolute -right-0.5 -bottom-0.5 size-2.5 rounded-full ring-2 ring-card',
              tone === 'failed' ? 'bg-destructive' : 'animate-pulse-dot bg-success',
            )}
          />
        )}
      </span>
      <span className="min-w-0 flex-1">
        <span className="flex items-baseline justify-between gap-2">
          <strong className={cn('truncate text-[13px] font-medium', selected && 'text-primary-strong')}>
            {title}
          </strong>
          {stage ? (
            <span className="flex-none font-mono text-[11px] text-subtle-foreground tabular-nums">
              {stage.stageStartedAtTruncated ? '≥' : ''}
              {elapsedLabel(stage.stageElapsedMs)}
            </span>
          ) : null}
        </span>
        <span
          className={cn(
            'block truncate text-xs',
            tone === 'failed' ? 'text-destructive' : tone === 'active' ? 'text-success' : 'text-subtle-foreground',
          )}
        >
          {stage ? [stage.stageLabel, stage.detail].filter(Boolean).join(' · ') : sub}
        </span>
      </span>
    </button>
  )
}

/**
 * 渲染会话观察页。
 *
 * @returns 页面外框与三栏工作区。
 * @remarks 会话流列表异步到达，优先读取地址中的会话，未指定时选第一项；用户手动改选后不再被
 * 列表刷新覆盖（选中值已存在于列表中即保持不变）。四个中栏面板始终挂载、只切换
 * 显隐：实时日志与提示词的数据通道在页面挂载期间持续工作，切页签不会断流重连。
 */
export function ObservePage() {
  const { streams, error: streamsError } = useStreams()
  const [params, setParams] = useSearchParams()
  const [listOpen, setListOpen] = useState(false)
  const [query, setQuery] = useState('')
  const selected = streams.find((stream) => String(stream.id) === params.get('stream')) ?? streams[0]
  const streamId = selected ? String(selected.id) : ''
  const [autoRefresh, setAutoRefresh] = useState(false)
  const [tab, setTab] = useState<ObserveTab>('events')
  const [onlyActive, setOnlyActive] = useState(false)
  const stages = useStages()
  const { payload, fetchedLabel, refreshing, error: snapshotError, refresh } = useSnapshot(streamId, autoRefresh)
  const traces = useTraces(true)

  // 窄屏在详情与状态之间切换，宽屏可以同时展示。
  const [statusVisible, setStatusVisible] = useState(() => window.matchMedia('(min-width: 80rem)').matches)
  useEffect(() => {
    const media = window.matchMedia('(min-width: 80rem)')
    const update = () => setStatusVisible(media.matches)
    media.addEventListener('change', update)
    return () => media.removeEventListener('change', update)
  }, [])
  const stageByStream = useMemo(() => new Map(stages.map((entry) => [entry.streamId, entry])), [stages])
  const listed = streams.filter((stream) => {
    const { title, sub } = describeStream(stream)
    return (
      (!onlyActive || stageByStream.has(stream.id)) &&
      [title, sub, stream.externalId].some((field) => field.toLowerCase().includes(query.trim().toLowerCase()))
    )
  })

  return (
    <PageFrame
      detail={selected && describeStream(selected).title}
      hint="选择会话查看对话与月璃的状态。模型调用、提示词和实时日志涵盖所有会话。"
      actions={
        <>
          <span className="hidden font-mono text-xs text-subtle-foreground tabular-nums 2xl:inline">
            {fetchedLabel || '尚未读取'}
          </span>
          <Button
            variant="secondary"
            aria-pressed={statusVisible}
            onClick={() => setStatusVisible(!statusVisible)}
          >
            <PanelRight className="size-4" aria-hidden="true" />
            {statusVisible ? '收起状态' : '查看状态'}
          </Button>

          <Button variant="secondary" onClick={refresh} disabled={refreshing || !streamId}>
            <RefreshCw className="size-4" aria-hidden="true" />
            刷新状态
          </Button>
        </>
      }
    >
      <button
        type="button"
        className="flex h-10 flex-none items-center justify-center gap-2 border-b border-border bg-muted/40 text-[13px] font-medium text-primary-strong lg:hidden"
        aria-expanded={listOpen}
        onClick={() => setListOpen(!listOpen)}
      >
        {listOpen ? '收起会话列表' : '切换会话'} <ChevronDown className={cn('size-4', listOpen && 'rotate-180')} />
      </button>
      <Panes>
        <Pane
          width="list"
          aria-label="会话列表"
          className={cn(
            'min-w-0 max-lg:max-h-[54dvh] max-lg:shrink-0 lg:w-64 2xl:w-72',
            !listOpen && 'max-lg:hidden',
          )}
        >
          <PaneHeader
            actions={
              <SegmentedTabs
                label="筛选会话流"
                tabs={[
                  { value: 'all', label: '全部' },
                  { value: 'active', label: '进行中' },
                ]}
                value={onlyActive ? 'active' : 'all'}
                onChange={(next) => setOnlyActive(next === 'active')}
              />
            }
          >
            <PaneTitle count={listed.length}>会话</PaneTitle>
          </PaneHeader>
          <div className="px-4 pt-3 pb-2">
            <ListSearch label="搜索会话名或账号" value={query} onChange={setQuery} />
          </div>
          <ScrollArea className="px-2 pb-2 max-lg:flex-auto">
            {streamsError ? (
              <div className="px-6 pt-3">
                <ErrorText>{streamsError}</ErrorText>
              </div>
            ) : null}
            {listed.map((stream) => (
              <StreamRow
                key={stream.id}
                stream={stream}
                stage={stageByStream.get(stream.id)}
                selected={String(stream.id) === streamId}
                onSelect={() => {
                  setParams({ stream: String(stream.id) }, { replace: true })
                  setListOpen(false)
                  setTab('events')
                  if (!window.matchMedia('(min-width: 80rem)').matches) setStatusVisible(false)
                }}
              />
            ))}
            {streams.length > 0 && listed.length === 0 ? (
              <PaneEmpty icon={<MessagesSquare />}>{query ? '没有匹配的会话' : '暂无进行中的会话'}</PaneEmpty>
            ) : null}
          </ScrollArea>
        </Pane>

        <Pane aria-label="会话详情" className={cn('max-lg:shrink-0', statusVisible && 'max-xl:hidden')}>
          <PaneHeader>
            <UnderlineTabs className="gap-3 sm:gap-5" label="会话详情" tabs={TABS} value={tab} onChange={setTab} />
          </PaneHeader>
          <ScrollArea>
            <FlatCards hideTitles>
              <div hidden={tab !== 'events'}>
                <MemoTracePanel
                  key={streamId}
                  traces={traces.traces}
                  skippedCount={traces.skippedCount}
                  streamId={streamId}
                />
              </div>
              <div hidden={tab !== 'records'}>
                <MemoPromptRecordPanel enabled />
              </div>
              <div hidden={tab !== 'prompts'}>
                <MemoPromptWorkbench enabled />
              </div>
              <div hidden={tab !== 'logs'}>
                <MemoLogPanel enabled />
              </div>
            </FlatCards>
          </ScrollArea>
        </Pane>

        <Pane
          width="inspector"
          className={cn('max-lg:shrink-0 lg:max-xl:flex-1', !statusVisible && 'hidden')}
          aria-label="月璃状态"
        >
          <PaneHeader
            className="gap-1 px-4"
            actions={<Toggle checked={autoRefresh} onChange={setAutoRefresh} label="自动刷新" />}
          >
            <PaneTitle>月璃状态</PaneTitle>
          </PaneHeader>
          <ScrollArea>
            {snapshotError ? (
              <div className="px-6 pt-3">
                <ErrorText>{snapshotError}</ErrorText>
              </div>
            ) : null}
            {payload ? (
              <>
                <div className="border-b border-border px-6 py-4">
                  <p className="mb-3 text-xs text-muted-foreground 2xl:hidden">{fetchedLabel}</p>
                  <MemoStatusStrip payload={payload} />
                </div>
                <FlatCards>
                  <MemoSnapshotSections payload={payload} />
                </FlatCards>
              </>
            ) : snapshotError || !streamId ? null : (
              <Loading>正在读取快照…</Loading>
            )}
          </ScrollArea>
        </Pane>
      </Panes>
    </PageFrame>
  )
}
