/** 逐候选显示网络分段、首字和整次尝试耗时。兼容未记录网络详情的历史文件。 */
import type { ModelAttempt, ModelRequestTiming } from '@/hooks/use-prompt-records'

const stages = [
  ['dnsMs', 'DNS'], ['tcpMs', 'TCP'], ['connectMs', '连接（含解析）'],
  ['tlsMs', 'TLS'], ['headersMs', '等响应头'], ['bodyMs', '读取响应'],
] as const

const labels: Record<string, string> = {
  ok: '成功', interrupted: '中断', failed: '失败', aborted: '已取消',
  provider: '厂商连接', account: '账户', model: '当前模型', family: '同厂商同族模型',
  task: '当前任务', turn: '本次对话', request: '本次请求', dns: '域名解析',
  tcp: 'TCP 连接', tls: 'TLS 握手', headers: '等待响应头', body: '读取响应', connect: '建立连接',
  retrieval: '辅助检索超时', pool: '连接池等待超时', timeout: '超时', billing: '余额或额度不足', quota: '限流或配额限制', auth: '鉴权失败',
  network: '网络错误', blocked: '内容受限', format: '格式错误', toolcall: '工具调用无效',
  budget: '回合预算用尽', unknown: '未知错误',
}

function duration(value: number) {
  return value < 1000 ? `${value} ms` : `${(value / 1000).toFixed(2)} s`
}

function NetworkRow({ request, index }: { request: ModelRequestTiming; index: number }) {
  const failure = request.failedStage ?? request.interruptedStage
  return (
    <div className="flex flex-wrap gap-x-4 gap-y-1 text-muted-foreground">
      <span>请求 {index + 1}{request.status ? ` · HTTP ${request.status}` : ''}</span>
      {request.reused && <span>复用连接</span>}
      {stages.map(([key, title]) => {
        const value = request[key]
        return value === undefined ? null : <span key={key}>{title} {duration(value)}</span>
      })}
      {failure && <span>{labels[failure] ?? failure}{request.failedStage ? '失败' : '中断'}</span>}
    </div>
  )
}

export function ModelTiming({ attempts }: { attempts?: ModelAttempt[] }) {
  if (!attempts?.length) return null
  return (
    <section className="flex flex-col gap-2 text-xs tabular-nums" aria-label="模型调用耗时">
      <h4 className="font-medium">模型调用耗时</h4>
      {attempts.map((attempt, index) => (
        <div key={index} className="flex flex-col gap-2 rounded-md border border-border px-3 py-2">
          <div className="flex flex-wrap items-baseline gap-x-3 gap-y-1">
            <strong className="break-all">{index + 1}. {attempt.provider} / {attempt.model}</strong>
            <span className={attempt.outcome === 'failed' ? 'text-destructive' : ''}>
              {labels[attempt.outcome] ?? attempt.outcome}
              {attempt.errorKind && ` · ${labels[attempt.errorKind] ?? attempt.errorKind}`}
              {attempt.failureScope && `（${labels[attempt.failureScope] ?? attempt.failureScope}）`}
            </span>
            {attempt.retrievalMs !== undefined && <span>辅助检索时限 {duration(attempt.retrievalMs)}</span>}
            {attempt.poolMs !== undefined && <span>连接池等待 {duration(attempt.poolMs)}</span>}
            {attempt.firstTokenMs !== undefined && <span>首字 {duration(attempt.firstTokenMs)}</span>}
            <span>共 {duration(attempt.totalMs)}</span>
            {attempt.remainingMs !== undefined && attempt.budgetMs !== undefined && (
              <span>开始时回合剩余 {duration(attempt.remainingMs)} / {duration(attempt.budgetMs)}</span>
            )}
          </div>
          {attempt.requests.map((request, n) => <NetworkRow key={n} request={request} index={n} />)}
        </div>
      ))}
      <p className="text-muted-foreground">首字从候选开始计时，包含网络等待。未发生或未采集的阶段不显示。</p>
    </section>
  )
}
