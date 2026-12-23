import { useRef, useState, type ReactNode } from 'react'

import { Button, Dialog, Input, Select, Textarea } from '@/components/ui'
import { joinFields, modes, policies, roles, ruleLabels } from './groups'
import type { AdminRights, GroupMessage, GroupSnapshot, Member, Notice, Rule, Rules } from './groups'
import { labels } from './model'

export type Edit =
  | { op: 'name' | 'remark'; value: string }
  | { op: 'portrait' | 'publish' }
  | { op: 'title' | 'card'; member: Member; value: string }
  | { op: 'promote' | 'demote'; member: Member }
  | { op: 'permissions'; key: 'kick' | 'recall'; member: Member; rights: AdminRights }
  | { op: 'receive'; member: Member; rights: AdminRights }
  | { op: 'join' | 'invite' | Rule; rules: Rules }
  | { op: 'remove_notice'; notice: Notice }
  | { op: 'recall' | 'feature' | 'unfeature'; message: GroupMessage }

const flags = { pinned: '置顶', newcomers: '新成员公告', popup: '弹窗提醒', confirm_read: '需要确认收到', edit_card: '引导修改名片' }
type Flag = keyof typeof flags
const limits = [5, 10, 20, 50, 100, 200, 0]

function Picture({ onChange }: { onChange: (value: string | null) => void }) {
  const [preview, setPreview] = useState('')
  const [error, setError] = useState('')
  const input = useRef<HTMLInputElement>(null)
  function select(file?: File) {
    setPreview('')
    setError('')
    onChange(file ? null : '')
    if (!file) return
    if (file.size > 524288 || !file.size || !['image/jpeg', 'image/png', 'image/webp'].includes(file.type)) {
      setError('图片格式或大小不符合要求')
      return
    }
    const reader = new FileReader()
    reader.onload = () => {
      if (input.current?.files?.[0] !== file) return
      const url = String(reader.result)
      setPreview(url)
      onChange(url.slice(url.indexOf(',') + 1))
    }
    reader.onerror = () => { if (input.current?.files?.[0] === file) setError('无法读取图片，请重新选择') }
    reader.readAsDataURL(file)
  }
  return <div className="space-y-2">
    <label className="block text-xs text-muted-foreground">静态 PNG、JPEG 或 WebP，最大 512 KB 和 800 万像素
      <input type="file" ref={input} className="mt-2 block w-full file:mr-2 file:cursor-pointer file:rounded-md file:bg-muted file:px-3 file:py-2"
        accept="image/png,image/jpeg,image/webp" onChange={(e) => select(e.target.files?.[0])} />
    </label>
    {error && <p role="alert" className="text-destructive">{error}</p>}
    {preview && <img className="max-h-32 rounded-lg object-contain" alt="待提交图片" src={preview} />}
    {(preview || error) && <Button variant="ghost" size="sm" onClick={() => {
      if (input.current) input.current.value = ''
      select()
    }}>移除图片</Button>}
  </div>
}

/** 每次仅编辑一项。确认目标和资源版本均取自打开对话框时的记录。 */
export function GroupEditDialog({ edit, snapshot, account, close, disabled, busy, submit }: {
  edit: Edit; snapshot: GroupSnapshot; account: string; close: () => void; disabled: boolean; busy: boolean
  submit: (body: object) => Promise<void>
}) {
  const { op } = edit
  const { group } = snapshot
  const member = 'member' in edit ? edit.member : undefined
  const rules = 'rules' in edit ? edit.rules : undefined
  const [value, setValue] = useState('value' in edit ? edit.value : '')
  const [confirm, setConfirm] = useState('')
  const [mode, setMode] = useState(rules?.mode ?? 0)
  const [policy, setPolicy] = useState<string>(rules?.invite ?? '')
  const [question, setQuestion] = useState(rules?.mode === 4 || rules?.mode === 5 ? rules.question : '')
  const [answer, setAnswer] = useState('')
  const [image, setImage] = useState<string | null>('')
  const [options, setOptions] = useState({ pinned: false, popup: false, newcomers: false, confirm_read: false, edit_card: false })
  const [quota, setQuota] = useState(edit.op === 'permissions' && edit.rights.kick ? edit.rights.daily ?? -1 : -1)
  const title = labels['group.' + op]
  let target = ''
  let valid = true
  let body: object = { op }
  let form: ReactNode
  let danger = false
  if ('value' in edit) {
    body = { op, value: value.trim(), user: member?.user_id }
    valid = value.trim() !== edit.value && (op !== 'name' || !!value.trim())
    form = <label className="block space-y-2">
      <span>{op === 'name' ? '新群名称' : '新内容，留空可清除'}</span>
      <Input aria-label={title} value={value} maxLength={member ? 60 : 100} onChange={(e) => setValue(e.target.value)} />
      <span className="block text-xs text-muted-foreground">原内容为 {edit.value || '空'}{op === 'remark' && ' · 仅当前账号可见'}</span>
    </label>
  } else if (op === 'portrait') {
    valid = !!image
    body = { op, image }
    form = <><p>更换后全群可见，请在 QQ 中核对最终头像。</p><Picture onChange={setImage} /></>
  } else if (op === 'publish') {
    valid = !!value.trim() && image !== null
    body = { op, content: value.trim(), image: image || undefined, ...options }
    form = <>
      <Textarea aria-label="公告正文" rows={5} maxLength={3000} placeholder="输入群公告正文" value={value} onChange={(e) => setValue(e.target.value)} />
      <Picture onChange={setImage} />
      <div className="flex flex-wrap gap-3">{(Object.keys(flags) as Flag[]).map((key) => <label className="flex items-center gap-1.5" key={key}>
        <input type="checkbox" checked={options[key]} onChange={(e) => setOptions({ ...options, [key]: e.target.checked })} />{flags[key]}
      </label>)}</div>
    </>
  } else if ('notice' in edit) {
    const n = edit.notice
    target = group.group_id
    body = { op, revision: n.revision, notice_id: n.id, confirm }
    danger = true
    form = <><p>删除后无法恢复。发布者 QQ {n.user} · 编号 {n.id}</p><p className="whitespace-pre-wrap">{n.content} {n.images > 0 && '（含图片）'}</p></>
  } else if ('message' in edit) {
    const m = edit.message
    body = { op, message_id: m.id, revision: m.revision }
    danger = op === 'recall'
    form = <><p>{m.name} · QQ {m.user} · 消息编号 {m.id}</p>
      <p className="whitespace-pre-wrap">{m.content || '[请在 QQ 中查看]'}</p>
      {danger && <p className="text-warning">撤回后无法恢复。能否撤回取决于 QQ 的时限和权限，请在 QQ 中核实。</p>}
      {op === 'unfeature' && <p>仅从精华列表移除，原消息会保留。</p>}</>
  } else if ('rules' in edit) {
    const rule = edit.op
    target = group.group_id
    const base = { op, revision: edit.rules.revision, confirm }
    if (rule === 'join') {
      const fields = joinFields(mode, question, answer)
      body = { ...base, ...fields }
      valid = (mode !== edit.rules.mode || fields.question !== edit.rules.question || mode === 4)
        && (mode < 4 || !!fields.question) && (mode !== 4 || !!fields.answer)
      form = <>
        <Select className="w-full" aria-label="入群方式" value={mode} onChange={(e) => { setMode(Number(e.target.value)); setAnswer('') }}>
          {Object.entries(modes).map(([key, label]) => <option key={key} value={key}>{label}</option>)}
        </Select>
        {mode >= 4 && <Input aria-label="入群问题" placeholder="入群问题" maxLength={120} value={question} onChange={(e) => setQuestion(e.target.value)} />}
        {mode === 4 && <Input type="password" autoComplete="new-password" aria-label="正确答案" placeholder="重新填写正确答案" maxLength={120}
          value={answer} onChange={(e) => setAnswer(e.target.value)} />}
      </>
    } else if (rule === 'invite') {
      body = { ...base, policy }
      valid = !!policy && policy !== edit.rules.invite
      form = <Select className="w-full" aria-label="成员邀请" value={policy} onChange={(e) => setPolicy(e.target.value)}>
        {Object.entries(policies).map(([key, label]) => <option key={key} value={key}>{label}</option>)}
      </Select>
    } else {
      body = { ...base, enable: !edit.rules[rule] }
      form = <p>将{edit.rules[rule] ? '关闭' : '开启'}「{ruleLabels[rule]}」。</p>
    }
  } else if ('member' in edit) {
    target = edit.member.user_id
    const base = { op, user: target, confirm }
    if (edit.op === 'permissions' && edit.key === 'kick') {
      const enabled = quota >= 0
      valid = (quota === -2 || limits.includes(quota)) && (enabled !== edit.rights.kick || (enabled && quota !== edit.rights.daily))
      body = { ...base, revision: edit.rights.revision, kick: enabled, daily: enabled ? quota : undefined }
      form = <Select className="w-full" aria-label="移出成员权限" value={quota} onChange={(e) => setQuota(Number(e.target.value))}>
        <option disabled value="-1">请选择移出成员权限</option>
        <option value="-2">禁止移出成员</option>
        {limits.map((n) => <option key={n} value={n}>{n ? '每日最多移出 ' + n + ' 人' : '允许移出，每日不限'}</option>)}
      </Select>
    } else if ('rights' in edit) {
      const receive = op === 'receive'
      const enable = !(receive ? edit.rights.receive : edit.rights.recall)
      body = { ...base, revision: edit.rights.revision, [receive ? 'enable' : 'recall']: enable }
      form = <p>将{enable ? '允许' : '禁止'}这名管理员{receive ? '接收入群验证' : '撤回成员消息'}。</p>
    } else {
      danger = op === 'demote'
      body = base
      form = <p>{danger ? '将取消该成员的管理员身份及相关管理权限。' : '将授予该成员管理员身份。生效后可单独调整权限。'}</p>
    }
  }
  return <Dialog open title={title} onClose={close} description={'当前账号 ' + account + ' · ' + roles[snapshot.role]}
    footer={<>
      <Button variant="secondary" disabled={busy} onClick={close}>取消</Button>
      <Button variant={danger ? 'danger' : 'primary'} disabled={disabled || !valid || (!!target && confirm !== target)}
        onClick={() => void submit(body)}>{busy ? '正在核实…' : '确认' + title}</Button>
    </>}>
    <div className="space-y-4 text-sm break-all">
      <div className="space-y-1 rounded-lg bg-muted px-3 py-2.5">
        <p>{group.name} · 群号 {group.group_id}</p>
        {member && <p>{member.card || member.nickname} · QQ {member.user_id} · {roles[member.role]}</p>}
      </div>
      {form}
      {target && <label className="block space-y-2"><span>请输入{member ? '目标 QQ 号' : '群号'} {target} 确认</span>
        <Input inputMode="numeric" value={confirm} maxLength={16} onChange={(e) => setConfirm(e.target.value)} /></label>}
    </div>
  </Dialog>
}
