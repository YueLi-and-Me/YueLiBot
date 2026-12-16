/**
 * 记忆人工管理页：事实检视与手工修正、同槽冲突处理、操作记录与撤销。
 *
 * 自动链路（n4 纠错、衰减、取代）之外，部署者需要一个能逐条过目的入口：
 * 看错了的手工标为失效或恢复，永远不想衰减的永久保留，写得不对的用新正文
 * 取代；同一槽位并存多条活跃事实时在冲突组里裁决留一条；任何一步做错了，
 * 都能在操作记录里按操作前的状态撤销回去。
 *
 * 数据来自 `@/hooks/use-memory-manage`，人物列表复用 `@/hooks/use-persons`；
 * 后端对不允许的状态转移返回 409（中文 detail），页面原样展示。三块内容
 * 用分段选项卡切换，人物选择器在侧栏，对三个分区同时生效。
 */
import { ChevronDown, ChevronRight, RefreshCw, Users } from 'lucide-react'
import { useMemo, useState, type ReactNode } from 'react'

import { Link, useSearchParams } from 'react-router'

import { PageFrame } from '@/components/layout/PageFrame'
import { ListSearch, Pane, PaneHeader, PaneTitle, Panes, ScrollArea } from '@/components/layout/panes'
import {
  Button,
  Select,
  Chip,
  cn,
  ConfirmDialog,
  Dialog,
  Empty,
  ErrorText,
  Loading,
  Textarea,
  Toggle,
  UnderlineTabs,
} from '@/components/ui'
import {
  useMemoryManage,
  type ConflictGroup,
  type ConflictMember,
  type MemoryFact,
  type MemoryOperation,
} from '@/hooks/use-memory-manage'
import { usePersons } from '@/hooks/use-persons'
import { dateTime } from '@/lib/format'
import type { PersonSummary } from '../../../../electron/shared/ipc.ts'

/** 页面分区。 */
type Section = 'facts' | 'conflicts' | 'operations'

/** 操作记录里操作者的中文名。 */
const ACTOR_LABELS: Record<string, string> = {
  auto: '系统自动',
  manual: '人工',
  n4: '自动纠错',
}

/** 操作记录里操作类型的中文名。 */
const OP_LABELS: Record<string, string> = {
  adjudicate: '处理冲突',
  invalidate: '标为失效',
  pin: '永久保留',
  replace: '修改内容',
  restore: '恢复',
  supersede: '标记取代',
  undo: '撤销',
  unpin: '取消永久保留',
}

/**
 * 渲染分区顶部的说明与开关条；分区名已由面板标题栏的页签给出，这里不再重复。
 *
 * @param props.actions 右对齐的说明文字与控件。
 * @returns 一行右对齐的工具条。
 */
function SectionBar({ actions }: { actions: ReactNode }) {
  return <div className="flex flex-wrap items-center justify-end gap-3">{actions}</div>
}

const ORIGINS: Record<string, string> = { direct: '私聊', desktop: '桌面', group: '群聊', legacy: '早期记录' }

/** 同名人物始终用内部编号和平台账号区分，群名片仅作搜索条件。 */
function personLabel(person: PersonSummary): string {
  return `${person.displayName || '未命名'}${person.kind === 'owner' ? '（主人）' : ''} · #${person.id}`
}

function accounts(person: PersonSummary): string {
  return person.identities
    .map((identity) => `${identity.platform.toUpperCase()} ${identity.externalId}`)
    .join(' · ')
}

/** 从异常中取展示文本。 */
function describeError(err: unknown): string {
  return err instanceof Error ? err.message : String(err)
}

export function MemoryManagePage() {
  const { persons, loading, error } = usePersons()
  const [params, setParams] = useSearchParams()
  const [listOpen, setListOpen] = useState(false)
  const [query, setQuery] = useState('')
  const [section, setSection] = useState<Section>('facts')
  const requested = params.get('person')
  const selected = requested === null ? persons[0] : persons.find((person) => String(person.id) === requested)
  const all = requested === 'all'
  const listed = persons.filter((person) =>
    [
      personLabel(person),
      accounts(person),
      ...person.identities.map((identity) => identity.displayName),
      ...person.groupMemberships.map((item) => item.groupCard),
    ].some((field) => field.toLowerCase().includes(query.trim().toLowerCase())),
  )
  const selectPerson = (id: number | null) => {
    setListOpen(false)
    setParams({ person: String(id ?? 'all') }, { replace: true })
    if (id === null && section === 'facts') setSection('conflicts')
  }
  return (
    <PageFrame
      hint="选择人物查看、修正记忆。可在操作记录中撤销修改。"
      detail={selected && personLabel(selected)}
      actions={
        selected && (
          <Link
            to={`/persons/${selected.id}`}
            className="inline-flex items-center gap-1 text-[13px] text-primary-strong hover:underline"
          >
            人物资料
            <ChevronRight className="size-4" />
          </Link>
        )
      }
    >
      <button
        type="button"
        className="flex h-10 flex-none items-center justify-center gap-2 border-b border-border bg-muted/40 text-[13px] font-medium text-primary-strong lg:hidden"
        aria-expanded={listOpen}
        onClick={() => setListOpen(!listOpen)}
      >
        {listOpen ? '收起人物列表' : '切换人物'} <ChevronDown className={cn('size-4', listOpen && 'rotate-180')} />
      </button>
      <Panes>
        <Pane
          width="list"
          aria-label="人物"
          className={cn(
            'min-w-0 max-lg:max-h-[54dvh] max-lg:shrink-0 lg:w-64 2xl:w-72',
            !listOpen && 'max-lg:hidden',
          )}
        >
          <PaneHeader>
            <PaneTitle count={listed.length}>人物</PaneTitle>
          </PaneHeader>
          <div className="px-4 pt-3 pb-2">
            <ListSearch label="搜索姓名、群名片或账号" value={query} onChange={setQuery} />
          </div>
          <ScrollArea className="space-y-1 px-2 pb-3 max-lg:flex-auto">
            {!query && (
              <button
                type="button"
                aria-pressed={all}
                onClick={() => selectPerson(null)}
                className={cn(
                  'flex w-full cursor-pointer items-center gap-2 rounded-lg px-3 py-2 text-[13px]',
                  all ? 'bg-primary-soft text-primary-strong' : 'hover:bg-muted',
                )}
              >
                <Users className="size-4" />
                全部人物
              </button>
            )}
            {listed.map((person) => {
              const active = selected?.id === person.id
              return (
                <button
                  key={person.id}
                  type="button"
                  aria-pressed={active}
                  onClick={() => selectPerson(person.id)}
                  className={cn(
                    'flex w-full cursor-pointer items-center gap-3 rounded-lg px-3 py-2.5 text-left transition-colors',
                    active ? 'bg-primary-soft text-primary-strong' : 'hover:bg-muted',
                  )}
                >
                  <span
                    aria-hidden="true"
                    className={cn(
                      'grid size-9 flex-none place-items-center rounded-full text-sm font-semibold',
                      active ? 'bg-primary text-primary-foreground' : 'bg-muted text-muted-foreground',
                    )}
                  >
                    {Array.from(person.displayName)[0] ?? '#'}
                  </span>
                  <span className="min-w-0 flex-1">
                    <span className="block truncate text-[13px] font-medium">{personLabel(person)}</span>
                    <span className="block truncate text-xs text-muted-foreground" title={accounts(person)}>
                      {accounts(person) || '暂无关联账号'}
                    </span>
                  </span>
                </button>
              )
            })}
            {!listed.length && !loading && !error && <Empty>{query ? '没有匹配的人物' : '暂无人物'}</Empty>}
          </ScrollArea>
        </Pane>
        {loading ? (
          <Loading>正在读取人物…</Loading>
        ) : error ? (
          <ErrorText>{error}</ErrorText>
        ) : !selected && !all ? (
          <Pane>
            <Empty>{requested ? '找不到指定人物，请重新选择。' : '暂无可查看的人物记忆'}</Empty>
          </Pane>
        ) : (
          <MemoryWorkspace
            key={`${selected?.id ?? 'all'}:${params.get('fact') ?? ''}`}
            initialFact={params.get('fact')}
            personId={selected?.id ?? null}
            section={section}
            setSection={setSection}
          />
        )}
      </Panes>
    </PageFrame>
  )
}

/** 按人物重建工作区，让请求、编辑草稿和确认框都归属原人物。 */
function MemoryWorkspace({
  personId,
  section,
  setSection,
  initialFact,
}: {
  initialFact: string | null
  personId: number | null
  section: Section
  setSection: (section: Section) => void
}) {
  const [query, setQuery] = useState(initialFact ? `#${initialFact}` : '')
  const [filter, setFilter] = useState('all')
  const [includeInvalid, setIncludeInvalid] = useState(true)
  const {
    facts,
    conflicts,
    operations,
    error,
    loading,
    reload,
    mutateFact,
    replaceFact,
    resolveConflict,
    undoOperation,
  } = useMemoryManage(personId, true)

  const [message, setMessage] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)
  const [invalidateTarget, setInvalidateTarget] = useState<MemoryFact | null>(null)
  const [replaceTarget, setReplaceTarget] = useState<MemoryFact | null>(null)
  const [replaceText, setReplaceText] = useState('')
  const [replaceError, setReplaceError] = useState('')
  const [resolveTarget, setResolveTarget] = useState<{
    group: ConflictGroup
    keep: ConflictMember
  } | null>(null)
  const [undoTarget, setUndoTarget] = useState<MemoryOperation | null>(null)

  /** 冲突组全部成员的 ID 集合，用于事实表里的冲突行高亮。 */
  const conflictFactIds = useMemo(
    () => new Set(conflicts.flatMap((group) => group.members.map((member) => member.id))),
    [conflicts],
  )
  /** 待渲染的冲突组；成员不足 2 条的组不构成冲突，防御性过滤。 */
  const visibleGroups = useMemo(() => conflicts.filter((group) => group.members.length >= 2), [conflicts])

  const filteredFacts = facts.filter((fact) => {
    if (!includeInvalid && fact.invalid) return false
    if (filter === 'pinned' && !fact.pinned) return false
    if (filter === 'conflict' && !conflictFactIds.has(fact.id)) return false
    if (/^#\d+$/.test(query.trim())) return query.trim() === `#${fact.id}`
    return [fact.content, fact.kind, fact.slot, `#${fact.id}`, ORIGINS[fact.originKind] ?? fact.originKind].some(
      (field) => field?.toLowerCase().includes(query.trim().toLowerCase()),
    )
  })

  const handleFactAction = async (
    fact: MemoryFact,
    action: 'invalidate' | 'restore' | 'pin' | 'unpin',
    okText: string,
  ) => {
    setBusy(true)
    setMessage(null)
    try {
      await mutateFact(fact.id, action)
      setMessage(okText)
    } catch (err) {
      setMessage(`操作被拒绝：${describeError(err)}`)
    } finally {
      setBusy(false)
    }
  }

  const confirmInvalidate = async () => {
    if (!invalidateTarget) return
    const target = invalidateTarget
    setInvalidateTarget(null)
    await handleFactAction(target, 'invalidate', `记忆 #${target.id} 已失效，不再用于回复`)
  }

  const openReplace = (fact: MemoryFact) => {
    setReplaceError('')
    setReplaceTarget(fact)
    setReplaceText(fact.content)
  }

  const confirmReplace = async () => {
    if (!replaceTarget) return
    const content = replaceText.trim()
    if (!content) {
      setMessage('新正文不能为空')
      return
    }
    const target = replaceTarget
    setBusy(true)
    setMessage(null)
    try {
      const receipt = await replaceFact(target.id, content)
      setMessage(
        `记忆 #${target.id} 已更新为 #${receipt.newFactId}` +
          (receipt.conflictWith.length > 0
            ? `，与另外 ${receipt.conflictWith.length} 条记录冲突，请到「记忆冲突」核对`
            : ''),
      )
      setReplaceTarget(null)
      setReplaceText('')
    } catch (err) {
      setReplaceError(describeError(err))
    } finally {
      setBusy(false)
    }
  }

  const confirmResolve = async () => {
    if (!resolveTarget || busy) return
    const { group, keep } = resolveTarget
    const drops = group.members.filter((member) => member.id !== keep.id)
    setBusy(true)
    setMessage(null)
    try {
      for (const drop of drops) {
        await resolveConflict(keep.id, drop.id)
      }
      await reload()
      setMessage(`已保留 #${keep.id}，其余 ${drops.length} 条已标为失效`)
    } catch (err) {
      await reload()
      setMessage(`处理失败：${describeError(err)}（可能已有部分成员生效，请刷新确认）`)
    } finally {
      setBusy(false)
      setResolveTarget(null)
    }
  }

  const confirmUndo = async () => {
    if (!undoTarget || busy) return
    const target = undoTarget
    setBusy(true)
    setMessage(null)
    try {
      await undoOperation(target.id)
      setMessage(`操作 #${target.id} 已撤销，相关记忆已恢复`)
    } catch (err) {
      setMessage(`撤销被拒绝：${describeError(err)}`)
    } finally {
      setBusy(false)
      setUndoTarget(null)
    }
  }

  return (
    <>
      <Pane aria-label="记忆管理" className="max-lg:shrink-0">
        <PaneHeader
          className="px-4 sm:px-6"
          actions={
            <Button
              size="sm"
              variant="ghost"
              aria-label="刷新记忆"
              disabled={busy || loading}
              onClick={() => void reload()}
            >
              <RefreshCw className={cn('size-4', loading && 'animate-spin')} />
            </Button>
          }
        >
          <UnderlineTabs<Section>
            label="管理分区"
            className="gap-3 sm:gap-5"
            tabs={[
              ...(personId === null ? [] : [{ value: 'facts' as const, label: '人物记忆' }]),
              { value: 'conflicts', label: `记忆冲突${visibleGroups.length ? ' ' + visibleGroups.length : ''}` },
              { value: 'operations', label: '操作记录' },
            ]}
            value={personId === null && section === 'facts' ? 'conflicts' : section}
            onChange={setSection}
          />
        </PaneHeader>
        <ScrollArea key={section}>
          {error ? (
            <div className="px-6 pt-3">
              <ErrorText>{error}</ErrorText>
            </div>
          ) : null}
          {message ? (
            <div className="border-b border-border bg-primary-soft px-6 py-2.5 text-[13px]">{message}</div>
          ) : null}

          {section === 'facts' && personId !== null && (
            <div className="space-y-4 px-4 py-4 sm:px-6">
              <div className="flex flex-wrap items-center gap-3">
                <div className="min-w-44 flex-1">
                  <ListSearch label="搜索记忆内容、类型或编号" value={query} onChange={setQuery} />
                </div>
                <Select aria-label="筛选记忆" value={filter} onChange={(event) => setFilter(event.target.value)}>
                  <option value="all">全部记忆</option>
                  <option value="pinned">永久保留</option>
                  <option value="conflict">存在冲突</option>
                </Select>
                <Toggle checked={includeInvalid} onChange={setIncludeInvalid} label="显示已失效" />
              </div>
              {loading && !facts.length ? (
                <Loading>正在读取记忆…</Loading>
              ) : !facts.length ? (
                <Empty>这个人还没有记忆记录</Empty>
              ) : !filteredFacts.length ? (
                <Empty>没有符合条件的记忆，请调整筛选条件。</Empty>
              ) : (
                <div>
                  <p className="pb-2 text-xs text-muted-foreground" aria-live="polite">
                    显示 {filteredFacts.length} / {facts.length} 条记忆
                  </p>
                  <ul className="divide-y divide-border">
                    {filteredFacts.map((fact) => (
                      <li key={fact.id} className="space-y-2.5 py-4">
                        <div className="flex flex-wrap items-center gap-2 text-xs text-muted-foreground">
                          <span
                            className={cn(
                              'rounded-md px-2 py-1 font-medium',
                              fact.invalid || !fact.active ? 'bg-muted' : 'bg-success-soft text-success',
                            )}
                          >
                            {fact.invalid ? '已失效' : fact.active ? '生效中' : '已冻结'}
                          </span>
                          {fact.pinned && <span className="text-primary-strong">永久保留</span>}
                          {conflictFactIds.has(fact.id) && (
                            <button
                              type="button"
                              className="cursor-pointer rounded-md bg-warning-soft px-2 py-1 text-warning hover:underline"
                              onClick={() => setSection('conflicts')}
                            >
                              查看冲突
                            </button>
                          )}
                          <span>#{fact.id}</span>
                          <span>{ORIGINS[fact.originKind] ?? fact.originKind}</span>
                          <span>更新于 {dateTime(fact.updatedAt)}</span>
                        </div>
                        <p className="text-sm leading-relaxed whitespace-pre-wrap [overflow-wrap:anywhere]">
                          {fact.content}
                        </p>
                        <div className="flex flex-wrap items-start justify-between gap-2">
                          <details className="min-w-0 flex-auto text-xs text-muted-foreground">
                            <summary className="w-fit cursor-pointer py-1.5 hover:text-foreground">
                              留存 {Math.round(fact.retention * 100)}% · 命中 {fact.hitCount} 次
                            </summary>
                            <div className="mt-1 space-y-1 rounded-md bg-muted/50 p-3 [overflow-wrap:anywhere]">
                              <p>
                                类型 {fact.kind} · 槽位 {fact.slot || '无'} · 强度 {fact.strength} · 半衰期{' '}
                                {fact.halfLifeHours} 小时
                              </p>
                              <p>
                                创建于 {dateTime(fact.createdAt)} · 最近命中{' '}
                                {fact.lastHitAt ? dateTime(fact.lastHitAt) : '无'}
                              </p>
                            </div>
                          </details>
                          <div className="flex flex-wrap gap-1">
                            {fact.invalid ? (
                              <Button
                                size="sm"
                                variant="ghost"
                                disabled={busy}
                                onClick={() => void handleFactAction(fact, 'restore', `记忆 #${fact.id} 已恢复`)}
                              >
                                恢复
                              </Button>
                            ) : (
                              <>
                                <Button
                                  size="sm"
                                  variant="ghost"
                                  disabled={busy}
                                  onClick={() => setInvalidateTarget(fact)}
                                >
                                  标为失效
                                </Button>
                                {fact.pinned ? (
                                  <Button
                                    size="sm"
                                    variant="ghost"
                                    disabled={busy}
                                    onClick={() =>
                                      void handleFactAction(
                                        fact,
                                        'unpin',
                                        `记忆 #${fact.id} 已取消永久保留，恢复参与衰减`,
                                      )
                                    }
                                  >
                                    取消永久保留
                                  </Button>
                                ) : (
                                  <Button
                                    size="sm"
                                    variant="ghost"
                                    disabled={busy}
                                    onClick={() =>
                                      void handleFactAction(fact, 'pin', `记忆 #${fact.id} 已永久保留，不再衰减`)
                                    }
                                  >
                                    永久保留
                                  </Button>
                                )}
                                <Button
                                  size="sm"
                                  variant="secondary"
                                  disabled={busy}
                                  onClick={() => openReplace(fact)}
                                >
                                  修改内容
                                </Button>
                              </>
                            )}
                          </div>
                        </div>
                      </li>
                    ))}
                  </ul>
                </div>
              )}
            </div>
          )}

          {(section === 'conflicts' || (personId === null && section === 'facts')) && (
            <div className="space-y-3 px-6 py-4">
              <SectionBar
                actions={
                  <span className="text-xs text-muted-foreground">
                    同一人的同一项信息有多条记录。选定一条后，其余记录将失效。
                  </span>
                }
              />
              {loading && visibleGroups.length === 0 ? (
                <Loading>正在读取冲突组…</Loading>
              ) : visibleGroups.length === 0 ? (
                <Empty>暂无记忆冲突</Empty>
              ) : (
                <div className="space-y-3">
                  {visibleGroups.map((group) => (
                    <div key={`${group.personId}:${group.slot}`} className="space-y-2 rounded border p-3">
                      <p className="text-sm font-medium">
                        {group.personName?.trim() || '人物'} · #{group.personId} · {group.slot?.trim() || '—'}
                      </p>
                      <div className="grid gap-2 md:grid-cols-2">
                        {group.members.map((member) => (
                          <div
                            key={member.id}
                            className="flex flex-col gap-2 rounded border bg-muted/30 p-3 text-sm"
                          >
                            <p className="font-mono text-xs text-muted-foreground">#{member.id}</p>
                            <p>{member.content}</p>
                            <p className="text-xs text-muted-foreground">
                              来源 {ORIGINS[member.originKind] ?? member.originKind} · 留存{' '}
                              {Math.round(member.retention * 100)}% · 更新于 {dateTime(member.updatedAt)}
                            </p>
                            <div>
                              <Button
                                size="sm"
                                variant="secondary"
                                disabled={busy}
                                onClick={() => setResolveTarget({ group, keep: member })}
                              >
                                保留这条
                              </Button>
                            </div>
                          </div>
                        ))}
                      </div>
                    </div>
                  ))}
                </div>
              )}
            </div>
          )}

          {section === 'operations' && (
            <div className="space-y-3 px-6 py-4">
              <SectionBar
                actions={
                  <span className="text-xs text-muted-foreground">
                    {personId === null ? '全部人物' : '当前人物'} · 最近 50 条
                  </span>
                }
              />
              {loading && operations.length === 0 ? (
                <Loading>正在读取操作记录…</Loading>
              ) : operations.length === 0 ? (
                <Empty>还没有记忆操作记录</Empty>
              ) : (
                <div className="overflow-x-auto">
                  <table className="w-full min-w-[680px] text-sm">
                    <thead>
                      <tr className="border-b text-left text-muted-foreground">
                        <th className="py-2 pr-4 font-medium">时间</th>
                        <th className="py-2 pr-4 font-medium">操作者</th>
                        <th className="py-2 pr-4 font-medium">操作</th>
                        <th className="py-2 pr-4 font-medium">记忆</th>
                        <th className="py-2 pr-4 font-medium">关联记忆</th>
                        <th className="py-2 pr-4 font-medium">状态</th>
                        <th className="py-2 font-medium">撤销</th>
                      </tr>
                    </thead>
                    <tbody>
                      {operations.map((op) => (
                        <tr key={op.id} className="border-b last:border-0">
                          <td className="py-2 pr-4 whitespace-nowrap tabular-nums">{dateTime(op.at)}</td>
                          <td className="py-2 pr-4">{ACTOR_LABELS[op.actor] ?? op.actor}</td>
                          <td className="py-2 pr-4">{OP_LABELS[op.op] ?? op.op}</td>
                          <td className="max-w-72 py-2 pr-4">
                            <Link
                              to={`/memory/manage?person=${op.personId}&fact=${op.factId}`}
                              onClick={() => {
                                setQuery(`#${op.factId}`)
                                setFilter('all')
                                setIncludeInvalid(true)
                                setSection('facts')
                              }}
                              className="text-xs text-primary-strong hover:underline"
                            >
                              人物 #{op.personId} · 记忆 #{op.factId}
                            </Link>
                            {op.factContent && (
                              <span
                                className="block truncate text-xs text-muted-foreground"
                                title={op.factContent}
                              >
                                {op.factContent}
                              </span>
                            )}
                          </td>
                          <td className="py-2 pr-4 font-mono text-xs">
                            {op.relatedFactId === null ? '—' : `#${op.relatedFactId}`}
                          </td>
                          <td className="py-2 pr-4">
                            <span className="flex flex-wrap gap-1">
                              {op.undoneBy !== null && <Chip label="状态" value="已撤销" />}
                              {op.undoOf !== null && <Chip label="状态" value="撤销条目" />}
                            </span>
                          </td>
                          <td className="py-2">
                            {op.undoneBy === null && op.op !== 'undo' && (
                              <Button size="sm" variant="ghost" disabled={busy} onClick={() => setUndoTarget(op)}>
                                撤销
                              </Button>
                            )}
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              )}
            </div>
          )}
        </ScrollArea>
      </Pane>

      <ConfirmDialog
        open={invalidateTarget !== null}
        title={`将记忆标为失效 #${invalidateTarget?.id ?? ''}`}
        description={`「${invalidateTarget?.content ?? ''}」将不再用于回复。原记录仍可恢复。`}
        confirmText="标为失效"
        onConfirm={() => void confirmInvalidate()}
        onCancel={() => setInvalidateTarget(null)}
      />

      <Dialog
        open={replaceTarget !== null}
        onClose={() => setReplaceTarget(null)}
        title={`修改记忆（#${replaceTarget?.id ?? ''}）`}
        description="保存后将创建一条新记忆，原记录失效。可在操作记录中撤销。"
        footer={
          <>
            <Button variant="ghost" onClick={() => setReplaceTarget(null)}>
              取消
            </Button>
            <Button
              variant="primary"
              disabled={busy || !replaceText.trim() || replaceText.trim() === replaceTarget?.content.trim()}
              onClick={() => void confirmReplace()}
            >
              保存修改
            </Button>
          </>
        }
      >
        {replaceError && <ErrorText>{replaceError}</ErrorText>}
        <Textarea
          aria-label="记忆内容"
          className="min-h-28"
          placeholder="输入修改后的内容"
          value={replaceText}
          onChange={(event) => setReplaceText(event.target.value)}
        />
      </Dialog>

      <ConfirmDialog
        open={resolveTarget !== null}
        title={`确认保留 #${resolveTarget?.keep.id ?? ''}`}
        description={
          resolveTarget
            ? `保留「${resolveTarget.keep.content}」，其余 ${
                resolveTarget.group.members.length - 1
              } 条将失效。可在操作记录中逐条撤销。`
            : ''
        }
        confirmText="保留这条"
        onConfirm={() => void confirmResolve()}
        onCancel={() => setResolveTarget(null)}
      />

      <ConfirmDialog
        open={undoTarget !== null}
        title={`撤销操作 #${undoTarget?.id ?? ''}`}
        description={`人物 #${undoTarget?.personId} 的记忆 #${undoTarget?.factId} 将恢复到操作前的状态。此次撤销也会记入操作记录。`}
        confirmText="确认撤销"
        danger={false}
        onConfirm={() => void confirmUndo()}
        onCancel={() => setUndoTarget(null)}
      />
    </>
  )
}
