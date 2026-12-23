import { ArrowLeft, ChevronRight, ImagePlus, Megaphone, Star } from 'lucide-react'
import { useEffect, useState, type ReactNode } from 'react'

import { Button, Input } from '@/components/ui'
import { useAuth } from '@/hooks/use-auth'
import { apiMutate, UnauthorizedError } from '@/lib/api'
import { GroupEditDialog, type Edit } from './GroupEditDialog'
import { canRecall, modes, permissionLabel, policies, roles, ruleLabels } from './groups'
import type { AdminRights, GroupMessage, GroupSnapshot, Member, Notice, Rule, Rules } from './groups'
import { dateLabel } from './model'

export const toolPages = [
  ['members', '成员'], ['profile', '群资料'], ['notices', '公告'], ['messages', '消息与精华'], ['settings', '入群设置'],
] as const
export type ToolPage = typeof toolPages[number][0]

type Props = {
  account: string; snapshot: GroupSnapshot; path: string; page: ToolPage; memberId: string
  showEssence: boolean; setShowEssence: (show: boolean) => void
  back: () => void; live: boolean; busy: boolean; disabled: boolean; submit: (body: object) => Promise<void>
}
type Context = Props & { edit: (value: Edit) => void; manager: boolean; owner: boolean }

/** 仅在打开对应视图时取数。切换账号、群或版本会卸载旧视图，丢弃迟到的响应。 */
function Resource<T>({ ctx, section, anchor, children }: {
  ctx: Context; section: string; anchor?: number; children: (data: T) => ReactNode
}) {
  const { path, snapshot, memberId } = ctx
  const { handleUnauthorized } = useAuth()
  const [data, setData] = useState<T>()
  const [error, setError] = useState('')
  useEffect(() => {
    let active = true
    apiMutate<T>(path + '/inspect', 'POST', {
      version: snapshot.version, section, user: memberId || undefined, anchor,
    }).then((result) => { if (active) setData(result) }).catch((err) => {
      if (!active) return
      if (err instanceof UnauthorizedError) handleUnauthorized(err)
      else setError(err instanceof Error ? err.message : '读取失败')
    })
    return () => { active = false }
  }, [path, snapshot.version, memberId, section, anchor, handleUnauthorized])
  if (error) return <p className="p-4 text-warning" role="alert">{error}　请刷新当前群。</p>
  if (!data) return <p className="p-4 text-muted-foreground" role="status">正在读取…</p>
  return children(data)
}

function Row({ label, value, action, hint }: { label: string; value: string; action?: () => void; hint?: string }) {
  return <div className="flex items-center justify-between gap-3 border-b border-border-subtle py-3.5">
    <div className="min-w-0 space-y-1">
      <div className="font-medium">{label}</div>
      <div className="break-all whitespace-pre-wrap text-muted-foreground">{value || '未设置'}</div>
      {hint && <div className="text-xs text-subtle-foreground">{hint}</div>}
    </div>
    {action && <Button variant="ghost" size="sm" className="shrink-0" aria-label={'修改' + label} onClick={action}>
      修改<ChevronRight className="size-3.5" />
    </Button>}
  </div>
}

function Profile({ ctx }: { ctx: Context }) {
  const { snapshot: { group }, edit, manager } = ctx
  return <>
    <div className="flex flex-wrap items-center justify-between gap-2 border-b py-4">
      <div className="flex items-center gap-3">
        <span className="rounded-xl bg-primary-soft p-3 text-primary-strong"><ImagePlus className="size-5" /></span>
        <div><b>群头像</b><p className="mt-1 text-xs text-muted-foreground">当前头像请在 QQ 中查看</p></div>
      </div>
      {manager && <Button size="sm" variant="secondary" onClick={() => edit({ op: 'portrait' })}>更换头像</Button>}
    </div>
    <Row label="群名称" value={group.name} action={manager ? () => edit({ op: 'name', value: group.name }) : undefined} />
    <Row label="群备注" hint="仅对当前账号可见" value={group.remark} action={() => edit({ op: 'remark', value: group.remark })} />
    <Row label="群介绍" value={group.description} />
    <Row label="群备忘录" value={group.memo} />
  </>
}

function MemberSettings({ ctx, member }: { ctx: Context; member?: Member }) {
  const { owner, edit, account, back } = ctx
  const self = member?.user_id === account
  return <>
    <Button variant="ghost" size="sm" className="my-2" onClick={back}><ArrowLeft className="size-4" />返回成员列表</Button>
    {!member ? <p>成员已不在本群。</p> : <>
      <div className="rounded-lg bg-muted p-3 break-all">{member.nickname} · QQ {member.user_id} · {roles[member.role]}</div>
      {(member.manageable || self) && <Row label="群名片" value={member.card}
        action={() => edit({ op: 'card', member, value: member.card })} />}
      {owner && member.role !== 'unknown' && <Row label="专属头衔" value={member.title}
        action={() => edit({ op: 'title', member, value: member.title })} />}
      {owner && member.manageable && <>
        <Row label="管理员身份" value={roles[member.role]}
          action={() => edit({ op: member.role === 'admin' ? 'demote' : 'promote', member })} />
        {member.role === 'admin' && <Resource<AdminRights> ctx={ctx} section="permissions">{(rights) => <>
          <Row label="撤回成员消息" value={permissionLabel(rights.recall)}
            action={rights.recall === null ? undefined : () => edit({ op: 'permissions', key: 'recall', rights, member })} />
          <Row label="移出成员" value={permissionLabel(rights.kick)}
            hint={rights.kick ? rights.daily === null ? '每日上限未确认' : rights.daily ? '每日上限 ' + rights.daily + ' 人' : '每日不限' : ''}
            action={rights.kick === null ? undefined : () => edit({ op: 'permissions', key: 'kick', rights, member })} />
          <Row label="接收入群验证" value={permissionLabel(rights.receive)}
            action={rights.receive === null ? undefined : () => edit({ op: 'receive', rights, member })} />
        </>}</Resource>}
      </>}
    </>}
  </>
}

function Settings({ ctx }: { ctx: Context }) {
  const { edit, manager, owner } = ctx
  if (!manager) return <p className="py-5 text-muted-foreground">仅群主和管理员可以查看群设置。</p>
  return <Resource<Rules> ctx={ctx} section="settings">{(rules) => <>
    <Row label="入群方式" value={rules.mode ? modes[rules.mode] ?? '未确认' : '未确认'}
      hint={rules.mode === 4 || rules.mode === 5 ? rules.question + (rules.answer_set ? ' · 答案已隐藏' : '') : ''}
      action={rules.mode ? () => edit({ op: 'join', rules }) : undefined} />
    <Row label="成员邀请" value={rules.invite ? policies[rules.invite] : '未确认'}
      action={rules.invite ? () => edit({ op: 'invite', rules }) : undefined} />
    {(Object.keys(ruleLabels) as Rule[]).map((op) => {
      const locked = !owner && ['album', 'create', 'temporary'].includes(op)
      return <Row key={op} label={ruleLabels[op]} value={permissionLabel(rules[op])} hint={locked ? '仅群主可改' : ''}
        action={locked || rules[op] === null ? undefined : () => edit({ op, rules })} />
    })}
  </>}</Resource>
}

function Notices({ ctx }: { ctx: Context }) {
  const { manager, edit } = ctx
  return <>
    <div className="flex items-center justify-between gap-3 border-b py-3">
      <strong className="flex items-center gap-2"><Megaphone className="size-4 text-primary-strong" />群公告</strong>
      {manager && <Button size="sm" onClick={() => edit({ op: 'publish' })}>发布公告</Button>}
    </div>
    <Resource<{ items: Notice[] }> ctx={ctx} section="notices">{({ items }) => <>
      {!items.length && <p className="py-6 text-center text-muted-foreground">暂无群公告</p>}
      {items.map((notice) => <article key={notice.id} className="space-y-2 border-b border-border-subtle py-4">
        <div className="flex flex-wrap items-center gap-2 text-xs text-muted-foreground">
          {notice.pinned && <b className="rounded bg-primary-soft px-1.5 py-1 text-primary-strong">置顶</b>}
          {notice.newcomers && <b>新成员公告</b>}QQ {notice.user} · {notice.time ? dateLabel(notice.time) : '时间未知'}
        </div>
        <p className="leading-6 break-all whitespace-pre-wrap">{notice.content}</p>
        <div className="flex items-center justify-between text-xs text-muted-foreground">
          <span>{notice.reads} 人已读{notice.images > 0 && ' · ' + notice.images + ' 张图片，请在 QQ 中查看'}</span>
          {manager && <Button variant="ghost" className="text-destructive" size="sm" onClick={() => edit({ op: 'remove_notice', notice })}>删除公告</Button>}
        </div>
      </article>)}
    </>}</Resource>
  </>
}

function Messages({ ctx }: { ctx: Context }) {
  const { snapshot, account, manager, edit } = ctx
  const { showEssence: saved, setShowEssence: setSaved } = ctx
  const [anchors, setAnchors] = useState<number[]>([])
  const [query, setQuery] = useState('')
  const section = saved ? 'essence' : 'messages'
  const anchor = saved ? undefined : anchors.at(-1)
  const search = query.trim().toLowerCase()
  return <>
    <div className="flex flex-wrap items-center gap-2 border-b py-3">
      <Button aria-pressed={!saved} variant={saved ? 'ghost' : 'secondary'} size="sm" onClick={() => setSaved(false)}>最近消息</Button>
      <Button aria-pressed={saved} variant={saved ? 'secondary' : 'ghost'} size="sm" onClick={() => setSaved(true)}><Star className="size-3.5" />精华消息</Button>
      <Input type="search" placeholder="搜索本页内容、成员或编号" aria-label="搜索本页消息" className="min-w-44 flex-1" value={query} onChange={(e) => setQuery(e.target.value)} />
    </div>
    <Resource<{ items: GroupMessage[]; older?: boolean }> ctx={ctx} key={section + anchor} section={section} anchor={anchor}>{({ items, older }) => {
      const last = items.at(-1)
      const visible = items.filter((m) => [m.content, m.name, m.user, String(m.id)].some((v) => v.toLowerCase().includes(search)))
      return <>
        {!visible.length && <p className="py-8 text-center text-muted-foreground">{search ? '本页没有匹配的消息' : saved ? '暂无精华消息' : '暂无消息'}</p>}
        {visible.map((m) => <article key={m.id} className="space-y-2 border-b border-border-subtle py-3">
          <div className="flex flex-wrap items-center gap-2 text-xs text-muted-foreground">
            <b className="text-foreground">{m.name || m.user}</b>QQ {m.user} · {m.time ? dateLabel(m.time) : '时间未知'}
          </div>
          <p className="leading-6 break-all whitespace-pre-wrap">{m.content || '[请在 QQ 中查看]'}</p>
          <div className="flex flex-wrap items-center gap-1">
            <span className="mr-auto text-xs text-subtle-foreground">编号 {m.id}{m.operator && ' · ' + m.operator + ' 设置'}</span>
            {manager && <Button size="sm" variant="ghost" onClick={() => edit({ op: saved ? 'unfeature' : 'feature', message: m })}>
              {saved ? '移出精华' : '设为精华'}</Button>}
            {!saved && canRecall(snapshot, account, m.user) && <Button size="sm" variant="ghost" className="text-destructive"
              onClick={() => edit({ op: 'recall', message: m })}>撤回</Button>}
          </div>
        </article>)}
        {!saved && (anchors.length > 0 || older) && <div className="flex justify-center gap-3 py-3">
          <Button variant="ghost" size="sm" disabled={!anchors.length} onClick={() => setAnchors(anchors.slice(0, -1))}>上一页</Button>
          <Button variant="ghost" size="sm" disabled={!older || !last || anchors.includes(last.id)}
            onClick={() => last && setAnchors([...anchors, last.id])}>更早消息</Button>
        </div>}
      </>
    }}</Resource>
  </>
}

export function GroupTools(props: Props) {
  const [pending, edit] = useState<Edit | null>(null)
  const { snapshot, memberId, live, page, busy, disabled, submit, account } = props
  const ctx = { ...props, manager: ['owner', 'admin'].includes(snapshot.role), owner: snapshot.role === 'owner', edit }
  if (!live) return <p className="p-5 text-muted-foreground">请等待当前群同步完成，并确认账号在线且群内身份有效。</p>
  return <div className="min-h-0 flex-1 overflow-y-auto px-3 pb-4 sm:px-5">
    {memberId ? <MemberSettings ctx={ctx} member={snapshot.members.find((m) => m.user_id === memberId)} />
      : page === 'profile' ? <Profile ctx={ctx} /> : page === 'settings' ? <Settings ctx={ctx} />
        : page === 'notices' ? <Notices ctx={ctx} /> : <Messages ctx={ctx} />}
    {pending && <GroupEditDialog edit={pending} account={account} snapshot={snapshot} disabled={disabled}
      busy={busy} close={() => { if (!busy) edit(null) }} submit={submit} />}
  </div>
}
