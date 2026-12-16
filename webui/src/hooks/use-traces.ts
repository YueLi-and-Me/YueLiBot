/**
 * 实时事件与历史查询分开保存。查询期间继续接收实时事件，返回时无需重连。
 * WebSocket 按序号接收增量，断线后退避重连（1 秒起、上限 30 秒）。
 * 单个列表最多保留 1000 条，卸载时关闭连接并清理重连定时器。
 */
import { useCallback, useEffect, useRef, useState } from 'react'

import { apiFetch, UnauthorizedError } from '@/lib/api'
import { record } from '@/lib/format'
import type { TraceEntry } from '../../../electron/shared/ipc.ts'
import { useAuth } from './use-auth'

/** 事件账本在内存中保留的最大事件条数。 */
const MAX_TRACE_ENTRIES = 1_000

/** useTraces 返回的事件账本状态与操作。 */
interface TracesState {
  /** 实时事件。 */
  traces: TraceEntry[]
  /** 服务端报告截断时被跳过的事件条数。 */
  skippedCount: number
}

/**
 * 维护实时事件流。
 *
 * @param enabled 是否建立事件通道；会话观察页挂载期间为 `true`。
 * @returns 当前实时事件与服务端跳过的事件数。
 */
export function useTraces(enabled: boolean): TracesState {
  const { handleUnauthorized } = useAuth()
  const [traces, setTraces] = useState<TraceEntry[]>([])
  const [skippedCount, setSkippedCount] = useState(0)
  const lastSeqRef = useRef(0)

  useEffect(() => {
    if (!enabled) return
    let socket: WebSocket | null = null
    let reconnectTimer: ReturnType<typeof setTimeout> | null = null
    let reconnectDelay = 1_000
    let stopped = false

    const connect = () => {
      if (stopped) return
      const scheme = location.protocol === 'https:' ? 'wss' : 'ws'
      socket = new WebSocket(
        `${scheme}://${location.host}/ws/events?since=${encodeURIComponent(lastSeqRef.current)}`,
      )
      socket.addEventListener('open', () => {
        reconnectDelay = 1_000
      })
      socket.addEventListener('message', (message) => {
        try {
          const payload = JSON.parse(String(message.data)) as {
            events?: unknown
            truncated?: unknown
            from?: unknown
          }
          if (!Array.isArray(payload.events)) return
          if (payload.truncated === true && typeof payload.from === 'number') {
            setSkippedCount((count) => count + Math.max(0, (payload.from as number) - lastSeqRef.current - 1))
          }
          const incoming: TraceEntry[] = []
          for (const value of payload.events) {
            const entry = record(value) as TraceEntry
            if (typeof entry.kind !== 'string') continue
            if (typeof entry.seq === 'number') {
              if (entry.seq <= lastSeqRef.current) continue
              lastSeqRef.current = entry.seq
            }
            incoming.push(entry)
          }
          if (!incoming.length) return
          setTraces((current) => [...current, ...incoming].slice(-MAX_TRACE_ENTRIES))
        } catch {
          // 单条事件解析失败按连接异常处理：关闭后由退避重连恢复同步。
          socket?.close()
        }
      })
      socket.addEventListener('close', () => {
        socket = null
        if (stopped) return
        reconnectTimer = setTimeout(connect, reconnectDelay)
        reconnectDelay = Math.min(reconnectDelay * 2, 30_000)
      })
    }

    connect()
    return () => {
      stopped = true
      if (reconnectTimer) clearTimeout(reconnectTimer)
      socket?.close()
    }
  }, [enabled])

  return { traces, skippedCount }
}

/** 查询结果归属当前面板。切换会话后，迟到的响应不会写入新面板。 */
export function useTraceHistory() {
  const { handleUnauthorized } = useAuth()
  const [history, setHistory] = useState<TraceEntry[] | null>(null)
  const [historyCursor, setHistoryCursor] = useState<number | null>(null)
  const [searching, setSearching] = useState(false)
  const [status, setStatus] = useState('')
  const [scope, setScope] = useState('')
  const query = useRef(new URLSearchParams())
  const search = useCallback(
    async (params: URLSearchParams, append: boolean) => {
      setSearching(true)
      setStatus('')
      const request = new URLSearchParams(append ? query.current : params)
      if (append && historyCursor !== null) request.set('cursor', String(historyCursor))
      try {
        const payload = await apiFetch<{ events?: unknown; nextCursor?: unknown }>(`/events?${request}`)
        const incoming = Array.isArray(payload.events)
          ? payload.events.map((value) => record(value) as TraceEntry)
          : []
        query.current = request
        setScope(request.get('streamId') ?? '')
        setHistory((current) => {
          const combined = append && current ? [...current, ...incoming] : incoming
          const unique = new Map<number | string, TraceEntry>()
          for (const entry of combined) unique.set(entry.seq ?? `live-${entry.at}-${entry.kind}`, entry)
          return [...unique.values()]
            .sort((left, right) => {
              if (typeof left.seq === 'number' && typeof right.seq === 'number') return left.seq - right.seq
              return left.at - right.at
            })
            .slice(0, MAX_TRACE_ENTRIES)
        })
        const cursor = typeof payload.nextCursor === 'number' ? payload.nextCursor : null
        setHistoryCursor(cursor)
        setStatus(`本次读取 ${incoming.length} 条${cursor === null ? '，没有更早记录' : ''}`)
      } catch (error) {
        if (error instanceof UnauthorizedError) {
          handleUnauthorized(error)
        } else {
          setStatus(`检索失败：${error instanceof Error ? error.message : String(error)}`)
        }
      } finally {
        setSearching(false)
      }
    },
    [handleUnauthorized, historyCursor],
  )

  const resume = () => {
    setHistory(null)
    setStatus('')
    setHistoryCursor(null)
  }
  return { history, historyCursor, search, searching, status, scope, resume }
}
