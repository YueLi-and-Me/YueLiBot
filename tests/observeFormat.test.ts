import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { describe, expect, it } from 'vitest'

import { formatMessageContent, formatMessages } from '../webui/src/lib/format'

describe('观察面板的模型消息内容格式化', () => {
  it('纯文本消息原样保留换行，空值收窄为空串', () => {
    expect(formatMessageContent('第一行\n第二行')).toBe('第一行\n第二行')
    expect(formatMessageContent(null)).toBe('')
    expect(formatMessageContent(undefined)).toBe('')
  })

  it('多模态内容块数组展开 text 正文并省略内联 base64 媒体数据，可安全作为 React 子节点渲染', () => {
    const multimodal = [
      { type: 'text', text: '请描述这张图片。\n不要分点。\n' },
      {
        type: 'image_url',
        image_url: {
          url: 'data:image/jpeg;base64,/9j/4QBkRXhpZgAATU0AKgAAAAgA',
          detail: 'low',
        },
      },
    ]

    const formatted = formatMessageContent(multimodal)
    expect(formatted).toBe(
      '请描述这张图片。\n不要分点。\n{"type":"image_url","image_url":{"url":"[图片数据已省略]","detail":"low"}}',
    )
    expect(() => renderToStaticMarkup(createElement('pre', null, formatted))).not.toThrow()
  })

  it('单个 { type, text } 对象与未知对象均收窄为字符串，不触发 React Error #31', () => {
    expect(formatMessageContent({ type: 'text', text: '单块文本' })).toBe('单块文本')
    expect(
      formatMessageContent({
        type: 'video_url',
        video_url: { url: 'data:video/mp4;base64,AAAA' },
      }),
    ).toBe('{"type":"video_url","video_url":{"url":"[媒体数据已省略]"}}')
  })

  it('formatMessages 与单条消息共用多模态收窄逻辑', () => {
    const rendered = formatMessages([
      {
        role: 'user',
        content: [
          { type: 'text', text: '看图说话' },
          { type: 'image', bytes: 2048, detail: 'low' },
        ],
      },
    ])
    expect(rendered).toBe('【用户】\n看图说话\n{"type":"image","bytes":2048,"detail":"low"}')
  })
})
