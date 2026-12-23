import { describe, expect, it } from 'vitest'

import type { TraceEntry } from '../webui/src/lib/api-types'
import { describeTurn, groupTurns, summarizeTurns } from '../webui/src/features/observe/turn-summary'

function event(kind: string, fields: Partial<TraceEntry> = {}): TraceEntry {
  return { at: 1, seq: 1, kind, streamId: 4, turnId: 9001, ...fields }
}

const input = event('user_input', { personId: 1, messageId: 51, senderDisplayName: '小林' })
const second = event('user_input', { personId: 2, messageId: 52, senderDisplayName: '小林' })
const final = event('llm_final', { text: '模型原始输出' })
const sent = event('stage', { stage: 'replied' })
const gated = event('stage', { stage: 'gated' })
const decision = (action: string) =>
  event('action_decision', {
    eventStatus: 'committed',
    decision: { action, targetMessageIds: [52], reply: { text: '已确认的正文' } },
  })

describe('会话观察的处理批次与回应', () => {
  it('编号不连续时按实际批次分组，跨会话重号分开，无编号的旁听不计入', () => {
    const groups = groupTurns(
      [
        input,
        sent,
        event('stage', { streamId: 5 }),
        event('observation', { turnId: null }),
        event('user_input', { turnId: 9555 }),
      ],
      'all',
    )
    expect(groups.map((group) => group.key)).toEqual(['4:9555', '5:9001', '4:9001'])
  })

  it('同名合批保留每条原话和消息目标，按事件类型筛选时保留上下文', () => {
    const entries = [input, second, decision('reply'), final, sent]
    const groups = groupTurns(entries, 'llm_final')
    expect(groups).toHaveLength(1)
    expect(groups[0]?.entries).toEqual(entries)
    expect(describeTurn(entries)).toMatchObject({
      responded: true,
      inputs: [input, second],
      targets: [52],
      body: '已确认的正文',
    })
  })

  it('模型有输出但无回复终态时，不显示已发送正文', () => {
    for (const entries of [
      [input, final],
      [input, final, gated],
      [input, final, event('stage', { stage: 'failed' })],
    ]) {
      expect(describeTurn(entries)).toMatchObject({ responded: false, body: null })
    }
  })

  it('同一条消息等待后重新处理，只有实际回应的批次计入回应数', () => {
    expect(describeTurn([input, decision('wait'), final, gated])).toMatchObject({
      label: '等待下文',
      responded: false,
    })
    expect(describeTurn([input, second, decision('reply'), sent]).responded).toBe(true)
  })

  it('表情和戳一戳保留动作，不把原始指令当发言', () => {
    for (const action of ['react', 'poke']) {
      expect(describeTurn([input, decision(action), final, sent])).toMatchObject({ responded: true, body: null })
    }
  })

  it('只返回部分历史时分列未知结果，不能将没有终态的批次统计成沉默', () => {
    const groups = groupTurns([input, final, event('stage', { turnId: 9010, stage: 'gated' })], 'all')
    expect(summarizeTurns(groups)).toBe('未回复 1 · 结果未知 1')
  })

  it('历史编号复用不生成跨批摘要', () => {
    expect(describeTurn([input, sent, second, final, gated])).toMatchObject({
      ambiguous: true,
      responded: false,
      body: null,
      targets: [],
    })
  })
})
