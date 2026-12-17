import { ApiError, call, http } from '@/api/client'

/** 「我的助理」页的接口：只对所有者本人，助理由登录人推出，路径里没有助理编号。 */

export interface AssistantFlow { action: string; step: string }

/** 没有助理时的空状态：能不能开通、不能的原因代号、怎么开通。 */
export interface AssistantAbsent {
  exists: false
  eligible: boolean
  reason: 'inactive' | 'no_login_name' | 'not_listed' | null
  how_to: { app_name: string | null; steps: string[] }
  lifecycle: AssistantFlow | null
}

export interface AssistantOverview {
  exists: true
  bot_id: string
  name: string
  state: 'provisioning' | 'active' | 'deprovisioning' | 'deprovisioned' | null
  runtime: { name: string; online: boolean } | null
  /** 可用状态下现在跑不了轮次的原因代码；能跑是 null。 */
  /** 所有者在页面上暂停使用了。 */
  paused: boolean
  paused_reason: string | null
  on_shift: boolean
  /** 全天候（默认）；false 是只在工作时段里在班。 */
  always_on: boolean
  /** 还没过期的「上班」「下班」临时切换；按工作时段时是 null。 */
  shift_override: 'on' | 'off' | null
  shift_override_until: string | null
  cold_start: { state: 'pending' | 'in_progress' | 'done'; step: string | null; outcome: string | null }
  turns: { today: number; budget: number }
  watch_enabled: boolean
  watch: { state: string; last_ok_at: string | null; last_error: string | null } | null
  lifecycle: AssistantFlow | null
  /** 数据密钥已不可用：内容列都读不出来，页面只显示元数据。 */
  content_locked: boolean
  approval_system: { name: string | null; url: string | null }
}

export type FollowupCategory = 'decide' | 'promised' | 'waiting' | 'remind'
export const FOLLOWUP_CATEGORIES: readonly FollowupCategory[] = ['decide', 'promised', 'waiting', 'remind']

export interface Followup {
  id: string
  category: FollowupCategory
  status: 'open' | 'snoozed' | 'done' | 'dropped'
  title: string
  notes?: string | null
  review_on: string | null
  due_on: string | null
  origin_message_id: string | null
  created_at: string
  due_today?: boolean
  close_code?: string
  locked?: boolean
}
export interface FollowupList { today: string; groups: Record<FollowupCategory, Followup[]>; total: number }
export interface FollowupIn {
  category: FollowupCategory
  title: string
  notes?: string | null
  review_on?: string | null
  due_on?: string | null
}
export type FollowupPatch = Partial<FollowupIn>
/** 所有者关闭一条时选的原因：已当面沟通、已经解决、别人已处理、无需处理、其他。 */
export const CLOSE_REASONS = ['talked', 'resolved', 'others_done', 'not_needed', 'other'] as const
export type CloseReason = typeof CLOSE_REASONS[number]

export interface AssistantJob {
  id: string
  kind: string
  status: 'queued' | 'running' | 'done' | 'failed' | 'cancelled' | 'blocked'
  title: string
  rounds: number
  created_at: string
  finished_at: string | null
  has_result: boolean
  error_code?: string
  brief?: string
  result?: string | null
  blocked_reason?: string | null
  locked?: boolean
  /** `system` 是平台派的（下班整理），与所有者让助理派的分开显示。 */
  origin?: 'assistant' | 'system'
  /** 调度公共员工（`kind` 为 `bot_help`）的目标；员工已删除时名字是 null。 */
  target?: { id: string; name: string | null } | null
}
export interface JobList { active: AssistantJob[]; recent: AssistantJob[] }

/** 等所有者批的一张单：正文在审批系统里看，这里只有摘要与入口。 */
export interface PendingApproval {
  id: string
  tool: string
  summary: string | null
  created_at: string
  link: string | null
  /** 总表里一轮合成的一张单含几项；只列代表的那一行。 */
  items?: number
}
export interface SettledApproval {
  id: string
  tool: string
  channel: string
  status: 'executed' | 'rejected' | 'withdrawn' | 'failed' | 'expired' | 'stale'
  summary: string | null
  reason: string | null
  error: string | null
  created_at: string
  decided_at: string | null
  executed_at: string | null
  locked: boolean
}
/** 五种状态，页面上按这个顺序排。 */
export const BOARD_GROUPS = ['owner', 'working', 'others', 'scheduled', 'stalled'] as const
export type BoardGroup = typeof BOARD_GROUPS[number]
/** 一条为什么在这一组（后端 `board.classify` 的原因代码）。 */
export type BoardReason =
  | 'gap' | 'approval' | 'decide' | 'info' | 'remind' | 'self' | 'job_blocked'
  | 'job_running' | 'job_queued' | 'assistant'
  | 'gap_requested' | 'waiting' | 'nudge_due'
  | 'snoozed' | 'review'
  | 'gap_admin' | 'stuck_how' | 'stuck_who' | 'stuck_failed' | 'no_reply' | 'job_failed' | 'idle'
export type GapKind = 'feishu_scope' | 'business_system' | 'cloud_product' | 'credential' | 'node_tool' | 'other'
export type GapFix = 'authorize' | 'credential' | 'self_grant' | 'request' | 'admin' | 'node_admin' | 'none'
/** 这个缺口最近的一张权限申请（不论状态）。理由是所有者写给平台管理员的明文。 */
export interface GapRequest {
  status: 'pending' | 'approved' | 'rejected' | 'withdrawn'
  reason: string
  decision_note: string | null
  created_at: string
}
export interface BoardGap {
  id: string
  kind: GapKind
  key: string
  need: string | null
  status: 'open' | 'requested'
  fix: GapFix
  /** 业务系统缺口要的是写（报的时候已经能读）：开通与申请都按这个级别，由服务端定。 */
  need_write: boolean
  /** 卡片用的中文说法；页面按 fix 用本地化文案。 */
  hint: string
  followups: string[]
  request: GapRequest | null
  /** 列在哪一组：所有者自己能开的在等你，已申请的在等别人，要找管理员的在停滞。 */
  stage: BoardGroup
  locked?: boolean
}
export interface BoardItem extends Followup {
  needs_owner: boolean
  has_notes: boolean
  handler: 'assistant' | 'job' | 'person' | 'owner'
  handler_name: string | null
  job_id: string | null
  progress_at: string
  stage: BoardGroup
  reason: BoardReason
  idle_days: number
  suggestion: string | null
  /** 助理要所有者补的信息（备注里「需要你：」那一行）。 */
  need: string | null
  stuck: 'how' | 'who' | 'failed' | null
  nudges: number
  job: AssistantJob | null
  gap: string | null
  /** 挂在这一条下面、等所有者批的单。 */
  approvals: PendingApproval[]
}
export interface Board {
  today: string
  counts: Record<BoardGroup, number>
  approvals: PendingApproval[]
  approvals_total: number
  groups: Record<BoardGroup, BoardItem[]>
  bot_id: string
  gaps: BoardGap[]
}

export interface NoteEntry {
  path: string
  title: string
  summary: string
  pinned: boolean
  version: number
  size: number
  updated_by: 'owner' | 'assistant' | 'import'
  updated_at: string
}
export interface NotePage extends NoteEntry { body: string }
export interface NoteIndex { items: NoteEntry[]; locked: boolean }
/** 一页的链接：哪些页链到它、它链到哪些页、它里面哪些双链找不到唯一一页。 */
export interface NoteLinks { path: string; linked_from: string[]; links_to: string[]; unresolved: string[] }
export interface NoteRenamed extends NoteEntry { links_updated_in: string[] }
/** `version` 是读到的版本，0 表示新建；`pinned` 省略表示保持原样。 */
export interface NoteIn { path: string; body: string; summary: string; title?: string | null; pinned?: boolean | null; version: number }

export interface AssistantPrefs {
  timezone: string
  /** 全天候；开着时工作时段与工作日保留但不生效。 */
  always_on: boolean
  work_start: string
  work_end: string
  workdays: number[]
  focus_chats: string[]
  /** 托管范围：all 托管全部会话（ignored_chats 里的不托管），listed 只托管 managed_chats 里的。 */
  chat_scope: 'all' | 'listed'
  ignored_chats: string[]
  managed_chats: string[]
  /** 摘要时点（所有者时区的 HH:MM，升序，1–6 个）：不急的事攒到这些时点合并成一条。 */
  digest_times: string[]
  /** 免打扰时段：开着时这段时间里平台不主动发任何消息；可以跨午夜。 */
  quiet_enabled: boolean
  quiet_start: string
  quiet_end: string
  /** null = 跟随平台默认。 */
  daily_turn_budget: number | null
  platform_daily_turn_budget: number
  /** 实际生效的：个人值与平台默认里较小的那个。 */
  effective_daily_turn_budget: number
  limits: { focus_chats: number; ignored_chats: number; managed_chats: number; budget_min: number }
  locked: boolean
  /** 授权的消息范围；`enforced` 为 false 表示飞书仍发下了另一类会话的读权限（只靠平台拦），未授权时为 null。 */
  authorization: { message_range: MessageRange; status: string; enforced: boolean | null }
  /** 以下几项来自后端的 `settings.view`，表单不改它们。 */
  on_shift: boolean
  shift_override: 'on' | 'off' | null
  shift_override_until: string | null
  cold_start: 'pending' | 'in_progress' | 'done'
  today: string
  /** 此刻是不是在免打扰时段里。 */
  quiet_now: boolean
}
export type AssistantPrefsPatch = Partial<Pick<AssistantPrefs,
  'timezone' | 'always_on' | 'work_start' | 'work_end' | 'workdays' | 'focus_chats' | 'chat_scope' | 'ignored_chats' | 'managed_chats'
  | 'digest_times' | 'quiet_enabled' | 'quiet_start' | 'quiet_end' | 'daily_turn_budget'>>

export type MessageRange = 'all' | 'group' | 'p2p' | 'none'

/** 挑托管范围用的一个会话：编号、名字（单聊是对方的名字，可能为空）与类型。 */
export interface ChatChoice { chat_id: string; name: string; kind: 'p2p' | 'group' }

/** 访问记录的一行：谁、什么时候、做了什么；没有任何内容。 */
export interface AccessEntry {
  id: number
  at: string
  actor_kind: 'owner' | 'admin' | 'system'
  /** 操作人的显示名；管理命令或账号已删除时为 null。 */
  actor_name: string | null
  action: string
  target: string
}
/** `next_before` 不为 null 时还有更早的，带着它再取下一页。 */
export interface AccessPage { items: AccessEntry[]; next_before: number | null }

/** 导入清单里的一行：只有路径、是否置顶或跳过的原因代码，没有正文。 */
export interface ImportLine { path: string; pinned?: boolean; reason?: string }
/** 导入的清单。确认时把 `digest` 原样带回去：期间库里有变化，服务端会拒绝并要求重新预览。 */
export interface ImportPlan {
  dry_run: boolean
  digest: string
  /** 包里跳过没读的系统文件个数（.DS_Store 之类）。 */
  ignored: number
  create: ImportLine[]
  overwrite: ImportLine[]
  skip: ImportLine[]
  followups: { create: number; skip: { index: number; reason: string }[] }
}

/** 导入与导出要解压、逐页写入或打包，比普通接口慢得多。 */
const TRANSFER_TIMEOUT = 180_000

const root = '/api/me/assistant'
/** 等待审批的调度靠这个工具名认出来（它没有子任务行）。 */
export const DISPATCH_TOOL = 'assistant_ask_bot'
/** 所有者不在场时经平台代理暂存的写操作：工具名 → 页面上的标签键（`assistant.attention.*` / `assistant.recent.*`）。 */
export const PROXIED_TOOLS: Record<string, 'systemsCall' | 'cloudCall'> = {
  systems_call: 'systemsCall',
  cloud_call: 'cloudCall',
}
// 这几个请求可能要等后台：改设置时把会话移出忽略名单要等正在进行的一轮轮询提交（上限 30 秒），
// 重新生成口吻页要以所有者身份读几个会话的近期消息。
const SLOW = { timeout: 60_000 }
export const myAssistant = {
  overview: () => call<AssistantOverview | AssistantAbsent>(http.get(root)),
  board: () => call<Board>(http.get(`${root}/board`)),
  declineGap: (label: string) => call<{ id: string; status: string }>(http.post(`${root}/gaps/${label}/decline`)),
  grantGap: (label: string) => call<{ id: string; status: string }>(http.post(`${root}/gaps/${label}/grant`)),
  requestGap: (label: string, reason: string) => call<{ id: string; status: string; request_id: string }>(http.post(`${root}/gaps/${label}/request`, { reason })),
  withdrawGap: (label: string) => call<{ id: string; status: string }>(http.post(`${root}/gaps/${label}/withdraw`)),
  jobs: () => call<JobList>(http.get(`${root}/jobs`)),
  cancelJob: (id: string) => call<{ id: string; status: string }>(http.post(`${root}/jobs/${id}/cancel`)),
  followups: () => call<FollowupList>(http.get(`${root}/followups`)),
  addFollowup: (body: FollowupIn) => call<Followup>(http.post(`${root}/followups`, body)),
  updateFollowup: (id: string, body: FollowupPatch) => call<Followup>(http.patch(`${root}/followups/${id}`, body)),
  closeFollowup: (id: string, reason: CloseReason, note?: string) =>
    call<Followup>(http.post(`${root}/followups/${id}/close`, { reason, ...(note ? { note } : {}) })),
  rescheduleFollowup: (id: string, until: string, note?: string) =>
    call<Followup>(http.post(`${root}/followups/${id}/snooze`, { until, ...(note ? { note } : {}) })),
  supplementFollowup: (id: string, text: string) => call<Followup>(http.post(`${root}/followups/${id}/feedback`, { text })),
  recentApprovals: () => call<{ items: SettledApproval[] }>(http.get(`${root}/approvals/recent`)),
  notes: () => call<NoteIndex>(http.get(`${root}/notes`)),
  // 路径本身是个人内容：读、链接、改名与删都放请求体，不进网址（网址会进访问日志）。
  page: (path: string) => call<NotePage>(http.post(`${root}/notes/read`, { path })),
  pageLinks: (path: string) => call<NoteLinks>(http.post(`${root}/notes/links`, { path })),
  renamePage: (path: string, newPath: string) => call<NoteRenamed>(http.post(`${root}/notes/rename`, { path, new_path: newPath })),
  savePage: (body: NoteIn) => call<NoteEntry>(http.put(`${root}/notes/page`, body)),
  deletePage: (path: string) => call<{ deleted: boolean }>(http.post(`${root}/notes/delete`, { path })),
  settings: () => call<AssistantPrefs>(http.get(`${root}/settings`)),
  changeMessageRange: (message_range: MessageRange) => call<{ authorization_url: string; message_range: MessageRange }>(http.post(`${root}/message-range`, { message_range }, SLOW)),
  chatChoices: (query = '') => call<{ items: ChatChoice[] }>(http.get(`${root}/settings/chats`, { params: query ? { query } : {}, ...SLOW })),
  saveSettings: (body: AssistantPrefsPatch) => call<AssistantPrefs>(http.patch(`${root}/settings`, body, SLOW)),
  setWatch: (enabled: boolean) => call<{ watch_enabled: boolean }>(http.post(`${root}/watch`, { enabled }, SLOW)),
  pause: (paused: boolean) => call<{ paused: boolean }>(http.post(`${root}/pause`, { paused })),
  /** 即时上班、下班，或回到按工作时段；与私聊里说「上班」「下班」同一个效果。 */
  shift: (state: 'on' | 'off' | 'auto') => call<AssistantPrefs>(http.post(`${root}/shift`, { state })),
  /** 重新生成口吻页：主动模式下需先完成冷启动，每天至多 3 次。 */
  regenerateVoice: () => call<{ queued: boolean; left_today: number }>(http.post(`${root}/voice/regenerate`, undefined, SLOW)),
  /** 停用不可撤销：调用前必须已经让所有者二次确认。 */
  reset: () => call<AssistantReset>(http.post(`${root}/reset`, { confirm: true })),
  deprovision: () => call<{ state: string }>(http.post(`${root}/deprovision`, { confirm: true })),
  /** 彻底清空：停用并删掉助理与全部数据，像从没开过；同样不可撤销，调用前必须让所有者二次确认。 */
  purge: () => call<{ state: string }>(http.post(`${root}/purge`, { confirm: true })),
  accessLog: (before?: number) => call<AccessPage>(http.get(`${root}/access-log`, { params: before ? { before } : {} })),
  /** `dryRun` 为真只出清单；为假时必须带上预览给的 `expect`。 */
  importArchive: (file: File, options: { dryRun: boolean; overwrite: boolean; expect?: string }) => {
    const form = new FormData()
    form.append('archive', file)
    form.append('dry_run', String(options.dryRun))
    form.append('overwrite', String(options.overwrite))
    if (options.expect) form.append('expect', options.expect)
    return call<ImportPlan>(http.post(`${root}/import`, form, { timeout: TRANSFER_TIMEOUT }))
  },
  /** 下载的是二进制：失败时响应体不是 JSON 信封，只带状态码。 */
  exportArchive: async (): Promise<Blob> => {
    try {
      return (await http.get<Blob>(`${root}/export`, { responseType: 'blob', timeout: TRANSFER_TIMEOUT })).data
    } catch (e) {
      const err = e as { response?: { status?: number }; message?: string }
      const status = err.response?.status ?? 0
      throw new ApiError(status, status, err.message ?? '')
    }
  },
}

/** 「从现在开始」各清了多少。 */
export interface AssistantReset {
  followups: number
  jobs: number
  approvals: number
  inbox: number
  reports: number
  gaps: number
}
