import { call, http } from '@/api/client'
import type { Page } from '@/api/types'

export type ReviewMode = 'daily' | 'weekly' | 'off'
export type ReaderMode = 'off' | 'selected' | 'all'
export type ChatState = 'scanning' | 'manual' | 'external' | 'sensitive_name' | 'unknown' | 'solo'

export interface LintProblem { kind: string; path: string; detail: string }
export interface FilterHit { path: string; line: number; rule: string }
export interface RunDetail {
  sources?: Record<string, { units: number; batches: number }>
  notes?: Record<string, number>
  dropped_reasons?: Record<string, number>
  hits?: FilterHit[]
  purge_left?: number[]
  lost?: number[]
  lint?: LintProblem[]
  purged?: number
  more?: boolean
}

export interface KnowledgeOverview {
  enabled: boolean
  bot_key: string | null
  /** 承接员工现在不能用的原因；能用是 null。 */
  bot_problem: string | null
  schedule: { hour: number; timezone: string }
  quota: { seven_day: number; five_hour: number }
  review: ReviewMode
  sensitive_keywords: string[]
  /** 谁能查：哪些 AI 员工、哪些主题（空为全部），以及全体成员能不能在网页上浏览。 */
  readers: { mode: ReaderMode; bot_keys: string[]; topics: string[]; members_can_browse: boolean }
  cold_start: boolean
  purge_pending: boolean
  /** 各状态的条目数。 */
  items: Record<string, number>
  last_run: ({ at?: string; status?: string; error?: string | null } & RunDetail) | null
  /** 可以承接知识库的 AI 员工（调度员）。 */
  candidates: { bot_key: string; name: string }[]
  /** 可以开放给它查的 AI 员工。 */
  reader_candidates: { bot_key: string; name: string }[]
}

export interface KnowledgeSettings {
  bot_key?: string
  enabled?: boolean
  hour?: number
  timezone?: string
  quota_7d?: number
  quota_5h?: number
  review?: ReviewMode
  sensitive_keywords?: string[]
  readers?: ReaderMode
  reader_bots?: string[]
  reader_topics?: string[]
  members_can_browse?: boolean
}

export interface KnowledgeRun {
  id: number
  mode: 'daily' | 'cold_start' | 'purge'
  status: 'running' | 'ok' | 'skipped' | 'needs_review' | 'failed'
  provider: string | null
  model: string | null
  batches: number
  failed_batches: number
  extracted: number
  dropped: number
  compiled: number
  detail: RunDetail
  summary: string
  error: string | null
  started_at: string
  finished_at: string | null
}

export interface KnowledgeChat {
  platform: 'feishu' | 'wecom'
  chat_id: string
  name: string | null
  state: ChatState
  checked_at: string | null
  scan_from: string | null
  excluded_at: string | null
}

export interface KnowledgeItem {
  id: number
  kind: string
  topic: string
  text: string
  occurred_on: string | null
  confidence: 'stated' | 'inferred'
  source_kind: string
  source_ref: string
  status: 'pending' | 'compiled' | 'dropped' | 'purged'
  dropped_reason: string | null
  compiled_at: string | null
  created_at: string
}

export type PageVisibility = 'visible' | 'held' | 'hidden' | 'released'
export interface KnowledgePage {
  id: number
  /** `systems/orders` 这样的路径；页面之间的链接按它找。 */
  path: string
  title: string
  summary: string
  topic: string
  /** held：标题或小节名带敏感词，等管理员看；hidden、released 是管理员定的。 */
  visibility: PageVisibility
  held_for: string[]
  /** 只在正文里提到的敏感词。 */
  mentions: string[]
  updated_at: string
  counts: { current: number; unconfirmed: number; superseded: number }
}
export interface KnowledgePageRow extends KnowledgePage { /** 搜索时命中的原文，最多三句。 */ snippets: string[] }
export interface KnowledgePageDetail extends KnowledgePage { content: string }

export type FeedbackStatus = 'open' | 'resolved' | 'dismissed'
export interface KnowledgeFeedback {
  id: number
  /** AI 员工报的有 bot；成员在网页上报的只有 user。 */
  bot: string | null
  user: string | null
  /** `S-12` 这样的一句，或页面路径；缺内容时为空。 */
  target: string
  page: string
  quote: string
  problem: string
  evidence: string
  status: FeedbackStatus
  handled_by: string | null
  handled_at: string | null
  created_at: string
}
export interface KnowledgeUsage {
  searches: number
  tasks: number
  missed: number
  opened: number
  bots: { name: string; count: number }[]
  missed_queries: { query: string; count: number }[]
}

/** 全体成员看到的一页：和 AI 员工查到的是同一份。平台登记生成的页没有更新时间。 */
export interface BrowsePage { path: string; title: string; summary: string; topic: string; updated_at: string | null; snippets: string[] }
export interface BrowsePageDetail extends BrowsePage { content: string; /** 待确认或不便公开、没有列出的句数。 */ omitted: number }

type Query = Record<string, string | number>
const root = '/api/admin/knowledge'
export const knowledge = {
  overview: () => call<KnowledgeOverview>(http.get(root)),
  save: (body: KnowledgeSettings) => call<KnowledgeOverview>(http.put(`${root}/settings`, body)),
  runs: (params: Query) => call<Page<KnowledgeRun>>(http.get(`${root}/runs`, { params })),
  chats: (params: Query) => call<Page<KnowledgeChat>>(http.get(`${root}/chats`, { params })),
  /** 加入黑名单会清除已经从这个群抽出来的条目：调用前必须已经确认。 */
  exclude: (platform: string, chatId: string) => call<{ purged_items: number }>(http.post(`${root}/chats/exclude`, { platform, chat_id: chatId })),
  include: (platform: string, chatId: string) => call<null>(http.post(`${root}/chats/include`, { platform, chat_id: chatId })),
  items: (params: Query) => call<Page<KnowledgeItem>>(http.get(`${root}/items`, { params })),
  pages: (params: Query) => call<Page<KnowledgePageRow>>(http.get(`${root}/pages`, { params })),
  page: (path: string) => call<KnowledgePageDetail>(http.get(`${root}/page`, { params: { path } })),
  setHidden: (id: number, hidden: boolean) => call<KnowledgePageDetail>(http.post(`${root}/pages/${id}/visibility`, { hidden })),
  /** 删除不可恢复：调用前必须已经确认。 */
  purge: (ids: number[]) => call<{ purged_items: number }>(http.post(`${root}/items/purge`, { ids })),
  feedback: (params: Query) => call<Page<KnowledgeFeedback>>(http.get(`${root}/feedback`, { params })),
  handleFeedback: (id: number, status: FeedbackStatus) => call<KnowledgeFeedback>(http.post(`${root}/feedback/${id}`, { status })),
  usage: () => call<KnowledgeUsage>(http.get(`${root}/usage`)),
}

const open = '/api/knowledge'
export const knowledgeBrowse = {
  overview: () => call<{ open: boolean }>(http.get(open)),
  pages: (params: Query) => call<Page<BrowsePage>>(http.get(`${open}/pages`, { params })),
  page: (path: string) => call<BrowsePageDetail>(http.get(`${open}/page`, { params: { path } })),
  report: (target: string, problem: string) => call<null>(http.post(`${open}/feedback`, { target, problem })),
}
