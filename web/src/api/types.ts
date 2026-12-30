export interface Page<T> { items: T[]; total: number; page: number; per_page: number }
export type Role = 'platform_admin' | 'ai_committee' | 'team_lead' | 'member'
export type Platform = 'wecom' | 'feishu'

export interface UserOut {
  id: string; login_name: string | null; display_name: string
  avatar_url: string | null; status: 'active' | 'disabled'; locale: 'zh' | 'ja' | 'en'; role: Role
  source: 'sync' | 'bootstrap' | 'manual' | 'service'; team_id: string | null; team_name: string | null
  // 明细字段只对 ai_committee / platform_admin 下发；列表、详情与 PATCH 回显都按操作者角色裁剪。
  email?: string | null; mobile?: string | null
  position?: string | null; skills?: string | null; bot_accessible?: boolean; manual_fields?: string[]
  last_login_at?: string | null; identities?: { platform: Platform; platform_user_id: string }[]; departments?: string[]
}
export type UserPatch = Partial<Pick<UserOut, 'team_id' | 'role' | 'locale' | 'bot_accessible' | 'position' | 'skills' | 'status'>>
export interface RuleIn { platform: Platform | null; dept_path_contains: string; sort_order: number }
export interface TeamOut {
  id: string; slug: string; name_zh: string; name_ja: string | null; name_en: string | null
  sort_order: number; enabled: boolean; is_default: boolean; member_count: number; rules: (RuleIn & { id: string })[]
}
export type TeamIn = Omit<TeamOut, 'id' | 'member_count' | 'rules'>
export interface DeptNode { id: string; platform_dept_id: string; name: string; path: string; sort_order: number; member_count: number; children: DeptNode[] }
export interface PlatformAppOut {
  id: string; platform: Platform; name: string; capabilities: string[]; corp_id: string | null; app_id: string | null
  callback_url?: string | null
  secret: string; callback_token: string | null; callback_aes_key: string | null; extra: Record<string, unknown>
  enabled: boolean; version: number; created_at: string; updated_at: string
}
export type PlatformAppIn = Omit<PlatformAppOut, 'id' | 'version' | 'created_at' | 'updated_at' | 'callback_url'>
export interface SyncRun { id: number; status: 'running' | 'success' | 'failed' | 'aborted'; started_at: string; finished_at: string | null; stats: Record<string, unknown>; error: string | null; triggered_by: string | null }
/** 登录方式：扫码平台是否配置；`oidc` 是通用 OIDC 登录按钮上显示的名字，没配为 null。 */
export interface Providers { wecom: boolean; feishu: boolean; oidc?: string | null; password?: boolean; deployment?: 'standard' | 'quickstart'; public_http?: boolean; assistant_unreachable?: boolean; first_run_hint?: boolean }
/** 登录页内嵌扫码：飞书扫码组件的授权地址。 */
export interface FeishuQr { goto: string }
/** 登录页内嵌扫码：企业微信登录组件（ww.createWWLoginPanel）的参数。 */
export interface WecomQr { appid: string; agentid: string; redirect_uri: string; state: string }

// ---- 运行时、模型目录、机器人、审计与设置 ----

export type HealthStatus = 'healthy' | 'down' | 'auth_fail' | 'timeout' | 'unknown'
export type ModelsMode = 'inherit' | 'restricted'
export type Visibility = 'all' | 'admins' | 'private'
export type Backend = 'claude' | 'antigravity' | 'codex' | 'opencode'
export type EffortLevel = 'low' | 'medium' | 'high' | 'xhigh' | 'max'
/** 限额百分比：后端是 Numeric 列，序列化后可能是数字也可能是数字字符串，取值一律过 Number()。 */
export type Pct = number | string | null

// ---- 外部模型供应商与实例绑定 ----

export type ProviderProtocol = 'anthropic' | 'openai_responses' | 'openai_chat'

export interface ProviderModelEntry {
  id: string
  display_name?: string | null
}

export interface ModelProviderOut {
  id: string
  slug: string
  display_name: string
  endpoints: Partial<Record<ProviderProtocol, string>>
  models: ProviderModelEntry[]
  api_key_masked: string
  has_api_key: boolean
  extra_headers: Record<string, string>
  has_extra_headers: boolean
  is_active: boolean
  version: number
  created_at: string
  updated_at: string
}

export interface ModelProviderIn {
  slug: string
  display_name: string
  endpoints: Partial<Record<ProviderProtocol, string>>
  api_key: string
  extra_headers?: Record<string, string> | null
  models: ProviderModelEntry[]
  is_active: boolean
}

export interface ModelProviderPatch {
  slug?: string
  display_name?: string
  endpoints?: Partial<Record<ProviderProtocol, string>>
  api_key?: string
  extra_headers?: Record<string, string> | null
  models?: ProviderModelEntry[]
  is_active?: boolean
  version?: number
}

export interface ProviderTestIn {
  protocol?: ProviderProtocol | null
  model_id?: string | null
}

export interface ProviderTestOut {
  ok: boolean
  protocol: string
  model_id: string
  status_code: number | null
  latency_ms: number
  message: string
}

export interface ProviderBindingSummary {
  id: string
  provider_id: string
  provider_slug: string | null
  provider_display_name: string | null
  provider_active: boolean
  protocol: string
  allowed_models: string[]
  effective_models: string[]
  is_active: boolean
}

export interface ProviderBindingOut extends ProviderBindingSummary {
  relay_server_id: string
  created_at: string
  updated_at: string
}

export interface ProviderBindingIn {
  provider_id: string
  protocol?: string | null
  allowed_models: string[]
  is_active?: boolean
}

export interface ProviderBindingPatch {
  protocol?: string | null
  allowed_models?: string[]
  is_active?: boolean
}

/** 运行时列表项：旧的手工部署字段（主机、端口、SSH/chroot、agent 令牌）后端已不再下发。 */
export interface RelayOut {
  driver_health?: RuntimeHealthObservation | null
  model_health?: RuntimeHealthObservation | null
  last_model_failure?: RuntimeHealthObservation | null
  quota_observation?: QuotaObservation | null
  unavailable_reason?: 'disabled' | 'root_pending' | 'not_installed' | 'login_required' | 'unknown' | 'seat_paused' | null
  runtime_node_id?: string | null; runtime_name?: string | null; workspace_root?: string | null
  /** 节点心跳是否新鲜（与运行时页的「在线」同源）。 */
  runtime_online?: boolean
  id: string; name: string; relay_url: string
  model_provider: string; supported_models_mode: ModelsMode; supported_models: string[] | null
  effective_models: string[]; default_model: string | null
  /** 管理员关闭后，该实例不暴露节点本地订阅模型（用于锁定纯外部模型节点）；旧版服务端缺省为 true。 */
  allow_subscription_models?: boolean
  /** 该实例绑定的外部模型供应商（不含密钥）；旧版服务端不返回。 */
  provider_bindings?: ProviderBindingSummary[]
  team_id: string | null; team_name: string | null; visibility: Visibility
  description: string | null; is_active: boolean
  /** 在个人助理池里：只给个人助理用。 */
  assistant_pool?: boolean
  assistant_sandbox?: boolean
  rate_limit_5h_used_pct: Pct; rate_limit_5h_resets_at: string | null
  rate_limit_7d_used_pct: Pct; rate_limit_7d_resets_at: string | null
  rate_limit_probed_at: string | null
  /** 当前席位登录的账号（邮箱小写；OpenCode 是服务商名）与套餐；换席位后跟着变。升级前的服务端不返回。 */
  account?: string | null; plan_type?: string | null
  /** 旧版切席位时存的快照，不再写入；各席位的额度见节点 capabilities 里席位的 quota。 */
  seat_quotas?: Record<string, { rate_limit_5h_used_pct: Pct; rate_limit_5h_resets_at: string | null; rate_limit_7d_used_pct: Pct; rate_limit_7d_resets_at: string | null; quota_observation?: QuotaObservation | null }>
  health_status: HealthStatus; health_checked_at: string | null; health_detail: string | null
  health_latency_ms: number | null; health_fail_count: number
  relay_version: string | null; relay_mode: string | null
  bot_count: number; version: number; created_at: string; updated_at: string
}

export interface RuntimeHealthObservation {
  status: HealthStatus; observed_at: string | null; check_kind: string
  reply_verified?: boolean; requested_model?: string | null; model?: string | null
  detail?: string | null; error_code?: string | null; seat_id?: string | null
}
export interface QuotaObservation {
  plan_type?: string | null; account_verified?: boolean | null
  read_status?: string; error_code?: string | null; last_attempt_at?: string | null
  windows?: Partial<Record<'five_hour' | 'seven_day', {
    used_percentage?: number | null; resets_at?: string | null; observed_at?: string | null
    applicability?: string; status?: string
  }>>
}

export interface RelayModels { provider: string; mode: ModelsMode; models: string[]; default: string | null }
export interface RelayHealth {
  status: HealthStatus; detail: string | null; latency_ms: number
  backend: string | null; version: string | null; mode: string | null
}
export interface ProbeResult { health: RelayHealth; added_models: string[]; relay: RelayOut }

export interface CatalogOut {
  provider: string; model: string; display_name: string | null; is_default: boolean
  retired: boolean; supports_xhigh: boolean; supports_max: boolean; sort_order: number; backend: Backend
  /** 调度员派活时哪一档用它；空 = 不参与。 */
  work_tier?: WorkTier | null
}
export type WorkTier = 'fast' | 'standard' | 'deep'
export type CatalogIn = Omit<CatalogOut, 'backend'>
export type CatalogPatch = Partial<Omit<CatalogOut, 'provider' | 'model' | 'backend'>>
export interface CatalogReplaceIn {
  provider: string
  new: string
  old: string[]
  display_name?: string | null
  supports_xhigh?: boolean
  supports_max?: boolean
  make_default?: boolean
  dry_run?: boolean
}
export interface CatalogReplacePlan {
  provider: string
  new: string
  old: string[]
  created: boolean
  default_before: string | null
  default_after: string | null
  bots: { id: string; name: string; model: string; effort_level: string | null; new_effort_level: string | null }[]
  relays: { id: string; name: string; before: string[]; after: string[] }[]
}

export interface BotPermissions {
  role: 'creator' | 'admin' | null
  can_view_sensitive: boolean; can_view_env_full: boolean; can_edit: boolean
  can_switch_relay: boolean; can_toggle: boolean; can_delete: boolean
  can_manage_members: boolean; can_reassign_team: boolean
}
export type GroupObserveMode = 'off' | 'shadow' | 'on'
/** 额度用完时自动换运行时的范围：都可换、只跟着换席位、不换。 */
export type BotAutoSwitch = 'on' | 'same_model' | 'seat_only' | 'off'
/** 全平台自动切换的档位：不做、只记录会换到哪、自动切换。 */
export type AutoSwitchMode = 'off' | 'observe' | 'on'
/** 群聊角色：普通员工，或只负责把群里的事分派给员工的调度员。 */
export type GroupRole = 'member' | 'dispatcher'
export interface BotOut {
  id: string; bot_key: string; platform: Platform; name: string; description: string
  avatar_url: string | null; enabled: boolean
  team_id: string | null; team_name: string | null
  created_by: string; created_by_name: string | null
  relay_server_id: string | null; relay_name: string | null; relay_url: string | null
  model: string; backend: Backend; working_dir: string
  // pending / failed 时任务不会被认领：详情页要显著提示。
  workspace_state: string; workspace_error: string | null
  verbosity_level: number; effort_level: EffortLevel | null
  sse_timeout_seconds: number
  welcome_message: string | null
  rich_cards: boolean
  dev_mode: boolean
  group_observe: GroupObserveMode
  group_observe_scope: string
  group_role: GroupRole
  unprompted_system_tokens: boolean
  auto_switch: BotAutoSwitch
  /** 个人助理固定只换席位，auto_switch 是有效值、不可改；旧服务端不带这个键，按 false 处理。 */
  auto_switch_locked?: boolean
  /** 固定模型：平台替它换运行时时不换到另一种 AI；旧服务端不带这个键，按 false 处理。 */
  model_pinned?: boolean
  /** 部署配了判断服务（OPENAI_API_KEY）才能开启群聊旁听。 */
  group_observe_ready: boolean
  member_count: number; allowed_user_count: number
  permissions: BotPermissions; version: number; created_at: string; updated_at: string
  /** 只有列表接口下发：进行中（claimed / running）的任务数与最近一条的开始时间；没有时为 null。 */
  active_tasks?: { count: number; latest_started_at: string | null } | null
  // 敏感字段：只有 permissions.can_view_sensitive / can_view_env_full 时后端才下发。
  // notify_webhook_url 也在内（企微群机器人的 key 就在 URL 里），且只回脱敏值。
  system_prompt?: string
  notify_webhook_url?: string | null
  credentials?: Record<string, string>
  env_vars?: Record<string, string>
  env_vars_full?: Record<string, string>
}

/** 员工手上进行中的一条任务；triggered_by 是触发人的显示名，查不到时为 null。 */
export interface BotActiveTaskOut {
  id: number; kind: string; status: string; started_at: string | null
  chat_type: 'single' | 'group' | null; triggered_by: string | null
}
export interface BotIn {
  bot_key: string; platform: Platform; name: string; description: string
  avatar_url: string | null; team_id: string | null; relay_server_id: string | null
  model: string; working_dir: string; system_prompt: string
  verbosity_level: number; effort_level: EffortLevel | null
  sse_timeout_seconds: number
  credentials: Record<string, string>; env_vars: Record<string, string>
  welcome_message: string | null
  /** 飞书回复用富卡片（图表、表格、指标块等）。 */
  rich_cards: boolean
  /** 开发模式：Git 工作目录按会话建 worktree，改动走 PR 合进主干。 */
  dev_mode: boolean
  /** 群聊旁听（只能在编辑时修改）：off 只处理 @；shadow 只判断并记录；on 判断该说话时主动插话。 */
  group_observe?: GroupObserveMode
  group_observe_scope?: string
  group_role?: GroupRole
  /** 没人点名的轮次（插话、调度、告警）也下发 env / mcp 系统的令牌（只能在编辑时修改）；默认不下发。 */
  unprompted_system_tokens?: boolean
  /** 额度用完时自动换运行时的范围（只能在编辑时修改）；默认 on。 */
  auto_switch?: BotAutoSwitch
  /** 固定模型（只能在编辑时修改）：平台替它换运行时时不换到另一种 AI；默认不固定。 */
  model_pinned?: boolean
  enabled: boolean
  /** 扫码创建的飞书应用：凭证由服务端扫码会话交付，credentials 必须为空。 */
  feishu_registration_id?: string | null
  /** 扫码创建的企业微信机器人：凭证由服务端扫码会话交付，credentials 留空。 */
  wecom_provision_id?: string | null
}
export type BotPatch = Partial<Omit<BotIn, 'bot_key' | 'platform' | 'enabled' | 'feishu_registration_id' | 'wecom_provision_id'>>
export interface SwitchRelayIn { relay_server_id: string; model?: string | null; workspace_mode?: 'copy' | 'existing'; target_directory?: string; allow_stored_memory?: boolean }
export interface SwitchRelayOut {
  old_relay_id: string | null; new_relay_id: string
  old_model: string; new_model: string; bot: BotOut
}
/** 后台切换作业：result.ok=false 是被规则挡下（message 是原因），status=failed/cancelled 看 error。 */
export interface SwitchJobOut {
  task_id: number
  status: 'queued' | 'claimed' | 'running' | 'succeeded' | 'failed' | 'cancelled'
  phase: string | null
  result: { ok: boolean; message?: string; old_relay_id?: string | null; new_relay_id?: string; old_model?: string; new_model?: string } | null
  error: string | null
  bot?: BotOut
}
export interface BotMemberOut { user_id: string; login_name: string | null; display_name: string; added_at: string; added_by: string | null }
export interface AllowedUserOut { user_id: string; login_name: string | null; display_name: string }

export interface AuditLogOut {
  id: number; actor_id: string | null; actor_login: string | null; action: string
  target_type: string | null; target_id: string | null
  diff: Record<string, unknown> | null; ip: string | null; created_at: string
}

/** 提示词段落键的短名，顺序即 `coreman/core/prompting/defaults.py::PROMPT_DEFAULTS_BY_KEY`。 */
export const PROMPT_SEGMENTS = [
  'org_context', 'security_policy', 'codex_contract', 'runtime_mode', 'cron_mode', 'runtime_tail',
  'verbosity_1', 'verbosity_2', 'verbosity_3',
] as const
export type PromptSegment = (typeof PROMPT_SEGMENTS)[number]
export type PromptSettings = { [K in PromptSegment as `prompt_${K}`]: string }

/** 个人助理的开通范围：`listed` 时只有名单里的人与部门（含下级部门）能开通。 */
export interface AssistantEligibility { mode: 'all' | 'listed'; department_ids: string[]; user_ids: string[] }
export type AssistantBackend = 'claude' | 'codex'
/** 个人助理的平台设置（`coreman/core/settings_schema.py`）。 */
export interface AssistantPlatformSettings {
  assistant_eligibility: AssistantEligibility
  /** 开通时按顺序挑第一个助理池里有可用节点的。 */
  assistant_backends: AssistantBackend[]
  /** 每个运行时节点同时跑的助理轮次上限，1–32。 */
  assistant_node_concurrency: number
  /** 每位助理每天的轮次预算默认值，10–20000。 */
  assistant_daily_turn_budget: number
  assistant_web_domains: string[]
}
export interface SettingsOut extends PromptSettings, Partial<AssistantPlatformSettings> {
  bootstrap_admin_enabled: boolean
  feishu_login_enabled: boolean
  wecom_login_enabled: boolean
  /** 由模型目录里标记为默认的模型派生，只读；目录为空或全部退役时为 null。 */
  default_model: string | null
  default_verbosity_level: number
  default_effort_level: EffortLevel | null
  /** 全局上下文压缩阈值（token）：设置后运行时驱动在 Agent 内原生压缩；null = 用各运行时默认。 */
  max_context_tokens?: number | null
  session_ttl_hours: number
  jwt_issuer: string
  /** 全局并发闸门：worker 同时在跑的任务上限，其中 fast 车道独占的名额。 */
  max_concurrent_tasks: number
  fast_lane_slots: number
  /** 企微模板卡片左上角的来源图标；空串表示不显示图标。 */
  card_icon_url: string
  /** 允许扫码创建企业微信机器人；关闭后新建企微员工只能手动填写凭证。 */
  wecom_qr_provisioning_enabled: boolean
  /** 群聊旁听：判断概率阈值、防抖时长、最长等待、机器人连续发言熔断。 */
  group_observe_threshold: number
  group_observe_quiet_seconds: number
  group_observe_max_wait_seconds: number
  group_observe_bot_streak_limit: number
  busy_confirm_minutes: number
  /** 运行时账号额度用完时自动换运行时：off 不做，observe 只记录会换到哪，on 自动切换。 */
  auto_switch_mode: AutoSwitchMode
  work_task_tier_mode: AutoSwitchMode
  /** 任务平台发卡片用的飞书员工（编号，空串 = 不指定）：任务和哪位 AI 员工都无关时用它发。 */
  work_task_notifier_bot_id: string
}
/** default_model 只读：PUT 带这个键后端会 422。 */
export type SettingsPatch = Partial<Omit<SettingsOut, 'default_model'>>
export type SettingsDefaults = Pick<SettingsOut, 'default_model' | 'default_verbosity_level' | 'default_effort_level'>
  & Partial<Pick<SettingsOut, 'wecom_qr_provisioning_enabled'>>

// ---- 对话记录、运行状态、并发与提示词设置 ----

/** 对话记录状态（`coreman/core/db/models/logs.py::CHAT_LOG_STATUSES`）。 */
export type ChatLogStatus = 'running' | 'success' | 'error' | 'timeout' | 'stopped' | 'ask_user' | 'failed'
/** 会话类型（同上 `CHAT_TYPES`）。 */
export type ChatType = 'single' | 'group' | 'cron'

export interface ChatLogOut {
  id: number; bot_id: string; bot_key: string; bot_name?: string | null; platform: string
  user_id: string | null; user_login: string | null; user_name: string | null
  chat_type: ChatType; chat_id: string | null; session_key: string | null
  relay_session_id: string | null; model: string | null; stream_id: string | null; task_id: number | null
  message_type: string; message_preview: string | null; response_preview: string | null
  tools_used: string[]; status: ChatLogStatus; error_code: string | null; latency_ms: number | null
  input_tokens: number | null; output_tokens: number | null
  cache_read_tokens: number | null; cache_creation_tokens: number | null
  request_at: string; response_at: string | null
  // 只有详情端点 `GET /api/admin/chat-logs/{id}` 才下发的全文字段；列表项里一律 undefined。
  message_content?: string | null
  quoted_content?: string | null
  file_info?: Record<string, unknown> | null
  response_content?: string | null
  error_message?: string | null
  relay_server_id?: string | null
  cost_usd?: number | null
  /** 这一轮签发过的业务系统令牌（只有标识，不含令牌），用来和业务系统日志的 token_id 对账。 */
  business_tokens?: BusinessTokenIssue[]
  /** 个人助理调度这位员工的那一轮：不是发起的所有者本人，正文、引用、附件、报错与工具清单都不下发。 */
  content_withheld?: boolean
  /** 个人助理的内容读不出来：不是所有者本人，或所有者的数据密钥已销毁；正文为空。 */
  content_locked?: boolean
}
export interface BusinessTokenIssue {
  system_key: string; provider: string; audience: string; subject: string
  token_id: string | null; issued_at: string | null; expires_at: string | null
}
export interface ChatLogByBot {
  bot_id: string; bot_key: string; bot_name?: string | null; total: number
  /** 后端口径：`status IN (error, timeout, failed)` 的合计，不是只数 error。 */
  success: number; error: number; avg_latency_ms: number | null
}
export interface ChatLogPage extends Page<ChatLogOut> {
  /**
   * 按关键词搜索又没给时间范围时，接口只查最近这么多天；没套这个默认范围（没带关键词，或明确给了
   * 起止时间、全部时间）时是 null。页面按它如实显示，不自己推算。升级前的接口没有这个字段。
   */
  keyword_window_days?: number | null
}
export interface ChatLogStats {
  total: number
  /** 同 `ChatLogPage.keyword_window_days`：统计与列表套的是同一个默认时间范围。 */
  keyword_window_days?: number | null
  /** 只含出现过的状态。 */
  by_status: Record<string, number>
  avg_latency_ms: number | null
  tokens: { input: number; output: number; cache_read: number; cache_creation: number }
  by_bot: ChatLogByBot[]
}

export interface RuntimeInstance {
  id: string; service: string; version: string; started_at: string; heartbeat_at: string
  /** 后端算好的活体判定（60 秒内有心跳）。 */
  alive: boolean
  capacity: number | null; running: number
  drain_requested_at: string | null; stopped_at: string | null
}
/** 租约连接态（`coreman/core/db/models/bus.py::CONNECTION_STATES`）。 */
export type ConnectionState = 'disconnected' | 'connecting' | 'subscribed' | 'kicked' | 'auth_failed'
export interface RuntimeLease {
  bot_id: string; bot_key: string; bot_name: string; platform: string
  holder_instance: string | null; generation: number; connection_state: ConnectionState
  acquired_at: string | null; heartbeat_at: string | null
  drain_requested_by: string | null; released_at: string | null
}
export interface RuntimeQueue {
  queued: { normal: number; fast: number }
  claimed: number; running: number
  outbox_pending: number; outbox_failed: number; streams_active: number
}
/** 任务状态（同上 `TASK_STATUSES`）。 */
export type TaskStatus = 'queued' | 'claimed' | 'running' | 'succeeded' | 'failed' | 'cancelled' | 'timed_out'
export interface RuntimeTask {
  id: number; bot_id: string; bot_key: string | null; bot_name?: string | null; kind: string; lane: string; priority: number
  session_key: string | null; status: TaskStatus; claimed_by: string | null; run_after: string
  claimed_at: string | null; started_at: string | null; heartbeat_at: string | null
  cancel_requested_at: string | null; cancel_reason: string | null; attempts: number
}
export interface RuntimeOutboxItem {
  id: number; bot_id: string | null; bot_key: string | null; bot_name?: string | null; kind: string; dedupe_key: string; status: string
  attempts: number; not_before: string; last_error: string | null; created_at: string; sent_at: string | null
}
/** 排空目标：实例与机器人严格二选一，两个都给或都不给后端返回 422。 */
export interface DrainIn { instance_id?: string; bot_key?: string }

// ---- 仓库放行 ----

/** 仓库类型（`coreman/api/routers/repo_gates.py`）：面向外部用户 / 内部系统。 */
export type RepoGateKind = 'external' | 'internal'
/** 放行人按登记的顺序给出；已停用的照样列出，`active` 为 false。 */
export interface RepoGateApprover { id: string; name: string; active: boolean }
/** 发到一个环境跑哪个 workflow 文件；输入的值里 {tag} 是要发的版本。`migrate_inputs`：带表结构改动时才加上的输入；`verify` 是 false 的合并后不先复测。 */
export interface RepoRelease { env: string; workflow: string; inputs: Record<string, string>; migrate_inputs?: Record<string, string>; verify?: boolean }
export interface RepoGateOut {
  repo: string; kind: RepoGateKind; approvers: RepoGateApprover[]; note: string; releases: RepoRelease[]
  /** 上线后要不要做线上验收。 */
  watch_live: boolean
  /** 没有发布流程，合并后手工生效：不发发布卡。 */
  by_hand: boolean
  updated_by: string | null; updated_at: string | null
}
export interface RepoGateIn { kind: RepoGateKind; approvers: string[]; note: string; releases: RepoRelease[]; watch_live: boolean; by_hand: boolean }

// ---- 公告 ----

/** 公告范围（`coreman/api/routers/announcements.py::Scope`）。 */
export type AnnouncementScope = 'global' | 'relay' | 'bot'
/** 只看时间窗推导，不看 `is_active`：「停用了但还在窗口里」与「启用了但还没到点」是两回事。 */
export type AnnouncementTimeStatus = 'pending' | 'active' | 'expired'

export interface AnnouncementOut {
  id: string; scope: AnnouncementScope
  relay_server_id: string | null; relay_name: string | null
  bot_id: string | null; bot_key: string | null; bot_name: string | null
  content: string; is_active: boolean
  start_at: string | null; end_at: string | null
  time_status: AnnouncementTimeStatus
  created_by: string | null; created_at: string; updated_at: string
}
/** 范围与目标必须匹配（global 两个都为空、relay 只给 relay_server_id、bot 只给 bot_id），否则后端 422。 */
export interface AnnouncementIn {
  scope: AnnouncementScope
  relay_server_id?: string | null
  bot_id?: string | null
  content: string
  is_active: boolean
  start_at: string | null
  end_at: string | null
}
