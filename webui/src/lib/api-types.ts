/** 管理面板使用的后端观察、人物和模型接口类型。 */

/** 每日方向中的一条主线意向，不包含任何执行钟点。 */
export interface DayPlanIntention {
  what: string
  carriedDays: number
}

/** 每日方向（Python 侧产物，通过观察与日记接口下发）。 */
export interface DayPlan {
  date: string
  theme: string
  intentions: DayPlanIntention[]
  roughRhythm: string
}

export interface ActivitySnapshot {
  id: number
  kind: 'awake' | 'rest' | 'sleep'
  doing: string
  mood: string
  energyPace: number
  moodPace: number
  advances: number | null
  startedAt: number
  expectedUntil: number
  endedAt?: number | null
  source: 'decided' | 'backfilled' | 'interrupted'
}

export interface IntentionProgress {
  index: number
  what: string
  carriedDays: number
  advanced: boolean
}

/** 观察面板中一条可切换的会话流。 */
export interface ObservabilityStream {
  id: number
  platform: string
  kind: 'desktop' | 'direct' | 'group'
  externalId: string
  /** 群聊为群名，私聊为对方账号昵称；尚未取得时为空串，由界面退回 externalId。 */
  displayName: string
}

export interface ObservabilityStreamsPayload {
  streams: ObservabilityStream[]
}

/** 人物好感度；全局精力不属于任何单个人物。 */
export interface PersonBond {
  intimacy: number
  updatedAt: number
}

/** L3 长期事实。HTTP 契约统一使用 camelCase，禁止前端猜 Python 字段名。 */
export interface ObservabilityFact {
  id: number
  kind: string
  content: string
  retention: number
  score: number
  dueAt: number
  frozen: boolean
}

export interface PersonIdentity {
  platform: string
  externalId: string
  displayName: string
}

export interface GroupMembership {
  streamId: number
  groupExternalId: string
  groupCard: string
}

/** 人物摘要与详情共有的字段，对应后端 `PersonProfileMixin._person_summary`。 */
interface PersonBase {
  id: number
  kind: 'owner' | 'contact'
  displayName: string
  firstSeenAt: number
  identities: PersonIdentity[]
  streams: ObservabilityStream[]
  groupMemberships: GroupMembership[]
}

/** `/api/persons` 列表中的一行：在共有字段之上附带排序所需的关系与计数。 */
export interface PersonSummary extends PersonBase {
  /** 好感度（`persona_bond.intimacy`）。 */
  intimacy: number
  /** 事实条数；`active` 为当前生效条数，`total` 含已冻结。 */
  factCount: { total: number; active: number }
  /**
   * `persona_bond.updated_at` 毫秒时间戳。对 contact 即最后互动时间；
   * owner 行会被每小时结算推进，不代表互动，界面不要按「最后互动」渲染。
   */
  bondUpdatedAt: number
}

export interface ConversationParticipant {
  id: number
  kind: 'owner' | 'contact'
  displayName: string
  externalId: string
  nickname: string
  groupCard: string
}

/**
 * `/api/persons/{id}` 的人物详情。
 *
 * 不含列表专有的 `intimacy`、`factCount`、`bondUpdatedAt`：后端 `person_profile`
 * 不返回这三项，好感度与更新时间在 `bond` 里，事实条数由 `facts` 自己数。
 * 曾经把本类型声明为 `PersonSummary` 的扩展，类型检查因此放过了对 `factCount`
 * 的读取，运行时取到 undefined，人物详情整页白屏。
 */
export interface PersonProfile extends PersonBase {
  bond: PersonBond
  facts: ObservabilityFact[]
}

export interface PersonsPayload {
  persons: PersonSummary[]
}

/** Python `/observability` 的完整跨语言契约。 */
export interface ObservabilityPayload {
  now: number
  selfState: {
    energy: number
    mood: number
    statusLabel: string
  }
  schedule: DayPlan | null
  activity?: ActivitySnapshot
  activityTimeline?: ActivitySnapshot[]
  intentionProgress?: IntentionProgress[]
  conversation: {
    workingMessages: number
    participants: ConversationParticipant[]
  }
  sleep?: Record<string, unknown>
  impulse?: Record<string, unknown>
  sensing?: Record<string, unknown>
  voice?: {
    enabled: boolean
    configured: boolean
    model: string
    voice: string
    failures: number
    cacheHits: number
    cacheMisses: number
    cache: { files: number; bytes: number }
  }
}

/** `/ws/events` 与 `/events` 事件载荷的稳定公共字段；各 kind 的业务字段保留为 unknown。 */
export interface TraceEntry {
  seq: number | null
  at: number
  kind: string
  streamId?: number | null
  platform?: string
  personId?: number
  personKind?: string
  senderExternalId?: string
  senderNickname?: string
  senderGroupCard?: string
  senderDisplayName?: string
  senderLabel?: string
  streamKind?: 'desktop' | 'direct' | 'group'
  streamExternalId?: string
  sourceLabel?: string
  botName?: string
  turnId?: number | null
  [key: string]: unknown
}

/**
 * 一个模型在某个时段内整组替换的单价，用于服务商的峰谷价。
 *
 * 时刻按本机时区解释，含开始、不含结束；结束早于开始表示跨午夜。
 */
export interface PricePeriodConfig {
  /** 时段开始，HH:MM */
  start: string
  /** 时段结束，HH:MM */
  end: string
  /** 该时段的输入单价，单位元/百万 token */
  price_in: number
  /** 该时段的输出单价（含思考），单位元/百万 token */
  price_out: number
  /** 该时段缓存命中部分的输入单价；null 表示与该时段 price_in 相同，0 表示免费 */
  cache_price_in: number | null
}
