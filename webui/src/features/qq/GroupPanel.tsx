import { ArrowLeft, ChevronRight, CircleAlert, Crown, Info, RefreshCw, Search, Shield, UserMinus, Users, Volume2, VolumeX } from 'lucide-react'
import { useCallback, useEffect, useState, type ReactNode } from 'react'

import { Button, Dialog, Input, Pager, Select, cn, toast } from '@/components/ui'
import { useAuth } from '@/hooks/use-auth'
import { apiFetch, apiMutate, UnauthorizedError } from '@/lib/api'
import { durationSeconds, filterGroups, filterMembers, groupActions, kickLabel, permissionLabel, roles } from './groups'
import type { Group, GroupAction, GroupList, GroupSnapshot, Member, Role } from './groups'
import { GroupTools, toolPages, type ToolPage } from './GroupTools'
import { dateLabel } from './model'
import type { Account } from './model'

function errorMessage(error: unknown) {
  return error instanceof Error ? error.message : '群管理请求失败'
}

/** 先展示本地快照，只有本次刷新成功才开放操作。切换账号或群时组件按 ID 重新挂载。 */
function useSnapshot<T>(path: string, online: boolean, notice?: number) {
  const { handleUnauthorized } = useAuth()
  const [data, setData] = useState<T | null>(null)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState('')
  const [revision, bump] = useState(0)
  useEffect(() => {
    let active = true
    setLoading(true)
    setError('')
    async function load() {
      try {
        const cache = await apiFetch<{ snapshot: T | null }>(path)
        if (!active) return
        setData(cache.snapshot)
        if (!online) return
        const live = await apiMutate<{ snapshot: T }>(path + '/sync', 'POST', {})
        if (active) setData(live.snapshot)
      } catch (error) {
        if (!active) return
        if (error instanceof UnauthorizedError) handleUnauthorized(error)
        else setError(errorMessage(error))
      } finally {
        if (active) setLoading(false)
      }
    }
    const timer = setTimeout(load, notice ? 350 : 0)
    return () => { active = false; clearTimeout(timer) }
  }, [path, online, notice, revision, handleUnauthorized])
  return { data, setData, loading, error, refresh: () => bump((n) => n + 1) }
}

function Empty({ children }: { children: ReactNode }) {
  return <div className="flex min-h-36 flex-1 flex-col items-center justify-center gap-3 p-4 text-center text-muted-foreground">
    <Users className="size-7 opacity-60" strokeWidth={1.5} />{children}
  </div>
}

function Warning({ text }: { text: string }) {
  return text && <p role="alert" className="flex gap-2 break-all bg-warning-soft px-4 py-2 text-warning">
    <CircleAlert className="mt-0.5 size-4 shrink-0" />{text}
  </p>
}

function SearchBox({ value, onChange, label }: { value: string; onChange: (value: string) => void; label: string }) {
  return <div className="relative min-w-32 flex-1">
    <Search className="absolute top-2 left-2.5 size-4 text-subtle-foreground" />
    <Input type="search" className="pl-8" maxLength={100} aria-label={label} placeholder={label}
      value={value} onChange={(e) => onChange(e.target.value)} />
  </div>
}

function RoleLabel({ role }: { role: Role }) {
  return <span className={cn('inline-flex shrink-0 items-center gap-1 rounded px-1.5 py-0.5 text-xs',
    role === 'owner' ? 'bg-warning-soft text-warning' : role === 'admin' ? 'bg-primary-soft text-primary-strong' : 'bg-muted text-muted-foreground')}>
    {role === 'owner' && <Crown className="size-3" />}{role === 'admin' && <Shield className="size-3" />}{roles[role]}
  </span>
}

type Props = { account: Account; changed: () => void }

export function GroupPanel({ account, changed }: Props) {
  const root = '/api/qq/' + account.account + '/groups'
  const list = useSnapshot<GroupList>(root, account.online, account.refreshed.groups)
  const [selected, select] = useState('')
  const [search, setSearch] = useState('')
  const { setData: setList } = list
  // 详情回读成功后直接更新列表数据，让搜索和切群时看到同一份名称和备注。
  const updateGroup = useCallback((current: Group) => {
    setList((old) => old && { ...old, groups: old.groups.map((g) => g.group_id === current.group_id ? current : g) })
  }, [setList])
  const groups = list.data?.groups ?? []
  const visible = filterGroups(groups, search)
  const id = visible.some((g) => g.group_id === selected) ? selected : visible[0]?.group_id
  const opened = !!id && selected === id
  const ready = account.online && !list.error && !list.loading
  return <div className="flex min-h-0 flex-1">
    <aside className={cn('min-h-0 w-full shrink-0 flex-col md:flex md:w-56 md:border-r xl:w-64', opened ? 'hidden' : 'flex')}>
      <div className="space-y-2 border-b border-border-subtle px-3 py-3">
        <div className="flex items-center justify-between">
          <strong className="font-medium">我的群聊 <span className="ml-1 text-xs text-muted-foreground">{groups.length}</span></strong>
          <Button variant="ghost" size="sm" aria-label="同步群列表" disabled={!account.online || list.loading || account.busy} onClick={list.refresh}>
            <RefreshCw className={cn('size-3.5', list.loading && 'animate-spin')} />同步
          </Button>
        </div>
        <SearchBox label="搜索群名、备注或群号" value={search} onChange={setSearch} />
      </div>
      <Warning text={list.error} />
      <div className="min-h-0 flex-1 space-y-1 overflow-y-auto p-2">
        {visible.map((g) => {
          return <button key={g.group_id} type="button" aria-pressed={id === g.group_id} onClick={() => select(g.group_id)}
            className={cn('flex w-full cursor-pointer items-center gap-2.5 rounded-lg px-2.5 py-3 text-left hover:bg-muted', id === g.group_id && 'bg-primary-soft text-primary-strong')}>
            <span className="grid size-9 shrink-0 place-items-center rounded-xl bg-muted text-muted-foreground"><Users className="size-4" /></span>
            <span className="min-w-0 flex-1">
              <span className="block truncate font-medium">{g.remark || g.name || g.group_id}</span>
              <span className="mt-1 block truncate text-xs text-muted-foreground">{g.group_id} · {g.count} 人</span>
            </span>
            {g.whole && <VolumeX aria-label="全员禁言中" className="size-4 shrink-0 text-warning" />}
            <ChevronRight className="size-4 md:hidden" />
          </button>
        })}
        {!visible.length && <Empty>{list.loading ? '正在同步群列表…' : search ? '没有匹配的群' : '暂无群聊记录'}</Empty>}
      </div>
    </aside>
    <section className={cn('min-w-0 flex-1 flex-col md:flex', opened ? 'flex' : 'hidden')}>
      {id ? <GroupDetail key={id} account={account} path={root + '/' + id} groupId={id} ready={ready}
        back={() => select('')} changed={changed} onGroup={updateGroup} /> : <Empty>选择群聊查看群资料和成员</Empty>}
    </section>
  </div>
}

function GroupDetail({ account, path, groupId, ready, back, changed, onGroup }: Props & {
  path: string; groupId: string; ready: boolean; back: () => void; onGroup: (g: Group) => void
}) {
  const { handleUnauthorized } = useAuth()
  const detail = useSnapshot<GroupSnapshot>(path, ready, account.refreshed['group:' + groupId])
  const snap = detail.data
  const [search, setSearch] = useState('')
  const [filter, setFilter] = useState('')
  const [page, setPage] = useState(0)
  const [tab, setTab] = useState<ToolPage>('members')
  const [memberId, setMemberId] = useState('')
  const [showEssence, setShowEssence] = useState(false)
  const [pending, setPending] = useState<{ action: GroupAction; snapshot: GroupSnapshot } | null>(null)
  const [busy, setBusy] = useState(false)
  const [now, setNow] = useState(() => Math.floor(Date.now() / 1000))
  useEffect(() => {
    const timer = setInterval(() => setNow(Math.floor(Date.now() / 1000)), 10000)
    return () => clearInterval(timer)
  }, [])
  useEffect(() => {
    if (snap && !detail.loading && !detail.error && ready) onGroup(snap.group)
  }, [snap, detail.loading, detail.error, ready, onGroup])
  const members = filterMembers(snap?.members ?? [], search, filter, now)
  const pages = Math.max(1, Math.ceil(members.length / 40))
  useEffect(() => { if (page >= pages) setPage(pages - 1) }, [pages, page])
  const disabled = !ready || busy || account.busy || detail.loading || !!detail.error
  async function submit(body: object, editVersion?: string) {
    const version = editVersion ?? pending?.snapshot.version
    if (!version || disabled || version !== snap?.version) return
    setBusy(true)
    try {
      const result = await apiMutate<{ snapshot: GroupSnapshot; detail: string; status: string }>(
        path + (editVersion ? '/edit' : '/moderate'), 'POST', { ...body, version })
      detail.setData(result.snapshot)
      if (result.status === 'acknowledged') toast.info(result.detail)
      else toast.success(result.detail)
    } catch (error) {
      if (error instanceof UnauthorizedError) handleUnauthorized(error)
      else {
        toast.error(errorMessage(error))
        detail.refresh()
      }
    } finally {
      setBusy(false)
      setPending(null)
      changed()
    }
  }
  const toolbar = <div className="flex items-center gap-1">
    <Button variant="ghost" size="sm" className="md:hidden" onClick={back} aria-label="返回群列表"><ArrowLeft className="size-4" />群列表</Button>
    <Button variant="ghost" size="sm" disabled={!ready || detail.loading || busy} onClick={detail.refresh} aria-label="同步当前群">
      <RefreshCw className={cn('size-3.5', detail.loading && 'animate-spin')} />刷新
    </Button>
  </div>
  if (!snap) return <>{toolbar}<Warning text={detail.error} /><Empty>{detail.loading ? '正在读取群资料和成员…' : '暂无可用的群资料'}</Empty></>
  const g = snap.group
  const manager = snap.role === 'owner' || snap.role === 'admin'
  const open = (action: GroupAction) => setPending({ action, snapshot: snap })
  const mutedCount = snap.members.filter((m) => m.muted_until > now).length
  return <>
    <Warning text={detail.error} />
    <div className="flex flex-wrap items-center justify-between gap-2 border-b px-3 py-3 sm:px-5">
      <div className="min-w-0">
        <div className="flex flex-wrap items-center gap-2">
          <button type="button" onClick={() => open({ op: 'info' })} className="flex min-w-0 cursor-pointer items-center gap-1.5 text-left text-sm font-semibold hover:text-primary-strong">
            <span className="truncate">{g.name || g.group_id}</span><Info className="size-3.5 shrink-0" />
          </button>
          <RoleLabel role={snap.role} />
        </div>
        <p className="mt-1 text-xs leading-5 text-muted-foreground">群号 {groupId} · {snap.members.length}{g.capacity > 0 && '/' + g.capacity} 人 · {g.whole === null ? '全员禁言状态未知' : g.whole ? '全员禁言中' : '全员禁言已关闭'}</p>
      </div>
      <div className="flex flex-wrap items-center gap-2">{toolbar}
        {manager && g.whole !== null && <Button variant="secondary" size="sm" disabled={disabled}
          onClick={() => open({ op: g.whole ? 'whole_off' : 'whole_on' })}>
          {g.whole ? <Volume2 className="size-3.5" /> : <VolumeX className="size-3.5" />}{g.whole ? '解除全员禁言' : '开启全员禁言'}
        </Button>}
      </div>
    </div>
    {snap.role === 'admin' && (snap.permissions.error ? <Warning text={snap.permissions.error} /> :
      <div className="border-b border-border-subtle bg-muted/50 px-4 py-2 text-xs text-muted-foreground">
        移出成员权限{kickLabel(snap.permissions)} · <button type="button" className="cursor-pointer text-primary-strong hover:underline" onClick={() => open({ op: 'info' })}>查看群资料与权限</button>
      </div>)}
    {!manager && <div className="bg-muted px-4 py-2 text-xs text-muted-foreground">
      {snap.role === 'member' ? '普通成员可修改自己的群名片、群备注，或撤回自己发送的消息。' : '无法确认当前账号的群内身份，管理操作已停用。'}
    </div>}
    <nav aria-label="群管理分类" className="flex shrink-0 gap-3 overflow-x-auto border-b px-3 sm:gap-5 sm:px-5">
      {toolPages.map(([key, label]) => <button key={key} type="button" aria-pressed={tab === key}
        onClick={() => { setTab(key); setMemberId('') }}
        className={cn('shrink-0 cursor-pointer border-b-2 py-2.5 font-medium', tab === key
          ? 'border-primary text-primary-strong' : 'border-transparent text-muted-foreground hover:text-foreground')}>{label}</button>)}
    </nav>
    {tab !== 'members' || memberId ? <GroupTools key={snap.version + tab + memberId} page={tab}
      account={account.account} path={path} snapshot={snap} memberId={memberId} back={() => setMemberId('')}
      showEssence={showEssence} setShowEssence={setShowEssence}
      live={ready && !detail.loading && !detail.error && snap.role !== 'unknown'} busy={busy} disabled={disabled}
      submit={(body) => submit(body, snap.version)} /> : <>
    <div className="flex flex-wrap items-center gap-2 border-b border-border-subtle px-3 py-3 sm:px-5">
      <SearchBox label="群名片、昵称、头衔或 QQ 号" value={search} onChange={(v) => { setSearch(v); setPage(0) }} />
      <Select aria-label="筛选群成员" value={filter} onChange={(e) => { setFilter(e.target.value); setPage(0) }}>
        <option value="">全部成员</option><option value="owner">群主</option><option value="admin">管理员</option>
        <option value="member">普通成员</option><option value="muted">禁言中（{mutedCount}）</option>
      </Select>
    </div>
    <div className="min-h-0 flex-1 divide-y divide-border-subtle overflow-y-auto" key={page + filter + search}>
      {!members.length && <Empty>没有符合条件的成员</Empty>}
      {members.slice(page * 40, page * 40 + 40).map((member) => <MemberRow key={member.user_id} member={member}
        manage={() => setMemberId(member.user_id)} canKick={snap.permissions.kick === true} self={account.account === member.user_id} muted={member.muted_until > now} disabled={disabled} open={open} />)}
    </div>
    <div className="flex flex-wrap items-center justify-between gap-1 border-t px-4 py-2 text-xs text-muted-foreground">
      <span>更新于 {dateLabel(snap.updated)}</span><Pager page={page} pageCount={pages} total={members.length} onChange={setPage} />
    </div>
    </>}
    {pending && <GroupDialog account={account.account} snapshot={pending.snapshot} action={pending.action}
      busy={busy} disabled={disabled} stale={pending.snapshot.version !== snap.version}
      close={() => { if (!busy) setPending(null) }} submit={submit} />}
  </>
}

function MemberRow({ member: m, canKick, self, muted, disabled, open, manage }: {
  manage: () => void
  member: Member; canKick: boolean; self: boolean; muted: boolean; disabled: boolean; open: (a: GroupAction) => void
}) {
  const name = m.card || m.nickname || m.user_id
  return <div className="flex flex-wrap items-center gap-2 px-3 py-3 hover:bg-muted/40 sm:px-5">
    <button type="button" className="flex min-w-36 flex-1 cursor-pointer items-center gap-3 text-left" onClick={() => open({ op: 'profile', member: m })}>
      <span className="grid size-9 shrink-0 place-items-center rounded-full bg-primary-soft font-medium text-primary-strong">{Array.from(name)[0]}</span>
      <span className="min-w-0">
        <span className="flex flex-wrap items-center gap-1.5">
          <b className="truncate font-medium">{name}</b>
          {m.role !== 'member' && <RoleLabel role={m.role} />}
          {self && <span className="text-xs text-primary-strong">当前账号</span>}
          {m.title && <span className="truncate text-xs text-muted-foreground">{m.title}</span>}
        </span>
        <span className="mt-1 block truncate text-xs text-muted-foreground">{m.user_id}{m.card && m.nickname && ' · ' + m.nickname}</span>
        {muted && <span className="mt-1 block text-xs text-warning">禁言至 {dateLabel(m.muted_until)}</span>}
      </span>
    </button>
    <div className="ml-auto flex items-center gap-1">
      {(m.manageable || self) && <Button size="sm" variant="ghost" disabled={disabled || m.role === 'unknown'} onClick={manage}>{self ? '我的名片' : '管理'}</Button>}
      {m.manageable && <>
        <Button variant="ghost" size="sm" disabled={disabled || !m.mute_known} title={m.mute_known ? undefined : "协议端未提供禁言状态"} onClick={() => open({ op: muted ? 'unmute' : 'mute', member: m })}>
          {muted ? <Volume2 className="size-3.5" /> : <VolumeX className="size-3.5" />}{muted ? '解除禁言' : '禁言'}
        </Button>
        <Button variant="ghost" size="sm" className="text-destructive" disabled={disabled || !canKick} title={canKick ? undefined : "当前管理员无移出权限或权限未确认"} onClick={() => open({ op: 'kick', member: m })}>
          <UserMinus className="size-3.5" />移出
        </Button>
      </>}
      <Button size="sm" variant="ghost" aria-label={'查看成员资料 ' + m.user_id} onClick={() => open({ op: 'profile', member: m })}><ChevronRight className="size-4" /></Button>
    </div>
  </div>
}

function GroupDialog({ account, snapshot, action, busy, disabled, stale, close, submit }: {
  account: string; snapshot: GroupSnapshot; action: GroupAction; busy: boolean; disabled: boolean; stale: boolean
  close: () => void; submit: (body: object) => Promise<void>
}) {
  const [input, setInput] = useState('')
  const [value, setValue] = useState('10')
  const [unit, setUnit] = useState(60)
  const [reject, setReject] = useState(false)
  const { op } = action
  const group = snapshot.group
  const member = 'member' in action ? action.member : null
  const whole = op === 'whole_on' || op === 'whole_off'
  const readonly = op === 'info' || op === 'profile'
  const duration = durationSeconds(value, unit)
  const target = member ? member.user_id : group.group_id
  const canSubmit = !stale && !disabled && (whole || op === 'kick' ? input === target : op !== 'mute' || duration > 0)
  const body = whole ? { op, confirm: input } : op === 'kick' ? { op, user: target, confirm: input, reject } :
    op === 'mute' ? { op, user: target, duration } : { op, user: target }
  const lines: Array<[string, string]> = member ? [
    ['昵称', member.nickname], ['群名片', member.card], ['群内身份', roles[member.role]], ['专属头衔', member.title],
    ['群等级', member.level], ['加入时间', member.joined ? dateLabel(member.joined) : ''],
    ['最后发言', member.last_sent ? dateLabel(member.last_sent) : ''],
    ['禁言状态', !member.mute_known ? '状态未知' : member.muted_until * 1000 > Date.now() ? '禁言至 ' + dateLabel(member.muted_until) : '未单独禁言'],
  ] : [
    ['群备注', group.remark], ['成员人数', String(group.count) + (group.capacity ? ' / ' + group.capacity : '')],
    ['群主', snapshot.members.find((m) => m.role === 'owner')?.user_id ?? ''],
    ['我的身份', roles[snapshot.role]], ['创建时间', group.created ? dateLabel(group.created) : ''],
    ['群等级', group.level ? String(group.level) : ''], ['群介绍', group.description], ['群备忘录', group.memo],
  ]
  if (!member && snapshot.role === 'admin') {
    lines.push(['移出成员', kickLabel(snapshot.permissions)], ['撤回消息', permissionLabel(snapshot.permissions.recall)],
      ['接收验证', permissionLabel(snapshot.permissions.verify)])
  }
  return <Dialog open onClose={close} title={groupActions[op]} description={'当前账号 ' + account + ' · ' + roles[snapshot.role]}
    footer={<>
      <Button variant="secondary" disabled={busy} onClick={close}>{readonly ? '关闭' : '取消'}</Button>
      {!readonly && <Button disabled={!canSubmit} variant={op === 'kick' || op === 'whole_on' ? 'danger' : 'primary'}
        onClick={() => void submit(body)}>{busy ? '正在核实…' : '确认' + groupActions[op]}</Button>}
    </>}>
    <div className="space-y-4 break-all text-sm">
      <div className="space-y-1 rounded-lg bg-muted px-3 py-2.5">
        <div>{group.name} · 群号 {group.group_id}</div>
        {member && <div className="font-medium">{member.card || member.nickname} · QQ {member.user_id} <RoleLabel role={member.role} /></div>}
      </div>
      {readonly && <dl className="grid grid-cols-[5em_1fr] gap-2">
        {lines.map(([key, val]) => <div key={key} className="contents"><dt className="text-muted-foreground">{key}</dt>
          <dd className="whitespace-pre-wrap">{val || '未提供'}</dd></div>)}
      </dl>}
      {op === 'mute' && <>
        <div className="flex flex-wrap gap-2">
          {([[10, 60, '10 分钟'], [1, 3600, '1 小时'], [1, 86400, '1 天']] as const).map(([n, u, label]) =>
            <Button key={label} size="sm" variant={unit === u && value === String(n) ? 'primary' : 'secondary'}
              onClick={() => { setValue(String(n)); setUnit(u) }}>{label}</Button>)}
        </div>
        <div className="flex items-center gap-2">
          <Input aria-label="禁言时长" inputMode="numeric" value={value} maxLength={7} onChange={(e) => setValue(e.target.value)} />
          <Select aria-label="时长单位" value={String(unit)} onChange={(e) => setUnit(Number(e.target.value))}>
            <option value="1">秒</option><option value="60">分钟</option><option value="3600">小时</option><option value="86400">天</option>
          </Select>
        </div>
        <p className={duration ? 'text-muted-foreground' : 'text-destructive'}>{duration ? '预计解除时间 ' + dateLabel(Math.floor(Date.now() / 1000) + duration) : '请输入正整数，时长范围为 1 秒到 30 天。'}</p>
      </>}
      {op === 'unmute' && <p>将提前结束这名成员的个人禁言。{group.whole && '该群已开启全员禁言，普通成员仍无法发言。'}</p>}
      {op === 'kick' && <>
        <p className="text-destructive">将这名成员移出当前群聊。此操作无法在月璃中撤销。</p>
        {snapshot.role === 'admin' && <p className="text-xs text-muted-foreground">移出权限{kickLabel(snapshot.permissions)}。实际剩余额度以 QQ 为准。</p>}
        <label className="flex items-center gap-2"><input type="checkbox" checked={reject} onChange={(e) => setReject(e.target.checked)} />同时拒绝该成员再次申请入群</label>
      </>}
      {whole && <p>{op === 'whole_on' ? '开启后全群普通成员将无法发言。' : '解除后普通成员可恢复发言，单独设置的个人禁言仍然有效。'}</p>}
      {(op === 'kick' || whole) && <Input aria-label={whole ? '确认群号' : '确认成员 QQ 号'} inputMode="numeric" autoComplete="off"
        placeholder={(whole ? '输入群号 ' : '输入成员 QQ 号 ') + target + ' 确认'} value={input} onChange={(e) => setInput(e.target.value)} />}
      {stale && !readonly && <Warning text="群资料已更新，请关闭弹窗后重新核对操作对象。" />}
    </div>
  </Dialog>
}
