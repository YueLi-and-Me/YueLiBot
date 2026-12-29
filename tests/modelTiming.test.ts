import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { expect, it } from 'vitest'

import { ModelTiming } from '@/features/observe/ModelTiming'

it('兼容旧记录并区分候选切换、真实零毫秒和未测量阶段', () => {
  expect(renderToStaticMarkup(createElement(ModelTiming, {}))).toBe('')
  const html = renderToStaticMarkup(createElement(ModelTiming, { attempts: [
    { provider: '甲', model: '模型一', outcome: 'failed', totalMs: 107,
      errorKind: 'billing', failureScope: 'account', requests: [{ status: 403, dnsMs: 0 }] },
    { provider: '乙', model: '模型二', outcome: 'ok', totalMs: 456, firstTokenMs: 210,
      remainingMs: 2000, budgetMs: 5000, requests: [{ status: 200, headersMs: 180 }] },
  ] }))
  for (const part of ['DNS 0 ms', 'HTTP 403', '账户', '首字 210 ms', '2.00 s / 5.00 s']) {
    expect(html).toContain(part)
  }
  expect(html).not.toContain('TLS')
})
