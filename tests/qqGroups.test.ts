import { describe, expect, it } from 'vitest'

import { canRecall, durationSeconds, filterGroups, filterMembers, joinFields, kickLabel } from '../webui/src/features/qq/groups'
import type { Group, GroupSnapshot, Member } from '../webui/src/features/qq/groups'

describe('QQ 群管理', () => {
  it('区分移出权限未确认、关闭、每日上限和不限额', () => {
    const data = { kick: true, daily: 0, recall: false, verify: false, error: '' }
    expect(kickLabel(data)).toBe('已开启，每日不限')
    expect(kickLabel({ ...data, daily: 10 })).toBe('已开启，每日上限 10 人')
    expect(kickLabel({ ...data, kick: false })).toBe('已关闭')
    expect(kickLabel({ ...data, kick: null })).toBe('未确认')
  })

  it('按群号、名称和备注查群', () => {
    const groups: Group[] = [{ group_id: '67890', name: '星空 Club', remark: '读书会', count: 1,
      capacity: 200, created: 0, level: 0, description: '', memo: '', whole: false }]
    for (const word of [' 678 ', 'club', '读书会']) expect(filterGroups(groups, word)).toEqual(groups)
    expect(filterGroups(groups, '999')).toEqual([])
  })

  it('成员搜索可以叠加角色和禁言状态，过期后自动移出禁言列表', () => {
    const member: Member = { user_id: '34567', role: 'member', nickname: 'Alice', card: '小林', title: '天文爱好者',
      muted_until: 999, mute_known: true, joined: 0, last_sent: 0, manageable: true, level: '1', robot: false }
    const list: Member[] = [member, { ...member, user_id: '12345', role: 'admin', muted_until: 0 }]
    for (const word of ['345', 'alice', '小林', '天文']) {
      expect(filterMembers(list, word, 'muted', 998)).toEqual([member])
      expect(filterMembers(list, word, 'muted', 999)).toEqual([])
    }
    expect(filterMembers(list, '12345', 'admin', 0)).toEqual([list[1]])
    expect(filterMembers(list, '12345', 'member', 0)).toEqual([])
  })

  it('按秒换算禁言时长，拒绝零、负数、小数和超限值', () => {
    expect(durationSeconds('1', 1)).toBe(1)
    expect(durationSeconds('10', 60)).toBe(600)
    expect(durationSeconds('30', 86400)).toBe(2592000)
    expect(durationSeconds('31', 86400)).toBe(0)
    for (const value of ['0', '-1', '1.1', 'NaN', '1e3', '']) expect(durationSeconds(value, 60)).toBe(0)
  })
})

describe('群设置与消息操作', () => {
  it('切换入群方式时只保留该方式需要的问题和答案', () => {
    expect(joinFields(4, ' 题目 ', ' 答案 ')).toEqual({ mode: 4, question: '题目', answer: '答案' })
    expect(joinFields(5, '题目', '答案')).toEqual({ mode: 5, question: '题目', answer: '' })
    for (const mode of [1, 2, 3]) expect(joinFields(mode, '题目', '答案')).toEqual({ mode, question: '', answer: '' })
  })

  it('撤回他人消息同时检查层级和管理员权限', () => {
    const group = { role: 'admin', permissions: { recall: null }, members: [
      { user_id: '10000', manageable: true }, { user_id: '20000', manageable: false },
    ] } as GroupSnapshot
    expect(canRecall(group, '30000', '10000')).toBe(false)
    group.permissions.recall = true
    expect(canRecall(group, '30000', '10000')).toBe(true)
    expect(canRecall(group, '30000', '20000')).toBe(false)
    expect(canRecall(group, '30000', '40000')).toBe(false)
    group.role = 'member'
    expect(canRecall(group, '30000', '10000')).toBe(false)
    expect(canRecall(group, '30000', '30000')).toBe(true)
    group.role = 'unknown'
    expect(canRecall(group, '30000', '30000')).toBe(false)
  })
})
