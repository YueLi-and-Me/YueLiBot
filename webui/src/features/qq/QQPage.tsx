import { ArrowRightLeft, Check, ChevronRight, CircleAlert, Clock3, ContactRound, FolderOpen, Inbox, Pencil, RefreshCw, Search, Trash2, UserRound, Users, X } from 'lucide-react'
import { useEffect, useState, type ReactNode } from 'react'

import { PageFrame } from '@/components/layout/PageFrame'
import { Button, Dialog, Input, Pager, SegmentedTabs, Select, cn, toast } from '@/components/ui'
import { useAuth } from '@/hooks/use-auth'
import { apiFetch, apiMutate, UnauthorizedError } from '@/lib/api'
import { GroupPanel } from './GroupPanel'
import { dateLabel, filterContacts, labels, requestTitle, states } from './model'
import type { Account, Application, Contact, Operation, Result, Snapshot, Tab } from './model'

const size = 40
const sources: Record<string, string> = { friends: '好友', single: '单向好友', group: '群申请', doubt: '可疑申请', event: '实时申请' }
const profileLabels: Record<string, string> = {
  nickname: '昵称', long_nick: '个性签名', age: '年龄', sex: '性别', level: 'QQ 等级', country: '国家', province: '省份', city: '城市',
}

function message(error: unknown) {
  return error instanceof Error ? error.message : '读取 QQ 管理数据失败'
}

/** 请求按路径隔离。切换账号或筛选时，过期响应不能覆盖当前列表。 */
function useResource<T>(url: string, revision: number, interval = 0) {
  const { handleUnauthorized } = useAuth()
  const [state, setState] = useState<{ url: string; data?: T; error?: string }>({ url: '' })
  useEffect(() => {
    if (!url) return
    const controller = new AbortController()
    let timer: ReturnType<typeof setTimeout>
    async function load() {
      try {
        const data = await apiFetch<T>(url, { signal: controller.signal })
        if (!controller.signal.aborted) setState({ url, data })
      } catch (error) {
        if (controller.signal.aborted) return
        if (error instanceof UnauthorizedError) handleUnauthorized(error)
        else setState({ url, error: message(error) })
      } finally {
        if (interval && !controller.signal.aborted) timer = setTimeout(load, interval)
      }
    }
    void load()
    return () => { controller.abort(); clearTimeout(timer) }
  }, [url, revision, interval, handleUnauthorized])
  return state.url === url ? state : { url }
}

function Blank({ title, children }: { title: string; children?: ReactNode }) {
  return <div className="flex min-h-48 flex-1 flex-col items-center justify-center gap-2 px-6 py-12 text-center">
    <Inbox className="mb-1 size-8 text-subtle-foreground" strokeWidth={1.4} />
    <strong className="text-sm font-medium">{title}</strong>
    <div className="max-w-md text-xs leading-6 text-muted-foreground">{children}</div>
  </div>
}

function Avatar({ name, group = false }: { name: string; group?: boolean }) {
  return <span className={cn('grid size-10 shrink-0 place-items-center font-semibold', group ? 'rounded-xl bg-secondary text-secondary-foreground' : 'rounded-full bg-primary-soft text-primary-strong')}>
    {group ? <Users className="size-5" /> : name.trim() ? Array.from(name.trim())[0] : <UserRound className="size-5" />}
  </span>
}

function Status({ value }: { value: Application['status'] | Operation['status'] }) {
  return <span className={cn('inline-flex shrink-0 items-center rounded px-2 py-1 text-xs font-medium',
    value === 'success' || value === 'approved' ? 'bg-success-soft text-success' :
    value === 'failed' || value === 'rejected' ? 'bg-destructive-soft text-destructive' :
    value === 'unknown' || value === 'acknowledged' ? 'bg-warning-soft text-warning' : 'bg-muted text-muted-foreground',
  )}>{states[value]}</span>
}

export default function QQPage() {
  const [chosen, choose] = useState('')
  const [revision, update] = useState(0)
  const { data, error } = useResource<{ accounts: Account[] }>('/api/qq/accounts', revision, 4000)
  const accounts = data?.accounts ?? []
  const current = chosen ? accounts.find((a) => a.account === chosen) : accounts.find((a) => a.online) ?? accounts[0]
  // 首次选定账号后不随其他账号上线自动切换，尤其不能在确认弹窗打开时更换目标。
  useEffect(() => { if (!chosen && current) choose(current.account) }, [current, chosen])
  return <PageFrame hint="管理已连接的 QQ 账号。添加、删除好友不会改变月璃的人物记忆和聊天准入名单。"
    actions={current && <div className="flex min-w-0 items-center gap-2">
      <span className={cn('flex items-center gap-1.5 text-xs', current.online ? 'text-success' : 'text-muted-foreground')}>
        <span className="size-1.5 rounded-full bg-current" />{current.online ? '在线' : '离线'}
      </span>
      <Select aria-label="登录账号" className="max-w-36 sm:max-w-64" value={current.account} onChange={(e) => choose(e.target.value)}>
        {accounts.map((a) => <option key={a.account} value={a.account}>{a.name} · {a.account}</option>)}
      </Select>
    </div>}>
    {error ? <Blank title="QQ 管理暂时不可用">{error}</Blank> :
      !data ? <Blank title="正在连接管理服务…" /> :
      current ? <Workspace key={current.account} account={current} changed={() => update((v) => v + 1)} /> :
      <Blank title="还没有连接 QQ 账号">
        请在月璃设置中启用 QQ 适配器，并确认协议端已登录。连接成功后，这里会自动显示好友和新申请。
        <div className="mt-4"><Button variant="secondary" onClick={() => update((v) => v + 1)}><RefreshCw className="size-4" />重新检查</Button></div>
      </Blank>}
  </PageFrame>
}

type Action =
  | { type: 'approve' | 'reject' | 'review'; item: Application }
  | { type: 'remark' | 'move' | 'delete' | 'profile'; contact: Contact; version: string }

function Workspace({ account, changed }: { account: Account; changed: () => void }) {
  const [tab, setTab] = useState<Tab>('requests')
  const [history, setHistory] = useState('pending')
  const [kind, setKind] = useState('')
  const [section, setSection] = useState('friends')
  const [category, setCategory] = useState('')
  const [query, setQuery] = useState('')
  const [page, setPage] = useState(0)
  const [revision, update] = useState(0)
  const [modal, setModal] = useState<Action | null>(null)
  const [busy, setBusy] = useState(false)
  const { handleUnauthorized } = useAuth()
  const root = '/api/qq/' + account.account
  const offset = page * size
  const params = new URLSearchParams({ status: history, kind, search: query.trim(), offset: String(offset) })
  const requests = useResource<Result<Application>>(tab === 'requests' ? root + '/requests?' + params : '', revision, 5000)
  const audit = useResource<Result<Operation>>(tab === 'operations' ? root + '/operations?offset=' + offset : '', revision, 5000)
  const contacts = useResource<{ snapshot: Snapshot | null }>(
    tab === 'friends' ? root + '/contacts/' + section : '', revision + (account.refreshed[section] ?? 0),
  )
  const snap = contacts.data?.snapshot
  const friends = filterContacts(snap?.friends ?? [], category, query)
  const total = tab === 'friends' ? (contacts.data ? friends.length : undefined) : tab === 'requests' ? requests.data?.total : audit.data?.total
  const pages = Math.max(1, Math.ceil((total ?? 0) / size))
  useEffect(() => { if (total !== undefined && page >= pages) setPage(pages - 1) }, [total, pages, page])
  const error = tab === 'friends' ? contacts.error : tab === 'requests' ? requests.error : audit.error
  const sections = tab === 'requests' ? ['group', 'doubt', 'event'] : tab === 'friends' ? [section] : []
  const syncing = sections.some((s) => account.syncing.includes(s))
  const locked = !account.online || account.busy || busy
  const canEdit = !locked && !syncing && !!account.refreshed.friends && !account.errors.friends
  const grouped = snap?.categories ?? []
  const groupNames = new Map(grouped.map((c) => [c.id, c.name]))
  const refresh = () => { changed(); update((v) => v + 1) }

  function switchTab(value: Tab) {
    setTab(value); setQuery(''); setCategory(''); setPage(0)
  }
  async function post(path: string, body: object) {
    if (busy) return
    setBusy(true)
    try {
      const result = await apiMutate<{ warning?: string; remark_operation_id?: string }>(root + path, 'POST', body)
      if (result.warning) toast.info(result.warning)
      else if (result.remark_operation_id) toast.success('申请已同意，备注已设置')
      else if (modal?.type === 'review') toast.success('已记录核实结果')
      else if (modal?.type === 'delete') toast.success('已核对好友列表，好友关系已解除')
      else if (modal?.type === 'move' || modal?.type === 'remark') toast.success('已核对好友列表，修改已生效')
      else if (modal) toast.success('协议端已确认操作')
      setModal(null)
    } catch (error) {
      if (error instanceof UnauthorizedError) handleUnauthorized(error)
      else toast.error(message(error))
      // 请求返回失败或超时时必须重新选择，避免在原弹窗中重复发送。
      setModal(null)
    } finally {
      setBusy(false)
      refresh()
    }
  }

  return <div className="flex min-h-0 flex-1 flex-col overflow-hidden bg-card text-[13px]">
    <div className="flex flex-wrap items-center justify-between gap-2 border-b px-3 sm:px-5">
      <div className="flex items-stretch gap-3 sm:gap-7">
        {([['requests', '申请中心', Inbox], ['friends', '好友管理', ContactRound], ['groups', '群管理', Users], ['operations', '操作记录', Clock3]] as const).map(([value, label, Icon]) =>
          <button type="button" key={value} aria-pressed={tab === value} onClick={() => switchTab(value)}
            className={cn('flex h-12 cursor-pointer items-center gap-1.5 border-b-2 font-medium', tab === value ? 'border-primary text-primary-strong' : 'border-transparent text-muted-foreground hover:text-foreground')}>
            <Icon className="hidden size-4 sm:block" />{label}
            {value === 'requests' && account.pending > 0 && <span className="rounded-full bg-primary-soft px-1.5 text-xs text-primary-strong">{account.pending}</span>}
          </button>)}
      </div>
      {tab !== 'groups' && tab !== 'operations' && <Button variant="ghost" size="sm" className="mb-1 sm:mb-0" disabled={locked || syncing}
        onClick={() => void post('/sync/' + (tab === 'friends' ? section : 'requests'), {})}>
        <RefreshCw className={cn('size-3.5', syncing && 'animate-spin')} />{syncing ? '正在同步' : '同步'}
      </Button>}
    </div>
    {!account.online && <div className="bg-warning-soft px-4 py-2 text-warning">账号离线，当前显示本地记录。重新连接后才能操作。</div>}
    {tab === 'groups' ? <GroupPanel account={account} changed={changed} /> : <>
    {sections.map((s) => account.errors[s] && <p key={s} className="break-all bg-warning-soft px-4 py-2 text-warning">{sources[s]} · {account.errors[s]}</p>)}
    {tab !== 'operations' && <div className="flex flex-wrap items-center gap-2 border-b border-border-subtle px-3 py-3 sm:px-5">
      {tab === 'requests' ? <>
        <SegmentedTabs value={history} onChange={(v) => { setHistory(v); setPage(0) }}
          tabs={[{ value: 'pending', label: '待处理' }, { value: 'history', label: '处理历史' }]} />
        <Select aria-label="申请类型" value={kind} onChange={(e) => { setKind(e.target.value); setPage(0) }}>
          <option value="">全部类型</option><option value="friend">好友申请</option><option value="doubt">可疑好友申请</option><option value="group">群申请与邀请</option>
        </Select>
      </> : <>
        <SegmentedTabs value={section} onChange={(v) => { setSection(v); setCategory(''); setPage(0); setQuery('') }}
          tabs={[{ value: 'friends', label: '我的好友' }, { value: 'single', label: '单向好友' }]} />
        {grouped.length > 0 && <Select aria-label="好友分组" value={category} className="max-w-48" onChange={(e) => { setCategory(e.target.value); setPage(0) }}>
          <option value="">全部分组</option>{grouped.map((c) => <option key={c.id} value={c.id}>{c.name}</option>)}
        </Select>}
      </>}
      <div className="relative min-w-40 flex-1 sm:ml-auto sm:max-w-72">
        <Search className="absolute top-2 left-2.5 size-4 text-subtle-foreground" />
        <Input type="search" maxLength={100} aria-label="搜索" className="pl-8" placeholder={tab === 'requests' ? '搜索 QQ 号、群号或留言' : '搜索昵称、备注或 QQ 号'} value={query} onChange={(e) => { setQuery(e.target.value); setPage(0) }} />
      </div>
    </div>}
    <div className="min-h-0 flex-1 overflow-y-auto" key={tab + section + history + page}>
      {error ? <Blank title="读取失败">{error}<div><Button variant="secondary" onClick={refresh}>重新加载</Button></div></Blank> :
        total === undefined ? <Blank title="正在读取…" /> :
        tab === 'friends' && !snap ? <Blank title={syncing ? '正在获取好友列表…' : '还没有好友快照'}>
          {account.online && !syncing && <Button variant="secondary" onClick={() => void post('/sync/' + section, {})}>获取{sources[section]}</Button>}
        </Blank> :
        total === 0 ? <Blank title={query ? '没有匹配的记录' : tab === 'requests' && history === 'pending' ? '暂无待处理申请' : '暂无记录'}>
          {tab === 'requests' && !query && history === 'pending' && '收到新的申请时会自动显示在这里。'}
        </Blank> :
        <div className="divide-y divide-border-subtle">
          {tab === 'requests' && requests.data?.items.map((item) => <div key={item.id} className="flex flex-wrap items-center gap-3 px-4 py-4 hover:bg-muted/40 sm:px-6">
            <Avatar name={item.nickname} group={item.kind === 'group'} />
            <div className="min-w-44 flex-1 space-y-1">
              <div className="flex flex-wrap items-center gap-2">
                <b className="break-all text-sm font-semibold">{item.nickname || item.user_id || '身份待确认'}</b>
                {item.nickname && <span className="text-xs text-muted-foreground">{item.user_id}</span>}
                <span className={cn('rounded px-1.5 py-0.5 text-xs', item.kind === 'doubt' ? 'bg-warning-soft text-warning' : 'bg-primary-soft text-primary-strong')}>{requestTitle(item)}</span>
              </div>
              {item.group_id && <p className="break-all">{item.group_name && item.group_name + ' · '}群号 {item.group_id}{item.invitor && ' · 邀请人 ' + item.invitor}{item.target && ' · 入群对象 ' + item.target}</p>}
              <p className="whitespace-pre-wrap break-all text-muted-foreground">{item.comment || '未填写验证消息'}</p>
              <p className="break-all text-xs text-subtle-foreground">{dateLabel(item.received)} {[item.source, item.reason].filter(Boolean).join(' · ')}</p>
            </div>
            <div className="ml-auto flex items-center gap-2">
              {item.status === 'pending' ? <>
                <Button size="sm" variant="secondary" disabled={locked} onClick={() => setModal({ type: 'reject', item })}><X className="size-3.5" />拒绝</Button>
                <Button size="sm" disabled={locked} onClick={() => setModal({ type: 'approve', item })}><Check className="size-3.5" />同意</Button>
              </> : <Status value={item.status} />}
              {item.status === 'unknown' && <Button size="sm" variant="secondary" disabled={busy} onClick={() => setModal({ type: 'review', item })}>核实</Button>}
            </div>
          </div>)}
          {tab === 'friends' && snap && friends.slice(offset, offset + size).map((contact) => {
            const open = (type: 'profile' | 'remark' | 'move' | 'delete') => setModal({ type, contact, version: snap.version })
            return <div key={contact.user_id} className="flex flex-wrap items-center gap-3 px-4 py-3 hover:bg-muted/40 sm:px-6">
              <button type="button" className="flex min-w-40 flex-1 cursor-pointer items-center gap-3 text-left" onClick={() => open('profile')}>
                <Avatar name={contact.remark || contact.nickname} />
                <div className="min-w-0">
                  <div className="truncate text-sm font-medium">{contact.remark || contact.nickname || contact.user_id}
                    {contact.remark && contact.nickname && <span className="ml-2 text-xs text-muted-foreground">{contact.nickname}</span>}
                  </div>
                  <p className="mt-0.5 flex items-center gap-2 truncate text-xs text-muted-foreground">
                    {contact.user_id}{contact.category !== null && <><FolderOpen className="size-3.5" />{groupNames.get(contact.category)}</>}
                  </p>
                </div>
              </button>
              <div className="ml-auto flex items-center gap-1">
                {section === 'friends' && <>
                  <Button size="sm" variant="ghost" disabled={!canEdit || contact.user_id === account.account} onClick={() => open('remark')}><Pencil className="size-3.5" />备注</Button>
                  {grouped.length > 1 && <Button size="sm" variant="ghost" disabled={!canEdit || contact.user_id === account.account} onClick={() => open('move')}><ArrowRightLeft className="size-3.5" />分组</Button>}
                  <Button size="sm" variant="ghost" className="text-destructive" disabled={!canEdit || contact.user_id === account.account} onClick={() => open('delete')}><Trash2 className="size-3.5" />删除</Button>
                </>}
                <Button size="sm" variant="ghost" aria-label="查看资料" onClick={() => open('profile')}><ChevronRight className="size-4" /></Button>
              </div>
            </div>
          })}
          {tab === 'operations' && audit.data?.items.map((op) => <div key={op.id} className="flex flex-wrap items-center gap-3 px-5 py-4">
            <Status value={op.status} /><div className="min-w-40 flex-1">
              <p className="break-all font-medium">{labels[op.operation]} · {op.target}</p>
              <p className="mt-1 break-all text-xs text-muted-foreground">{op.detail}</p>
            </div>
            <div className="text-xs leading-5 text-muted-foreground">{op.actor}<br />{dateLabel(op.created)}</div>
          </div>)}
        </div>}
    </div>
    <div className="flex flex-wrap items-center justify-between gap-2 border-t px-4 py-2 text-xs text-muted-foreground">
      <span>{tab === 'requests' ? '普通好友申请仅在在线时接收。同步可补查近期群申请和可疑申请。' :
        tab === 'friends' ? (snap ? '快照更新于 ' + dateLabel(snap.updated) : '暂未同步') : '仅记录从月璃发起的管理操作'}</span>
      <Pager page={page} pageCount={pages} total={total ?? 0} onChange={setPage} />
    </div>
    </>}
    {modal && <ActionDialog action={modal} account={account} categories={grouped} busy={busy}
      post={post} close={() => { if (!busy) setModal(null) }} />}
  </div>
}

function ActionDialog({ action, account, categories, busy, post, close }: {
  action: Action
  account: Account
  categories: Snapshot['categories']
  busy: boolean
  post: (path: string, body: object) => Promise<void>
  close: () => void
}) {
  const [input, setInput] = useState(action.type === 'remark' ? action.contact.remark : '')
  const [block, setBlock] = useState(false)
  const profile = useResource<Record<string, string | number>>(
    action.type === 'profile' && account.online ? '/api/qq/' + account.account + '/profile/' + action.contact.user_id : '', 0,
  )
  const cancel = <Button variant="secondary" disabled={busy} onClick={close}>取消</Button>
  if ('item' in action) {
    const { item, type } = action
    const path = '/requests/' + item.id
    const approve = type === 'approve'
    const review = type === 'review'
    const title = review ? '核实申请结果' : (approve ? '同意' : '拒绝') + requestTitle(item)
    return <Dialog open onClose={close} title={title} description={'当前账号 ' + account.account}
      footer={review ? <>
        <Button variant="secondary" disabled={busy} onClick={() => void post(path + '/review', { resolved: false })}>确认未处理</Button>
        <Button disabled={busy} onClick={() => void post(path + '/review', { resolved: true })}>确认已处理</Button>
      </> : <>{cancel}<Button variant={approve ? 'primary' : 'danger'} disabled={busy || !account.online} onClick={() => void post(path + '/decision', { approve, reason: approve ? '' : input.trim(), remark: approve ? input.trim() : '' })}>
        {busy ? '正在提交…' : approve ? '确认同意' : '确认拒绝'}</Button></>}>
      <div className="space-y-3 break-all text-sm">
        <p className="font-medium">{item.nickname} {item.user_id || '身份待确认'} {item.group_id && ' · 群 ' + item.group_name + ' ' + item.group_id}</p>
        <p className="rounded-md bg-muted p-3 leading-6">{item.comment || '未填写验证消息'}</p>
        {review ? <p>请先在 QQ 确认实际处理情况。已处理的申请将归档，未处理且没有更新申请的记录将回到待办。核实不会发送审批命令。</p> : <>
          {item.kind === 'doubt' && <p className="text-warning">这条好友申请被标记为可疑，请核对身份后再决定。</p>}
          {item.kind === 'group' && <p>{item.target && '入群对象 ' + item.target + '。'}{item.invitor && '邀请人 ' + item.invitor + '。'}
            {item.sub_type !== 'add' && '同意邀请可能让当前账号加入该群，请先核对群号和入群对象。'}</p>}
          {item.kind === 'group' && !approve && <Input aria-label="拒绝理由" maxLength={100} value={input} onChange={(e) => setInput(e.target.value)} placeholder="拒绝理由（可选）" />}
          {item.kind !== 'group' && approve && <>
            {item.user_id && <Input aria-label="好友备注" placeholder="通过后设置好友备注（可选）" maxLength={60} value={input} onChange={(e) => setInput(e.target.value)} />}
            <p className="text-xs text-muted-foreground">好友关系同步后才会写入备注。此操作不会修改月璃私聊访问名单。</p>
          </>}
        </>}
      </div>
    </Dialog>
  }
  const { type, contact, version } = action
  const id = contact.user_id
  const title = { profile: '好友资料', delete: '删除好友', move: '移动好友分组', remark: '修改好友备注' }[type]
  const valid = type === 'delete' ? input === id : type === 'move' ? !!input : input.trim() !== contact.remark
  const body = type === 'delete' ? { confirm: input, block } : type === 'move' ? { category: Number(input) } : { remark: input.trim() }
  return <Dialog open title={title} onClose={close} description={'当前账号 ' + account.account}
    footer={type === 'profile' ? <Button variant="secondary" onClick={close}>关闭</Button> : <>
      {cancel}<Button variant={type === 'delete' ? 'danger' : 'primary'} disabled={busy || !valid || !account.online}
        onClick={() => void post('/friends/' + id, { op: type, version, ...body })}>
        {busy ? '正在提交…' : type === 'delete' ? block ? '确认删除并拉黑' : '确认删除' : '保存'}
      </Button>
    </>}>
    <div className="space-y-4 text-sm">
      <div className="flex items-center gap-3"><Avatar name={contact.nickname} />
        <div className="min-w-0 break-all"><b>{contact.nickname || '未公开昵称'}</b> {contact.remark && ' · ' + contact.remark}
          <div className="text-muted-foreground">{id}</div></div>
      </div>
      {type === 'profile' && (!account.online ? <p>账号离线，暂时只能查看快照。</p> : profile.error ? <p className="text-destructive">{profile.error}</p> :
        profile.data ? <dl className="grid grid-cols-[5em_1fr] gap-2">{Object.entries(profile.data).filter(([, v]) => v !== '').map(([key, value]) =>
          <div key={key} className="contents"><dt className="text-muted-foreground">{profileLabels[key]}</dt>
            <dd className="break-all">{key === 'sex' ? value === 'male' ? '男' : value === 'female' ? '女' : '未公开' : value}</dd></div>)}</dl> : '正在查询资料…')}
      {type === 'remark' && <Input aria-label="好友备注" placeholder="输入新备注，留空可清除" maxLength={60} value={input} onChange={(e) => setInput(e.target.value)} />}
      {type === 'move' && <Select aria-label="目标分组" className="w-full" value={input} onChange={(e) => setInput(e.target.value)}>
        <option value="">选择目标分组</option>
        {categories.map((c) => <option key={c.id} disabled={c.id === contact.category} value={c.id}>{c.name}{c.id === contact.category && '（当前）'}</option>)}
      </Select>}
      {type === 'delete' && <>
        <p className="flex gap-2 rounded-md bg-destructive-soft p-3 leading-6 text-destructive">
          <CircleAlert className="mt-1 size-4 shrink-0" />此操作会解除真实 QQ 好友关系，无法在月璃中撤销。人物记忆、聊天记录和访问名单将保留。
        </p>
        <label className="flex items-center gap-2"><input type="checkbox" checked={block} onChange={(e) => setBlock(e.target.checked)} />同时加入 QQ 黑名单</label>
        {block && <p className="text-xs text-muted-foreground">月璃会核对好友关系是否解除。请在 QQ 黑名单中确认拉黑结果。</p>}
        <Input aria-label="确认好友 QQ 号" inputMode="numeric" autoComplete="off" value={input} placeholder={'输入对方 QQ 号 ' + id + ' 确认'} onChange={(e) => setInput(e.target.value)} />
      </>}
    </div>
  </Dialog>
}
