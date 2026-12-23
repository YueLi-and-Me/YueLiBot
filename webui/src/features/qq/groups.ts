export type Role = 'owner' | 'admin' | 'member' | 'unknown'
export type Group = {
  group_id: string
  name: string
  remark: string
  count: number
  capacity: number
  created: number
  level: number
  description: string
  memo: string
  whole: boolean | null
}
export type Member = {
  user_id: string
  nickname: string
  card: string
  role: Role
  title: string
  level: string
  joined: number
  last_sent: number
  muted_until: number
  mute_known: boolean
  manageable: boolean
  robot: boolean
}
export type Permissions = {
  kick: boolean | null
  daily: number | null
  recall: boolean | null
  verify: boolean | null
  error: string
}
export type GroupSnapshot = {
  group: Group
  members: Member[]
  role: Role
  permissions: Permissions
  updated: number
  version: string
}

export function permissionLabel(value: boolean | null) {
  return value === null ? '未确认' : value ? '已开启' : '已关闭'
}

export function kickLabel({ kick, daily }: Permissions) {
  if (!kick || daily === null) return permissionLabel(kick)
  return daily === 0 ? '已开启，每日不限' : '已开启，每日上限 ' + daily + ' 人'
}
export type GroupList = { groups: Group[]; updated: number }
export type GroupAction =
  | { op: 'whole_on' | 'whole_off' | 'info' }
  | { op: 'mute' | 'unmute' | 'kick' | 'profile'; member: Member }

export const roles = { owner: '群主', admin: '管理员', member: '普通成员', unknown: '身份待确认' }
export const groupActions = {
  info: '群资料', profile: '成员资料', mute: '禁言成员', unmute: '解除禁言',
  kick: '移出群聊', whole_on: '开启全员禁言', whole_off: '解除全员禁言',
}

export function filterGroups(items: Group[], query: string) {
  const q = query.trim().toLowerCase()
  return items.filter((item) => [item.name, item.remark, item.group_id].some((v) => v.toLowerCase().includes(q)))
}

export function filterMembers(items: Member[], query: string, filter: string, now: number) {
  const q = query.trim().toLowerCase()
  return items.filter((m) =>
    (!filter || (filter === 'muted' ? m.muted_until > now : m.role === filter))
    && [m.user_id, m.nickname, m.card, m.title].some((v) => v.toLowerCase().includes(q)),
  )
}

export function durationSeconds(input: string, unit: number) {
  if (!/^[1-9][0-9]*$/.test(input)) return 0
  const seconds = Number(input) * unit
  return Number.isSafeInteger(seconds) && seconds <= 2592000 ? seconds : 0
}

export const ruleLabels = {
  history: '新成员查看历史消息', keyword: '通过关键词搜索群', code: '通过群号搜索群',
  robot: '允许添加机器人', examine: '添加机器人需要审核',
  album: '成员上传群相册', temporary: '成员发起临时会话', create: '成员发起群聊',
}
export const modes: Record<number, string> = {
  1: '允许任何人加入', 2: '需要管理员审核', 3: '禁止加入', 4: '答对问题自动加入', 5: '回答问题后由管理员审核',
}
export const policies = {
  disabled: '禁止成员邀请', require_approval: '邀请需要审核', no_approval: '邀请无需审核',
  no_approval_under_100: '不足 100 人时邀请无需审核',
}
export type Rule = keyof typeof ruleLabels
export type Rules = Record<Rule, boolean | null> & {
  mode: number | null; question: string; answer_set: boolean; invite: keyof typeof policies | null; revision: string
}
export type AdminRights = Pick<Permissions, 'kick' | 'daily' | 'recall'> & { receive: boolean | null; revision: string }
type Content = { revision: string; user: string; time: number; content: string }
export type Notice = Content & { id: string; images: number; pinned: boolean; newcomers: boolean; reads: number }
export type GroupMessage = Content & { id: number; name: string; operator: string }

export function canRecall(snapshot: GroupSnapshot, account: string, sender: string) {
  if (snapshot.role === 'unknown') return false
  if (account === sender) return true
  return (snapshot.role === 'owner' || (snapshot.role === 'admin' && snapshot.permissions.recall === true))
    && snapshot.members.some((member) => member.user_id === sender && member.manageable)
}

export function joinFields(mode: number, question: string, answer: string) {
  return {
    mode, question: mode === 4 || mode === 5 ? question.trim() : '',
    answer: mode === 4 ? answer.trim() : '',
  }
}
