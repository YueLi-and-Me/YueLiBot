import { describe, expect, it } from 'vitest'

import { filterContacts, requestTitle, states } from '../webui/src/features/qq/model'
import type { Application } from '../webui/src/features/qq/model'

describe('QQ 管理', () => {
  const contacts = [
    { user_id: '12345', nickname: 'Alice', remark: '好友甲', category: 0 },
    { user_id: '22345', nickname: '雨', remark: '好友乙', category: 5 },
    { user_id: '33333', nickname: '小云', remark: '', category: null },
  ]

  it('分组 0 可与昵称、备注和账号搜索组合，搜索不修改快照', () => {
    expect(filterContacts(contacts, '0', '好友')).toEqual([contacts[0]])
    expect(filterContacts(contacts, '0', ' alice ')).toEqual([contacts[0]])
    expect(filterContacts(contacts, '5', '12345')).toEqual([])
    expect(filterContacts(contacts, '', '333')).toEqual([contacts[2]])
    expect(filterContacts(contacts, '', '  ')).toEqual(contacts)
  })

  it('区分申请、邀请和无法判断类型的群系统消息', () => {
    const title = (kind: Application['kind'], sub_type = '') => requestTitle({ kind, sub_type })
    expect(title('group', 'invite')).toBe('群邀请')
    expect(title('group', 'add')).toBe('入群申请')
    expect(title('group')).toBe('群申请或邀请')
    expect(title('doubt')).toBe('可疑好友申请')
    expect(title('friend')).toBe('好友申请')
    expect(states.unknown).toBe('结果待核实')
  })
})
