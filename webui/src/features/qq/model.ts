/** QQ 管理页面的数据均以登录账号为边界，申请原始标识只留在后端。 */
export type Account = {
  account: string
  name: string
  adapter: string
  online: boolean
  busy: boolean
  pending: number
  errors: Record<string, string>
  syncing: string[]
  refreshed: Record<string, number>
}

export type Contact = {
  user_id: string
  nickname: string
  remark: string
  category: number | null
}

export type Snapshot = {
  friends: Contact[]
  categories: Array<{ id: number; name: string }>
  version: string
  updated: number
}

export type Application = {
  id: string
  kind: 'friend' | 'doubt' | 'group'
  user_id: string
  nickname: string
  received: number
  comment: string
  status: 'pending' | 'processing' | 'approved' | 'rejected' | 'external' | 'unknown' | 'superseded'
  reason: string
  group_id: string
  group_name: string
  sub_type: string
  source: string
  invitor: string
  target: string
}

export type Operation = {
  id: string
  operation: string
  actor: string
  target: string
  created: number
  status: 'processing' | 'acknowledged' | 'success' | 'failed' | 'unknown'
  detail: string
}

export type Result<T> = { total: number; items: T[] }
export type Tab = 'requests' | 'friends' | 'groups' | 'operations'

export const states = {
  pending: '待处理', processing: '处理中', approved: '已同意', rejected: '已拒绝',
  external: '已在其他端处理', unknown: '结果待核实', superseded: '有更新的申请',
  acknowledged: '协议端已确认', success: '成功', failed: '失败',
}

export const labels: Record<string, string> = {
  'social.literal': '原话发送', 'social.relay': '代为转述', 'social.greet': '主动问候',
  'social.chat': '主动搭话', 'social.ask': '代为询问', 'social.report': '委托反馈',
  remark: '修改备注', move: '移动分组', delete: '删除好友', block: '删除并拉黑', review: '人工核实',
  'friend.approved': '同意好友申请', 'friend.rejected': '拒绝好友申请',
  'doubt.approved': '同意可疑好友申请', 'doubt.rejected': '拒绝可疑好友申请',
  'group.kick': '移出群聊', 'group.kick_reject': '移出并拒绝再次申请',
  'group.mute': '成员禁言', 'group.unmute': '解除禁言',
  'group.whole_on': '开启全员禁言', 'group.whole_off': '解除全员禁言',
  'group.name': '修改群名', 'group.remark': '修改群备注', 'group.portrait': '修改群头像',
  'group.card': '修改群名片', 'group.title': '设置专属头衔', 'group.promote': '设为管理员', 'group.demote': '取消管理员',
  'group.permissions': '调整管理员权限', 'group.receive': '管理员接收验证',
  'group.publish': '发布群公告', 'group.remove_notice': '删除群公告', 'group.recall': '撤回消息',
  'group.feature': '设为精华', 'group.unfeature': '移出精华', 'group.join': '入群方式', 'group.invite': '邀请策略',
  'group.history': '历史消息可见性', 'group.keyword': '关键词搜索', 'group.code': '群号搜索',
  'group.robot': '添加机器人', 'group.examine': '机器人审核', 'group.album': '成员上传群相册',
  'group.temporary': '成员临时会话', 'group.create': '成员发起群聊',
  'group.approved': '同意群申请或邀请', 'group.rejected': '拒绝群申请或邀请',
}

export function requestTitle(item: Pick<Application, 'kind' | 'sub_type'>) {
  if (item.kind === 'friend') return '好友申请'
  if (item.kind === 'doubt') return '可疑好友申请'
  if (item.sub_type === 'invite') return '群邀请'
  if (item.sub_type === 'add') return '入群申请'
  return '群申请或邀请'
}

export function filterContacts(contacts: Contact[], category: string, search: string) {
  const needle = search.trim().toLowerCase()
  return contacts.filter((item) =>
    (!category || String(item.category) === category)
    && [item.user_id, item.nickname, item.remark].some((field) => field.toLowerCase().includes(needle)),
  )
}

export function dateLabel(seconds: number) {
  return new Date(seconds * 1000).toLocaleString('zh-CN', { hour12: false })
}
