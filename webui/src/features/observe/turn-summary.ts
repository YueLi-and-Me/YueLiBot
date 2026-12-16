/** 按会话和处理 ID 归并事件。处理编号由整个服务共享，只用于定位，不能作为会话轮数。 */
import { record } from '../../lib/format'
import type { TraceEntry } from '../../../../electron/shared/ipc.ts'

/** 一轮对话的终局阶段：一轮正常对话恰好到达其中之一次。 */
const TERMINAL_STAGES = new Set(['replied', 'gated', 'failed'])

/**
 * 判断分组是否混入了多轮对话的事件。
 *
 * 当前服务启动时从账本最大值继续编号，旧记录仍可能有重号。一轮对话内全部
 * user_input 都先于终局阶段发出（批量消息也不例外），因此「终局阶段多于一个」
 * 或「终局之后又出现 user_input」都说明该组是多次对话的拼接，摘要不能跨轮配对。
 *
 * @param entries 单组事件列表（按时间升序）。
 * @returns 该组是否混有多轮对话。
 */
function isMergedTurnGroup(entries: TraceEntry[]): boolean {
  let terminals = 0
  let seenTerminal = false
  for (const entry of entries) {
    if (entry.kind === 'stage' && TERMINAL_STAGES.has(String(entry.stage))) {
      terminals += 1
      seenTerminal = true
    } else if (entry.kind === 'user_input' && seenTerminal) {
      return true
    }
  }
  return terminals > 1
}

/** 筛选命中事件时保留同一批的上下文，以免只剩模型输出时把沉默误读成回复。 */
export function groupTurns(events: TraceEntry[], kind: string) {
  const groups = new Map<string, { key: string; turnId: number; entries: TraceEntry[] }>()
  for (const event of events) {
    if (event.turnId == null) continue
    const key = `${event.streamId ?? 'global'}:${event.turnId}`
    const group = groups.get(key) ?? { key, turnId: event.turnId, entries: [] }
    group.entries.push(event)
    groups.set(key, group)
  }
  return [...groups.values()]
    .reverse()
    .filter(({ entries }) => kind === 'all' || entries.some((event) => event.kind === kind))
}

/** 只接受明确的结束阶段。模型输出可能是沉默指令，也可能在投递前被取消。 */
export function describeTurn(entries: TraceEntry[]) {
  const ambiguous = isMergedTurnGroup(entries)
  const terminal = entries.findLast((entry) => entry.kind === 'stage' && TERMINAL_STAGES.has(String(entry.stage)))
  const event = entries.findLast((entry) => entry.kind === 'action_decision' && entry.eventStatus === 'committed')
  const decision = record(event?.decision)
  const action = decision.action
  const inputs = entries.filter((entry) => entry.kind === 'user_input')
  const targets = !ambiguous && Array.isArray(decision.targetMessageIds) ? decision.targetMessageIds : []
  const responded = !ambiguous && terminal?.stage === 'replied'
  let label = '结果未知'
  if (ambiguous) label = '编号重复'
  else if (terminal?.stage === 'failed') label = '处理失败'
  else if (responded)
    label =
      action === 'poke' ? '戳一戳' : action === 'react' ? '表情回应' : action === 'speak' ? '主动发言' : '已回复'
  else if (terminal?.stage === 'gated') label = action === 'wait' ? '等待下文' : '未回复'
  const reply = record(decision.reply).text
  const output = entries.findLast((entry) => entry.kind === 'llm_final')
  const body =
    responded && action !== 'react' && action !== 'poke'
      ? typeof reply === 'string' && reply.trim()
        ? reply
        : output?.text
      : null
  return { ambiguous, responded, label, inputs, targets, body, terminal, output }
}

/** 按已加载的终态统计，保留未取到终态的批次，不能从模型输出反推投递。 */
export function summarizeTurns(groups: ReturnType<typeof groupTurns>) {
  const counts = new Map<string, number>()
  for (const { entries } of groups) {
    const { label } = describeTurn(entries)
    counts.set(label, (counts.get(label) ?? 0) + 1)
  }
  return [...counts].map(([label, count]) => `${label} ${count}`).join(' · ')
}

/** 同一事件可能同时来自实时连接和历史分页。账本序号决定顺序，不能依赖服务器时钟。 */
export function mergeTurnEntries(live: TraceEntry[], history: TraceEntry[]): TraceEntry[] {
  const seen = new Set<number>()
  return [...live, ...history].filter((entry) => {
    if (entry.seq == null) return true
    if (seen.has(entry.seq)) return false
    seen.add(entry.seq)
    return true
  }).sort((a, b) => a.seq != null && b.seq != null ? a.seq - b.seq : a.at - b.at)
}
