import { call, http } from './client'
import type { RelayOut, Visibility } from './types'
/** 节点上同一种 AI 的一个登录账号；default 是 CLI 原来的位置。 */
/** 席位的账号此刻的额度：与实例额度同名的几项，外加已知用完时预计恢复的时间。 */
export type SeatQuota = Pick<RelayOut, 'rate_limit_5h_used_pct' | 'rate_limit_5h_resets_at' | 'rate_limit_7d_used_pct' | 'rate_limit_7d_resets_at' | 'rate_limit_probed_at' | 'quota_observation'> & { exhausted_until: string | null }
export interface SeatState {
  id: string; label: string; account: string; login: 'ready' | 'required' | 'unknown'; active: boolean
  /** Claude 的登录方式：token 是长期令牌（读不到账号），token_expires_at 是预计到期（Unix 秒）。旧版缺省。 */
  auth?: 'oauth' | 'token'; token_expires_at?: number | null
  /** 额度按账号记；没有任何数据时为 null。升级前的服务端不返回这一项。 */
  quota?: SeatQuota | null
  /** 管理员暂停了这个席位的服务；升级前的服务端不返回这一项。 */
  paused?: boolean
}
export interface Capability {
  /** CLI 登录的账号邮箱；旧版 Daemon 未上报或读不到时缺省或为空。 */
  account?: string
  installed: boolean; version: string; login: 'ready' | 'required' | 'unknown'
  health: string; detail: string; models: string[]
  /** 节点支持多席位切换；旧版 Daemon 缺省。 */
  login_refresh_v1?: boolean
  seat_switch_v1?: boolean; seats?: SeatState[]
  /** 节点能按席位读额度（席位弹框的「刷新额度」）；旧版 Daemon 缺省。 */
  seat_quota_probe_v1?: boolean
  /** Claude 席位能用长期令牌（setup-token）登录；旧版 Daemon 缺省。 */
  claude_setup_token_v1?: boolean
  claude_token_import_v1?: boolean
  /** Claude 驱动能让带后台任务的进程长驻、由平台看着做完；旧版 Daemon 缺省。 */
  claude_background_sessions_v1?: boolean
  /** 节点支持自定义外部模型供应商（按轮下发 provider_config）；旧版 Daemon 缺省。 */
  custom_provider_v1?: boolean
}
/** 节点上的 CLI 发起的登录：Claude 要把浏览器页面上的认证码贴回来，Codex 在浏览器里输入 user_code。 */
export interface SeatLogin {
  session_id: string; authorization_url: string; user_code: string; needs_code: boolean; expires_in: number
}
export interface RuntimeNode {
  root_edit_supported?: boolean
  root_change?: { id: string; path: string; status: 'pending' | 'applied' | 'failed' } | null
  id: string; name: string; hostname: string; username: string
  /** 最近一次注册或心跳的来源 IP（经 NAT 时是出口 IP）；升级前未记录时为 null。 */
  ip: string | null
  platform: string; architecture: string; environment: string; workspace_root: string
  version: string; online: boolean; is_active: boolean; draining: boolean
  heartbeat_at: string | null; service_status: string; team_id: string | null; team_name: string | null
  /** 节点并发上限与当前进行中的调用数；Daemon 未上报时为 null。 */
  max_concurrent: number | null; active_calls: number | null
  /** 节点 config.json 的 Git 主机白名单（只读）；旧版 Daemon 未上报时为 null。 */
  git_hosts: string[] | null
  /** CLI 继承到的出站代理（只读）；旧版 Daemon 未上报时为 null。pending 表示配置改过、重启后才生效。 */
  proxy: { source: 'coreman' | 'environment' | 'none'; url: string; pending: boolean } | null
  /** private 只有所有者能选；所有者是生成安装链接的人，迁移前注册的可能为空。 */
  visibility: Visibility; owner_id: string | null; owner_name: string | null
  /** 当前用户是所有者或管理员，可以编辑、启停、删除。 */
  can_manage: boolean
  capabilities: Record<string, Capability>; backends: RelayOut[]
}
export interface InstallLink {
  id: string; name: string; workspace_root: string; team_id: string | null; visibility: Visibility
  state: 'ready' | 'used' | 'expired' | 'revoked'; expires_at: string; created_at: string
  node_id: string | null; command?: string; url?: string
}
export interface InstallInput {
  name: string; workspace_root: string; team_id: string | null; visibility: Visibility
  /** ca_pem：私有 CA 证书（PEM，≤64 KB）；留空时不传该键。 */
  options: { control_proxy?: string; environment?: string; proxy: string; ca_pem?: string; claude_path: string; codex_path: string; git_hosts: string[]; max_concurrent: number }
}
/** 迁出节点时一位员工的结论：planned 只在预览里出现，queued 是已经排了切换作业。 */
export interface EvacuateItem {
  bot_id: string; bot_key: string; bot_name: string; from_runtime: string
  status: 'planned' | 'queued' | 'no_candidate' | 'skipped' | 'denied' | 'failed'
  reason: string | null
  target: { relay_id: string; runtime: string; provider: string; account: string; tier: number; lossy: boolean; capacity: string } | null
  task_id: number | null
}
export interface EvacuateReport {
  node: { id: string; name: string }; provider: string | null; dry_run: boolean
  /** 这次是否允许把员工换到另一种 AI 上。 */
  cross_backend: boolean
  items: EvacuateItem[]; counts: Partial<Record<EvacuateItem['status'], number>>
  /** 只因为没允许换到另一种 AI 而留在原处的员工数。 */
  cross_only: number
  /** 这台节点上不随迁出移动的个人助理个数。 */
  assistants: number
  /** 已经换到别处的员工留在这台节点上、没接过去的会话数与在跑的后台任务数（上限）。 */
  left_behind: { sessions: number; background_runs: number }
  /** 节点此刻是否在排空；旧版本的接口不报。 */
  draining?: boolean
}
/** 绑定在实例上的一位 AI 员工，及最近几天经这个实例产生的用量；未上报的 Token、费用为 null。 */
export interface RuntimeBotUsage {
  bot_id: string; bot_key: string; name: string; avatar_url: string | null
  kind: 'standard' | 'assistant'; enabled: boolean; model: string
  relay_id: string; runtime_name: string | null; model_provider: string
  messages: number; input_tokens: number | null; output_tokens: number | null
  cache_read_tokens: number | null; cache_creation_tokens: number | null; cost_usd: number | null
  tokens_measured: number; cost_measured: number
}
export const runtimeBotUsage = (relayIds: string[], days: number) => {
  const params = new URLSearchParams(relayIds.map(id => ['relay_id', id]))
  params.set('days', String(days))
  return call<{ days: number; since: string; items: RuntimeBotUsage[] }>(http.get('/api/admin/relay-servers/bot-usage', { params }))
}
/** 重新分配方案里的一个账号（同一种 AI、当前席位同一账号的实例共用一份额度）。百分比没有数据为 null。 */
export interface RebalancePool {
  provider: string; account: string
  runtimes: { relay_id: string; name: string }[]
  state: 'ok' | 'tight' | 'exhausted' | 'unknown'
  used_7d: number | null; resets_7d: string | null
  used_5h: number | null; resets_5h: string | null
  capacity_tokens: number | null
  capacity_source: 'measured' | 'provider' | 'global' | 'unmetered' | 'unknown'
  window_tokens: number
  /** 按方案前 / 后排在这里的员工，算到 7 天重置时预计用到的百分比；容量未知为 null。 */
  projected_before: number | null; projected_after: number | null
  /** 按方案前 / 后排在这里的员工最近 7 天的用量，一个完整的 7 天周期会用到的百分比；容量未知为 null。 */
  week_before: number | null; week_after: number | null
  /** 按方案前 / 后排在这里的员工逐小时的用量叠在一起，最忙的 5 小时占一个 5 小时窗口的百分比；没有 5 小时窗口或估不出为 null。 */
  peak_before: number | null; peak_after: number | null
  /** 一个 5 小时窗口相当于 7 天额度的多少（0–1），以及它是怎么估出来的。 */
  share_5h: number | null
  share_5h_source: 'history' | 'window' | 'provider' | 'unknown'
  bots_before: number; bots_after: number
}
export interface RebalanceSide { relay_id: string; runtime: string; provider: string; model: string | null }
export type RebalanceReason =
  | 'priority' | 'over' | 'over_week' | 'over_5h' | 'exhausted' | 'unavailable'
  | 'fits' | 'idle' | 'no_better' | 'busy_5h' | 'nowhere'
  | 'not_ready' | 'in_flight' | 'no_permission'
export interface RebalanceItem {
  bot_id: string; bot_key: string; name: string; avatar_url: string | null
  model_pinned: boolean; weekly_tokens: number; messages: number
  /** 方案要把它换到别处；`movable` 为假的员工不参与（原因在 reason）。 */
  changed: boolean; movable: boolean; reason: RebalanceReason
  /** 换到另一种 AI（模型会变）。 */
  lossy: boolean
  from: RebalanceSide; to: RebalanceSide
}
export interface RebalancePlan {
  /** `fill_pct`：为了换到更优先的 AI 而挪时，去处装完不超过的百分比。 */
  computed_at: string; target_pct: number; fill_pct: number; priority: string[]
  pools: RebalancePool[]; items: RebalanceItem[]; assistants: number
}
export interface RebalanceApplied { bot_id: string; status: 'queued' | 'skipped' | 'denied' | 'failed'; reason: string | null; task_id: number | null }
export const runtimeRebalance = {
  plan: () => call<RebalancePlan>(http.get('/api/admin/runtime-rebalance', { timeout: 120000 })),
  apply: (moves: { bot_id: string; from_relay_id: string; to_relay_id: string; model: string | null }[]) =>
    call<{ items: RebalanceApplied[]; counts: Record<string, number> }>(
      http.post('/api/admin/runtime-rebalance/apply', { moves }, { timeout: 300000 }),
    ),
}
const base = '/api/admin/runtime-nodes'
export const runtimeNodes = {
  refreshLogin: (node: string, provider: string) =>
    call<null>(http.post(`${base}/${node}/${provider}/refresh-login`, {}, { timeout: 180000 })),
  list: () => call<RuntimeNode[]>(http.get(base)),
  /** team_id 传 null 表示改为公共池；不传表示不改团队。 */
  patch: (id: string, body: { name?: string; workspace_root?: string; team_id?: string | null; visibility?: Visibility; is_active?: boolean; draining?: boolean }) => call<null>(http.patch(`${base}/${id}`, body)),
  remove: (id: string) => call<null>(http.delete(`${base}/${id}`)),
  /** 迁出节点上的 AI 员工：dryRun 只返回每位员工会换到哪，不改任何东西。员工多时要逐个校验、排作业，放宽超时。 */
  evacuate: (id: string, body: { provider: string | null; cross_backend: boolean }, dryRun: boolean) =>
    call<EvacuateReport>(http.post(`${base}/${id}/evacuate`, body, { params: dryRun ? { dry_run: true } : {}, timeout: 300000 })),
  createLink: (body: InstallInput) => call<InstallLink>(http.post(`${base}/install-links`, body)),
}
const seatBase = (node: string, provider: string) => `${base}/${node}/${provider}/seats`
export const runtimeSeats = {
  create: (node: string, provider: string, label: string) =>
    call<{ seat_id: string; seats: SeatState[] }>(http.post(seatBase(node, provider), { label }, { timeout: 150000 })),
  startLogin: (node: string, provider: string, seat: string, method: 'oauth' | 'token' = 'oauth') =>
    call<SeatLogin>(http.post(`${seatBase(node, provider)}/${seat}/login`, { method }, { timeout: 150000 })),
  completeLogin: (node: string, provider: string, seat: string, body: { session_id: string; code?: string } | { method: 'import_token'; token: string }) =>
    call<{ seats: SeatState[] }>(http.post(`${seatBase(node, provider)}/${seat}/login/complete`, body, { timeout: 150000 })),
  activate: (node: string, provider: string, seat: string) =>
    call<{ seats: SeatState[] }>(http.post(`${seatBase(node, provider)}/${seat}/activate`)),
  pause: (node: string, provider: string, seat: string) =>
    call<{ seats: SeatState[]; moving: boolean; auto_switch_mode: string }>(http.post(`${seatBase(node, provider)}/${seat}/pause`)),
  resume: (node: string, provider: string, seat: string) =>
    call<{ seats: SeatState[] }>(http.post(`${seatBase(node, provider)}/${seat}/resume`)),
  remove: (node: string, provider: string, seat: string) =>
    call<{ seats: SeatState[] }>(http.delete(`${seatBase(node, provider)}/${seat}`)),
  /** 用这个席位读一次额度；observed 为 false 表示没有读到用量。 */
  probeQuota: (node: string, provider: string, seat: string) =>
    call<{ observed: boolean; seats: SeatState[] }>(http.post(`${seatBase(node, provider)}/${seat}/quota-probe`, {}, { timeout: 150000 })),
}
