/**
 * 事件账本分面板：对话轮次卡片、后台事件列表与历史检索表单。
 *
 * 对话事件按 turnId 聚合为卡片，后台事件按时间顺序单独展示；历史检索支持
 * kind/轮次/时间窗组合过滤与游标翻页；llm_request 事件可隔离重放并对照原
 * 输出与新输出。数据通道由 use-traces hook 提供，被会话观察页引用。
 */
import { BookOpen, ChevronRight, History, RotateCcw } from 'lucide-react'
import { memo, useCallback, useEffect, useMemo, useState } from 'react'
import type { FormEvent } from 'react'
import { Link } from 'react-router'

import { Button, Card, CardBody, Empty, Field, Input, SegmentedTabs, Select, Toggle, cn } from '@/components/ui'
import { useAuth } from '@/hooks/use-auth'
import { useTraceHistory } from '@/hooks/use-traces'
import { apiFetch, apiMutate, UnauthorizedError } from '@/lib/api'
import {
  dateTime,
  displayValue,
  elapsedLabel,
  formatMessages,
  optionalText,
  record,
  text,
  traceDetailItems,
  traceKindLabel,
  traceKindQueryValue,
  traceSenderLabel,
  traceSourceLabel,
} from '@/lib/format'
import type { TraceEntry } from '../../../../electron/shared/ipc.ts'
import { describeTurn, groupTurns, mergeTurnEntries, summarizeTurns } from './turn-summary'

/** 事件类型过滤选项：协议值保持稳定，界面仅显示中文名。 */
const KIND_OPTIONS = [
  { value: 'all', label: '全部事件' },
  { value: 'memory_fact', label: '记忆写入' },
  { value: 'user_input', label: '收到用户消息' },
  { value: 'observation', label: '旁听消息' },
  { value: 'reply_gate', label: '回复门控判定' },
  { value: 'action_decision', label: '行动决策' },
  { value: 'tool_execution', label: '工具执行' },
  { value: 'llm_request', label: '请求模型' },
  { value: 'llm_final', label: '模型输出完成' },
  { value: 'llm_error', label: '模型调用失败' },
  { value: 'expression_select', label: '表达方式选择' },
  { value: 'expression_learned', label: '表达方式学习完成' },
  { value: 'regex_rule', label: '正则规则' },
  { value: 'jargon_hit', label: '黑话命中' },
  { value: 'jargon_mined', label: '黑话提取' },
  { value: 'jargon_inferred', label: '黑话推断' },
  { value: 'interest', label: '兴趣度更新' },
  { value: 'proactive_intent', label: '主动意图评估' },
  { value: 'vision_glance', label: '视觉扫视' },
] as const

/** 单次检索请求的事件条数上限。 */
const SEARCH_LIMIT = 200

/** 隔离重放接口的响应结构。 */
interface ReplayResult {
  originalPromptHash: string
  replayPromptHash: string
  originalOutput: string
  replayOutput: string
}

/**
 * 将 datetime-local 控件值转换成毫秒时间戳。
 *
 * @param value 控件值；空字符串或非法日期返回 `null`。
 * @returns 毫秒时间戳或 `null`。
 */
function localDateTimeMs(value: string): number | null {
  if (!value) return null
  const parsed = new Date(value).getTime()
  return Number.isFinite(parsed) ? parsed : null
}

/**
 * 隔离重放一条模型请求，并把原输出与新输出并排展示。
 *
 * @param props.seq 目标 llm_request 事件的序号。
 * @returns 重放按钮与对照结果容器。
 */
function ReplayControl({ seq }: { seq: number }) {
  const { handleUnauthorized } = useAuth()
  const [state, setState] = useState<'idle' | 'loading' | 'done'>('idle')
  const [errorText, setErrorText] = useState('')
  const [result, setResult] = useState<ReplayResult | null>(null)

  const replay = async () => {
    setState('loading')
    setErrorText('')
    try {
      const payload = record(await apiMutate('/replay', 'POST', { seq }))
      setResult({
        originalPromptHash: text(payload.originalPromptHash),
        replayPromptHash: text(payload.replayPromptHash),
        originalOutput: text(payload.originalOutput),
        replayOutput: text(payload.replayOutput),
      })
      setState('done')
    } catch (error) {
      if (error instanceof UnauthorizedError) {
        handleUnauthorized(error)
        return
      }
      setErrorText(error instanceof Error ? error.message : String(error))
      setState('idle')
    }
  }

  return (
    <div className="flex flex-col gap-2">
      <div className="flex items-center gap-2">
        <Button variant="secondary" size="sm" disabled={state === 'loading'} onClick={() => void replay()}>
          <RotateCcw className="size-3.5" aria-hidden="true" />
          {state === 'loading' ? '重放中…' : state === 'done' ? '再次重放' : '用当前模板重放'}
        </Button>
        {errorText ? <span className="text-xs text-destructive">{errorText}</span> : null}
      </div>
      {result ? (
        <div className="flex flex-col gap-2 rounded-lg border border-border bg-muted/50 p-3">
          <strong className="text-xs font-semibold">
            重放对照 · {result.originalPromptHash} → {result.replayPromptHash}
          </strong>
          <div className="grid gap-2 sm:grid-cols-2">
            {(
              [
                ['原输出', result.originalOutput],
                ['新输出', result.replayOutput],
              ] as Array<[string, string]>
            ).map(([label, value]) => (
              <div key={label} className="flex min-w-0 flex-col gap-1">
                <span className="text-[11px] text-muted-foreground">{label}</span>
                <pre className="max-h-64 overflow-auto rounded-lg border border-terminal-border bg-terminal p-3 font-mono text-xs whitespace-pre-wrap text-terminal-foreground">
                  {value || '（空输出）'}
                </pre>
              </div>
            ))}
          </div>
        </div>
      ) : null}
    </div>
  )
}

// 来源已经显示在批次标题中，逐条消息单独显示发送人。扩展字段保留后端原名。
const HEADER_FIELDS = new Set([
  'platform', 'streamId', 'streamKind', 'streamExternalId', 'streamName', 'personId', 'personKind',
  'senderExternalId', 'senderGroupCard', 'senderDisplayName', 'senderNickname', 'senderLabel',
  'stage', 'stageLabel', 'botName', 'messages',
])

/** 字段按行排版。长文本允许换行和内部滚动，避免截掉决策原因和工具返回值。 */
function TraceDetails({ entry, raw = false }: { entry: TraceEntry; raw?: boolean }) {
  const message = entry.kind === 'user_input' || entry.kind === 'llm_final' || entry.kind === 'observation'
  const items = traceDetailItems(entry).filter(({rawKey}) => !HEADER_FIELDS.has(rawKey) &&
    !(message && rawKey === 'text') && !rawKey.startsWith('renderParams.'))
  if (raw) return (
    <pre className="max-h-96 overflow-auto rounded-lg bg-terminal p-3 text-xs whitespace-pre-wrap text-terminal-foreground [overflow-wrap:anywhere]">
      {JSON.stringify(entry, null, 2)}
    </pre>
  )
  return (
    <>
      {message && <p className="whitespace-pre-wrap text-sm leading-relaxed">{text(entry.text)}</p>}
      {!!items.length && <dl className="flex min-w-0 flex-col gap-1 text-[13px] leading-relaxed">
        {items.map((item) => (
          <div key={item.rawKey} className="flex min-w-0 flex-wrap items-baseline gap-x-2">
            <dt className="text-xs text-muted-foreground" title={item.rawKey}>{item.label}</dt>
            <dd className="max-h-64 min-w-0 flex-[1_1_10rem] overflow-auto whitespace-pre-wrap [overflow-wrap:anywhere]">{item.value}</dd>
          </div>
        ))}
      </dl>}
      {entry.messages != null && (
        <pre tabIndex={0} aria-label="模型请求全文" className="max-h-56 overflow-auto rounded-lg bg-terminal p-3 font-mono text-xs leading-relaxed whitespace-pre-wrap text-terminal-foreground [overflow-wrap:anywhere]">
          {formatMessages(entry.messages)}
        </pre>
      )}
      {entry.renderParams != null && (
        <div className="text-xs text-muted-foreground">模板参数
          <pre tabIndex={0} className="mt-1 max-h-36 overflow-auto rounded-md bg-muted p-2 whitespace-pre-wrap text-foreground [overflow-wrap:anywhere]">{JSON.stringify(entry.renderParams, null, 2)}</pre>
        </div>
      )}
    </>
  )
}

/** 以事件序号为顺序，保留时间、消息目标和每次调用的独立记录。 */
const TimelineEvent = memo(function TimelineEvent({ entry, start, target, raw }: {
  entry: TraceEntry
  start: number
  target: boolean
  raw: boolean
}) {
  const stage = entry.kind === 'stage'
  const failed = entry.kind === 'llm_error' || entry.kind === 'delivery_failed' || (stage && entry.stage === 'failed')
  const author = entry.kind === 'user_input' || entry.kind === 'observation'
  return (
    <li className="relative min-w-0 space-y-1.5 border-l border-border pb-5 pl-5 last:border-transparent last:pb-0 [content-visibility:auto] [contain-intrinsic-size:auto_96px]">
      <span aria-hidden="true" className={cn('absolute top-1.5 -left-[5px] size-[9px] rounded-full ring-4 ring-card',
        failed ? 'bg-destructive' : stage && entry.stage === 'replied' ? 'bg-success' : stage ? 'bg-input' : 'bg-primary')} />
      <div className="flex flex-wrap items-baseline gap-x-2 gap-y-1">
        <strong className={cn('text-[13px] font-semibold', failed && 'text-destructive')} title={entry.kind}>
          {stage && optionalText(entry.stageLabel) ? text(entry.stageLabel) : traceKindLabel(entry.kind)}
        </strong>
        <span className="font-mono text-[11px] tabular-nums text-muted-foreground" title={dateTime(entry.at)}>
          {dateTime(entry.at).split(' ').pop()} · +{elapsedLabel(Math.max(0,entry.at-start))}
        </span>
        {entry.seq != null && <span className="ml-auto text-[11px] text-subtle-foreground">#{entry.seq}</span>}
      </div>
      {author && <div className="flex flex-wrap items-center gap-2 text-xs text-muted-foreground">
        {traceSenderLabel(entry)}
        {target && <span className="rounded bg-primary-soft px-1.5 py-0.5 text-primary-strong">回应对象</span>}
        {entry.personId != null && <Link to={`/memory/manage?person=${entry.personId}`} className="text-primary-strong hover:underline">查看记忆 #{entry.personId}</Link>}
      </div>}
      <TraceDetails entry={entry} raw={raw} />
      {entry.kind === 'llm_request' && typeof entry.seq === 'number' && <ReplayControl seq={entry.seq} />}
    </li>
  )
})

/**
 * 逆序找到指定类型的最后一条事件。
 *
 * @param entries 单轮事件列表（按时间升序）。
 * @param kind 目标事件类型。
 * @returns 最后一条命中事件；没有时为 `undefined`。
 */
function findLastKind(entries: TraceEntry[], kind: string): TraceEntry | undefined {
  for (let index = entries.length - 1; index >= 0; index -= 1) {
    const entry = entries[index]
    if (entry !== undefined && entry.kind === kind) return entry
  }
  return undefined
}

/**
 * 把单轮事件按类型聚合成一行计数文本，供无对话内容的轮次做摘要。
 *
 * @param entries 单轮事件列表。
 * @returns 形如「兴趣度更新 ×28 · 主动意图评估 ×2」的文本。
 */
function kindCountLabel(entries: TraceEntry[]): string {
  const counts = new Map<string, number>()
  for (const entry of entries) counts.set(entry.kind, (counts.get(entry.kind) ?? 0) + 1)
  return [...counts].map(([kind, count]) => `${traceKindLabel(kind)} ×${count}`).join(' · ')
}

/** TurnCard 的入参。 */
interface TurnCardProps {
  turnId: number
  entries: TraceEntry[]
  /** 是否展开为该轮全部事件的完整列表。 */
  expanded: boolean
  onShowTurn: () => void
}

/**
 * 轮次卡片的 memo 相等性：轮次事件只会追加（新事件）或从头部淘汰（数量上限
 * 截断），因此比较长度与首尾事件引用即可判定内容是否变化，无需深比较。
 */
function sameTurnCard(prev: TurnCardProps, next: TurnCardProps): boolean {
  if (prev.turnId !== next.turnId || prev.expanded !== next.expanded) return false
  if (prev.onShowTurn !== next.onShowTurn) return false
  const before = prev.entries
  const after = next.entries
  if (before.length !== after.length) return false
  return before[0] === after[0] && before[before.length - 1] === after[after.length - 1]
}

/**
 * 渲染单个对话轮次卡片。
 *
 * @param props.turnId 轮次 ID。
 * @param props.entries 该轮次的全部事件。
 * @param props.expanded 是否展开为全部事件的完整列表。
 * @param props.onShowTurn 「事件详情」回调。
 * @returns 轮次卡片；含 llm_error 时描边标红。
 * @remarks 默认显示完整处理过程，摘要视图展示消息来源、回应对象和处理结果。头部只渲染有真实取值的字段：主动评估类事件（interest、
 * proactive_intent 等）由后台回路发出，从来不携带来源字段，这类轮次的头部
 * 不再硬凑「来源 / 会话 / 人物」，改用事件条数与耗时。轮次编号跨重启被复用、
 * 多轮对话混入同组时（见 isMergedTurnGroup）不生成配对摘要与耗时，只提示展开。
 * memo 化：事件流每来
 * 一条新事件整个 TracePanel 都会重渲染，但只有事件真正发生变化的轮次卡片
 * 才需要重新提交，其余卡片按引用比较整体跳过。
 */
const TurnCard = memo(function TurnCard({ turnId, entries, expanded, onShowTurn }: TurnCardProps) {
  const [raw, setRaw] = useState(false)
  const origin =
    entries.find((entry) => entry.kind === 'user_input') ??
    entries.find((entry) => entry.platform !== undefined) ??
    entries[0]
  const hasError = entries.some(
    (entry) => entry.kind === 'llm_error' || (entry.kind === 'stage' && entry.stage === 'failed'),
  )
  const {
    ambiguous: mergedTurns,
    responded,
    label,
    inputs,
    targets,
    body,
    terminal,
    output,
  } = describeTurn(entries)
  const observation = findLastKind(entries, 'observation')
  const llmError = findLastKind(entries, 'llm_error')
  const firstEntry = entries[0]
  const lastEntry = terminal ?? entries[entries.length - 1]
  const durationMs =
    entries.length > 1 && firstEntry !== undefined && lastEntry !== undefined
      ? Math.max(0, lastEntry.at - firstEntry.at)
      : 0
  const sourceName = origin ? traceSourceLabel(origin) : ''
  /* 编号被多次对话复用的分组不做配对摘要与耗时：跨轮配对会把不存在的
   * 问答组合说成事实，首尾相减的耗时同样失真；条数仍是真实计数，保留。 */
  return (
    <article
      className={cn(
        'flex min-w-0 flex-col gap-3 rounded-xl border border-border bg-card p-4 [overflow-wrap:anywhere]',
        hasError && 'border-destructive/40',
      )}
    >
      <div className="flex flex-wrap items-center gap-x-2 gap-y-1 text-xs text-muted-foreground">
        <strong
          className={cn(
            'rounded-md px-2 py-1 font-medium',
            responded
              ? 'bg-success-soft text-success'
              : label === '处理失败'
                ? 'bg-destructive-soft text-destructive'
                : 'bg-muted text-muted-foreground',
          )}
        >
          {label}
        </strong>
        <span className="tabular-nums">{dateTime(firstEntry?.at)}</span>
        <span className="font-mono" title="所有会话共用的处理编号">
          ID {turnId}
        </span>
        <span>
          {entries.length} 个事件{mergedTurns || entries.length < 2 ? '' : ` · ${elapsedLabel(durationMs)}`}
        </span>
        {expanded ? <Button className="ml-auto" size="sm" variant="ghost" aria-pressed={raw} onClick={() => setRaw(!raw)}>
          {raw ? '中文字段' : '原始数据'}
        </Button> : <Button className="ml-auto" size="sm" variant="ghost" onClick={onShowTurn}>
          处理过程 <ChevronRight className="size-3.5" />
        </Button>}
      </div>
      {!mergedTurns && origin && (
        <div className="flex flex-wrap items-center gap-2 text-xs text-muted-foreground">
          {sourceName && <span>{sourceName}</span>}
          {origin.streamId != null && <span>会话 #{origin.streamId}</span>}
          {inputs.length > 1 && <span>{inputs.length} 条消息合并处理</span>}
        </div>
      )}
      {expanded ? null : (
        <div className="flex flex-col gap-1.5">
          {mergedTurns ? (
            <p className="text-[13px] text-muted-foreground">多轮对话使用了同一编号，请展开事件详情核对原文。</p>
          ) : (
            <>
              {inputs.map((input, index) => (
                <div key={input.seq ?? index} className="space-y-1">
                  <div className="flex flex-wrap items-center gap-2 text-xs text-muted-foreground">
                    <span className="font-medium">{traceSenderLabel(input)}</span>
                    {targets.includes(input.messageId) && (
                      <span className="text-primary-strong">{responded ? '回应对象' : '选中消息'}</span>
                    )}
                    {input.personId != null && (
                      <Link
                        to={`/memory/manage?person=${input.personId}`}
                        className="inline-flex items-center gap-1 text-primary-strong hover:underline"
                      >
                        <BookOpen className="size-3.5" />
                        查看记忆 #{input.personId}
                      </Link>
                    )}
                  </div>
                  <p className="line-clamp-4 text-sm leading-relaxed" title={text(input.text)}>
                    {text(input.text)}
                  </p>
                </div>
              ))}
              {typeof body === 'string' && body.trim() ? (
                <p
                  className="mt-1 line-clamp-5 rounded-lg bg-primary-soft px-3 py-2 text-sm leading-relaxed"
                  title={body}
                >
                  {optionalText(output?.botName) || '月璃'}：{body}
                </p>
              ) : optionalText(terminal?.detail) && !observation ? (
                <p className="text-[13px] text-muted-foreground">{text(terminal?.detail)}</p>
              ) : null}
              {observation ? (
                <p className="truncate text-[13px] text-warning">未回复：{displayValue(observation.reason)}</p>
              ) : null}
              {llmError ? (
                <p className="truncate text-[13px] text-destructive">
                  模型调用失败：{displayValue(llmError.errorKind)} · {text(llmError.message)}
                </p>
              ) : null}
              {!inputs.length && !body && !terminal && !observation && !llmError ? (
                <p className="truncate text-[13px] text-muted-foreground">{kindCountLabel(entries)}</p>
              ) : null}
            </>
          )}
        </div>
      )}
      {expanded && (
        <>
          {mergedTurns && <p className="text-xs text-warning">此编号包含多次处理，以下按原始事件顺序展示。</p>}
          <ol aria-label="处理时间线" className="mt-2 ml-1 min-w-0">
            {entries.map((entry,index) => (
              <TimelineEvent key={entry.seq ?? `live-${index}`} entry={entry} start={firstEntry?.at ?? entry.at}
                target={targets.includes(entry.messageId)} raw={raw} />
            ))}
          </ol>
        </>
      )}
    </article>
  )
}, sameTurnCard)

/**
 * 后台事件列表的单行（memo：事件对象引用不变时跳过重渲染）。
 *
 * @param props.entry 单条后台事件。
 * @returns 事件行元素。
 */
const BackgroundRow = memo(function BackgroundRow({ entry }: { entry: TraceEntry }) {
  return (
    <div className="flex min-w-0 flex-col gap-1.5 rounded-md border border-border/70 bg-card/70 px-2.5 py-2 [overflow-wrap:anywhere]">
      <div className="flex flex-wrap items-baseline gap-x-2.5 gap-y-0.5">
        <span className="flex-none text-muted-foreground tabular-nums">{dateTime(entry.at)}</span>
        <strong className="flex-none font-semibold text-accent-foreground" title={entry.kind}>
          {traceKindLabel(entry.kind)}
        </strong>
        {traceSourceLabel(entry) ? (
          <span className="flex-none text-muted-foreground">来源：{traceSourceLabel(entry)}</span>
        ) : null}
      </div>
      {/* 观察事件直接展示原消息和后端门控原因，避免把「未回复」误判为链路故障。 */}
      {entry.kind === 'observation' ? (
        <div className="flex flex-wrap gap-x-3 gap-y-1">
          <span className="min-w-0 break-all">
            {traceSourceLabel(entry) ? `[${traceSourceLabel(entry)}] ` : ''}
            {traceSenderLabel(entry)}：{text(entry.text)}
          </span>
          <span className="text-warning">未回复：{displayValue(entry.reason)}</span>
        </div>
      ) : (
        <TraceDetails entry={entry} />
      )}
    </div>
  )
})

// 独立读取轮次，避免查看详情替换整个列表。旧记录可能有重复编号，必须同时限定会话。
function TurnDetails({
  groupKey,
  onShowTurn,
  ...props
}: Omit<TurnCardProps, 'onShowTurn'> & {
  groupKey: string
  onShowTurn: (key: string) => void
}) {
  const open = useCallback(() => onShowTurn(groupKey), [groupKey, onShowTurn])
  const { expanded, turnId, entries } = props
  const stream = entries[0]?.streamId
  const { handleUnauthorized } = useAuth()
  const [detail, setDetail] = useState<TraceEntry[] | null>(null)
  const [notice, setNotice] = useState('')
  useEffect(() => {
    setDetail(null)
    setNotice('')
    if (!expanded || stream == null) return
    let cancelled = false
    const params = new URLSearchParams({
      limit: String(SEARCH_LIMIT),
      turnId: String(turnId),
      streamId: String(stream),
    })
    // 历史筛选和实时窗口均可能截断批次，沿游标补全这一批，切换后停止翻页。
    const readPages = async () => {
      const pages: TraceEntry[] = []
      const seen = new Set<number>()
      do {
        const result = await apiFetch<{ events: TraceEntry[]; nextCursor: number | null }>(`/events?${params}`)
        if (cancelled) return
        pages.push(...result.events.filter((event) => event.streamId === stream && event.turnId === turnId))
        if (result.nextCursor == null) break
        if (seen.has(result.nextCursor)) throw new Error('事件分页游标重复')
        seen.add(result.nextCursor)
        params.set('cursor', String(result.nextCursor))
      } while (!cancelled)
      setDetail(pages)
    }
    void readPages()
      .catch((error: unknown) => {
        if (cancelled) return
        if (error instanceof UnauthorizedError) handleUnauthorized(error)
        else setNotice(`无法补全历史事件：${error instanceof Error ? error.message : String(error)}`)
      })
    return () => {
      cancelled = true
    }
  }, [expanded, stream, turnId, handleUnauthorized])
  const combined = useMemo(() => {
    if (!expanded || !detail) return entries
    return mergeTurnEntries(entries, detail)
  }, [expanded, detail, entries])
  return (
    <>
      {expanded && stream != null && !detail && !notice && <span className="text-xs text-muted-foreground">正在补全处理记录…</span>}
      <TurnCard {...props} onShowTurn={open} entries={combined} />
      {expanded && notice && (
        <p role="status" className="text-xs text-warning">
          {notice}
        </p>
      )}
    </>
  )
}

/** TracePanel 的入参：事件通道状态与当前会话流。 */
interface TracePanelProps {
  traces: TraceEntry[]
  skippedCount: number
  /** 当前选中的会话流 ID 文本（stream 下拉框值）。 */
  streamId: string
}

/**
 * 渲染事件账本分面板。
 *
 * @param props 事件通道状态与检索方法。
 * @returns 事件账本卡片。
 */
export function TracePanel({ traces, skippedCount, streamId }: TracePanelProps) {
  const [kindFilter, setKindFilter] = useState('all')
  const [currentStreamOnly, setCurrentStreamOnly] = useState(true)
  const [turnIdInput, setTurnIdInput] = useState('')
  const [kindsInput, setKindsInput] = useState('')
  const [sinceInput, setSinceInput] = useState('')
  const [untilInput, setUntilInput] = useState('')
  const { history, historyCursor, search, searching, scope, status, resume } = useTraceHistory()
  const [filtersOpen, setFiltersOpen] = useState(false)
  const [view, setView] = useState<'process' | 'summary' | 'background'>('process')
  const [expandedTurnId, setExpandedTurnId] = useState<string | null>(null)
  const [turnLimit, setTurnLimit] = useState(30)
  const allStreams = history !== null && !scope

  const visible = useMemo(
    () =>
      (history ?? traces).filter((entry) => {
        const streamMatches =
          allStreams || entry.streamId === Number(streamId) || (entry.streamId == null && entry.turnId == null)
        return streamMatches
      }),
    [history, traces, streamId, allStreams],
  )

  const turnGroups = useMemo(() => groupTurns(visible, kindFilter), [visible, kindFilter])
  const summary = useMemo(() => summarizeTurns(turnGroups), [turnGroups])
  const backgroundEntries = useMemo(
    () =>
      visible
        .filter((entry) => entry.turnId == null && (kindFilter === 'all' || entry.kind === kindFilter))
        .slice(-300)
        .reverse(),
    [visible, kindFilter],
  )

  /** 新查询仅使用表单条件，翻页复用上一次已提交的参数。 */
  const buildParams = (): URLSearchParams => {
    const params = new URLSearchParams({ limit: String(SEARCH_LIMIT) })
    if (currentStreamOnly && streamId) params.set('streamId', streamId)
    if (turnIdInput) params.set('turnId', turnIdInput)
    for (const kind of kindsInput
      .split(/[,，、]/)
      .map((value) => value.trim())
      .filter(Boolean)) {
      params.append('kind', traceKindQueryValue(kind))
    }
    const since = localDateTimeMs(sinceInput)
    const until = localDateTimeMs(untilInput)
    if (since !== null) params.set('since', String(since))
    if (until !== null) params.set('until', String(until))
    return params
  }

  const runSearch = (append: boolean) => {
    if (!append) {
      setExpandedTurnId(null)
      setKindFilter('all')
      setTurnLimit(30)
    }
    void search(buildParams(), append)
  }

  // 展开状态同时绑定会话与轮次，全局检索中不同会话可能有相同的轮次编号。
  const showTurn = useCallback((key: string) => {
    setExpandedTurnId(key)
    setView('process')
  }, [])
  const current = turnGroups.find((group) => group.key === expandedTurnId) ?? turnGroups[0]
  const selectedIndex = current ? turnGroups.indexOf(current) : -1
  const timeline = view === 'process' && current ? [current] : turnGroups.slice(0, turnLimit)

  const onSubmit = (event: FormEvent) => {
    event.preventDefault()
    void runSearch(false)
  }

  return (
    <Card id="events" aria-label="运行时调试追踪" className="animate-rise scroll-mt-6">
      <CardBody className="flex flex-col gap-4 px-4 pt-4 sm:px-5">
        <div className="flex flex-wrap items-center gap-2">
          <Select
            aria-label="事件类型"
            className="w-36"
            value={kindFilter}
            onChange={(event) => {
              setKindFilter(event.target.value)
              setExpandedTurnId(null)
            }}
          >
            {KIND_OPTIONS.map((option) => (
              <option key={option.value} value={option.value}>
                {option.label}
              </option>
            ))}
          </Select>
          <span className="text-xs text-muted-foreground">
            {visible.filter((entry) => kindFilter === 'all' || kindFilter === entry.kind).length} 个事件
            {!history && skippedCount ? ` · 跳过 ${skippedCount} 条` : ''}
          </span>
          <Button
            variant="secondary"
            className="ml-auto"
            aria-expanded={filtersOpen}
            onClick={() => setFiltersOpen(!filtersOpen)}
          >
            <History className="size-4" />
            历史查询
          </Button>
        </div>
        {filtersOpen && (
          <form
            onSubmit={onSubmit}
            className="flex flex-wrap items-end gap-3 rounded-lg border border-border bg-muted/40 p-3"
            aria-label="历史事件检索"
          >
            <div className="pb-2">
              <Toggle checked={currentStreamOnly} onChange={setCurrentStreamOnly} label="当前会话" />
            </div>
            <Field label="处理 ID" htmlFor="event-turn-id" className="w-24">
              <Input
                id="event-turn-id"
                className="font-mono"
                type="number"
                min={1}
                placeholder="全部"
                value={turnIdInput}
                onChange={(event) => setTurnIdInput(event.target.value)}
              />
            </Field>
            <Field label="类型" htmlFor="event-kinds" className="w-56">
              <Input
                id="event-kinds"
                className="font-mono"
                type="text"
                placeholder="请求模型、模型输出完成"
                value={kindsInput}
                onChange={(event) => setKindsInput(event.target.value)}
              />
            </Field>
            <Field label="开始" htmlFor="event-since" className="w-48">
              <Input
                id="event-since"
                type="datetime-local"
                value={sinceInput}
                onChange={(event) => setSinceInput(event.target.value)}
              />
            </Field>
            <Field label="结束" htmlFor="event-until" className="w-48">
              <Input
                id="event-until"
                type="datetime-local"
                value={untilInput}
                onChange={(event) => setUntilInput(event.target.value)}
              />
            </Field>
            <Button type="submit" disabled={searching || (currentStreamOnly && !streamId)}>
              查询
            </Button>
          </form>
        )}
        {(history || status || searching) && (
          <div
            aria-live="polite"
            className="flex flex-wrap items-center gap-2 rounded-lg bg-primary-soft px-3 py-2 text-xs"
          >
            <span>
              {history && (allStreams ? '全部会话 · ' : '当前会话 · ')}
              {searching ? '查询中…' : status}
            </span>
            {history && (
              <Button
                size="sm"
                variant="secondary"
                disabled={searching}
                onClick={() => {
                  resume()
                  setFiltersOpen(false)
                  setExpandedTurnId(null)
                  setTurnLimit(30)
                }}
              >
                返回实时
              </Button>
            )}
            {historyCursor !== null && (
              <Button size="sm" disabled={searching} onClick={() => runSearch(true)}>
                更早事件
              </Button>
            )}
          </div>
        )}
        <div className="flex flex-col gap-3">
          <h3 className="text-[13px] font-semibold text-muted-foreground">
            {history ? '查询结果' : '当前记录'} · {turnGroups.length} 个处理批次{summary && ` · ${summary}`}
          </h3>
          <p className="text-xs text-subtle-foreground">
            仅统计已加载的记录。多条消息可合并处理，ID 由所有会话共用。
            {history && '筛选或分页可能只包含部分事件，缺少结束记录时结果未知。'}
          </p>
          <SegmentedTabs label="记录视图" value={view} onChange={setView} tabs={[
            {value: 'process',label:'处理过程'}, {value:'summary',label:'对话摘要'},
            {value:'background',label:`后台事件 ${backgroundEntries.length}`},
          ]} />
          {view === 'process' && current && (
            <div className="flex flex-wrap items-center gap-1.5">
              <Select aria-label="选择处理批次" className="min-w-0 flex-1" value={current.key} onChange={(event) => showTurn(event.target.value)}>
                {turnGroups.map((group) => {
                  const first = group.entries[0]
                  const input = group.entries.find((event) => event.kind === 'user_input')
                  return <option key={group.key} value={group.key}>
                    {dateTime(first?.at)} · ID {group.turnId} · {input ? text(input.text).slice(0, 38) : traceKindLabel(first?.kind ?? '')}
                  </option>
                })}
              </Select>
              <Button size="sm" variant="secondary" disabled={selectedIndex + 1 >= turnGroups.length} onClick={() => showTurn(turnGroups[selectedIndex+1]!.key)}>上一批</Button>
              <Button size="sm" variant="secondary" disabled={selectedIndex < 1} onClick={() => showTurn(turnGroups[selectedIndex-1]!.key)}>下一批</Button>
              <Button size="sm" variant="ghost" aria-pressed={!expandedTurnId} onClick={() => setExpandedTurnId(expandedTurnId ? null : current.key)}>{expandedTurnId ? '回到最新' : '固定此批'}</Button>
            </div>
          )}
          {view !== 'background' && (turnGroups.length ? (
            timeline
              .map(({ key, turnId, entries }) => (
                <TurnDetails
                  key={key}
                  groupKey={key}
                  turnId={turnId}
                  entries={entries}
                  expanded={view === 'process'}
                  onShowTurn={showTurn}
                />
              ))
          ) : (
            <Empty>
              {history || kindFilter !== 'all' ? '没有匹配的对话' : '暂无实时对话，可通过历史查询查看早前的记录。'}
            </Empty>
          ))}
        </div>

        {view === 'summary' && turnGroups.length > turnLimit && (
          <Button variant="secondary" onClick={() => setTurnLimit(turnLimit + 30)}>
            显示更多对话
          </Button>
        )}
        {(view === 'background' || !turnGroups.length) && <section aria-label="后台事件">
          {backgroundEntries.length ? (
            <div className="flex min-w-0 flex-col gap-1 rounded-lg border border-border bg-muted/40 p-3 font-mono text-xs">
              {backgroundEntries.map((entry, index) => (
                <BackgroundRow key={`${entry.seq ?? `live-${entry.at}-${index}`}`} entry={entry} />
              ))}
            </div>
          ) : (
            <Empty>当前筛选条件下没有后台事件。</Empty>
          )}
        </section>}
      </CardBody>
    </Card>
  )
}
