import type * as admin from '@/api/admin'
import type * as advice from '@/api/advice'
import type * as alerts from '@/api/alerts'
import type * as apiAccess from '@/api/apiAccess'
import type * as assistantsAdmin from '@/api/assistantsAdmin'
import type * as autoSwitch from '@/api/autoSwitch'
import type * as client from '@/api/client'
import type * as collaboration from '@/api/collaboration'
import type * as cron from '@/api/cron'
import type * as feishuApps from '@/api/feishuApps'
import type * as feishuAuthorizations from '@/api/feishuAuthorizations'
import type * as groupObserve from '@/api/groupObserve'
import type * as healthReport from '@/api/healthReport'
import type * as infrastructure from '@/api/infrastructure'
import type * as knowledge from '@/api/knowledge'
import type * as memories from '@/api/memories'
import type * as modelProviders from '@/api/modelProviders'
import type * as myAssistant from '@/api/myAssistant'
import type * as onboarding from '@/api/onboarding'
import type * as personalCredentials from '@/api/personalCredentials'
import type * as runtimeNodes from '@/api/runtimeNodes'
import type * as selfReminders from '@/api/selfReminders'
import type * as skills from '@/api/skills'
import type * as statistics from '@/api/statistics'
import type * as wecomBinding from '@/api/wecomBinding'
import type * as wecomBots from '@/api/wecomBots'
import type * as workTasks from '@/api/workTasks'
import type * as workspace from '@/api/workspace'
import type { BotIn, BotPatch } from '@/api/types'

/**
 * web/src/api 每个请求函数的样例参数，apiContract.spec.ts 逐条真的调用并录下发出的请求。
 * 请求体要把类型里声明的字段填全（同一个函数可以给几组，合起来填全即可），编号类参数用下面的常量，
 * 不要和地址里的固定词相同：地址里等于参数的那几段会被认成路径参数。
 */
// eslint-disable-next-line @typescript-eslint/no-explicit-any
type Fn = (...args: any[]) => unknown
type Calls<T> = T extends Fn ? Parameters<T>[] : { [K in keyof T as T[K] extends Fn ? K : never]: T[K] extends Fn ? Parameters<T[K]>[] : never }

const rows = new WeakSet<object>()
/** 函数从整行里取了、样例却没给的字段：值是 undefined，请求体里根本看不出来，要单独记。 */
export const unfilled = new Set<string>()
/** 整行数据作参数、函数只取其中几项的：只填用到的，不要求填全。 */
function row<T extends object>(part: Partial<T>): T {
  const watched = new Proxy(part, {
    get(target, key) {
      if (typeof key === 'string' && key !== 'toJSON' && !(key in target)) unfilled.add(key)
      return Reflect.get(target, key) as unknown
    },
  })
  rows.add(watched)
  return watched as T
}
export const isRow = (value: object) => rows.has(value)

const id = (n: number) => `00000000-0000-4000-8000-0000000000${String(n).padStart(2, '0')}`
const BOT = id(1), USER = id(2), TEAM = id(3), RELAY = id(4), NODE = id(5), SKILL = id(6), APP = id(7), OTHER = id(8), ITEM = id(9)
const TOKEN = id(10), SEAT = 'a1b2c3d4e5f6', DIGEST = 'ab'.repeat(32), TASK = 'T-71', VERSION = 7
const WHEN = '2026-01-05T01:00:00Z'
const signal = new AbortController().signal
const image = new File(['x'], 'demo.png', { type: 'image/png' })

const BOT_FIELDS = {
  name: '示例员工', description: '说明', avatar_url: 'https://example.com/a.png', team_id: TEAM, relay_server_id: RELAY, model: 'demo-model',
  working_dir: '/srv/demo', system_prompt: '提示词', verbosity_level: 3, effort_level: 'high', sse_timeout_seconds: 1800,
  credentials: { app_id: 'cli_demo', app_secret: 'x' }, env_vars: { DEMO: '1' }, welcome_message: '你好', rich_cards: true, dev_mode: false,
  group_observe: 'off', group_observe_scope: '', group_role: 'member', unprompted_system_tokens: false, auto_switch: 'on', model_pinned: false,
} satisfies BotPatch
const BOT_IN: BotIn = { bot_key: 'demo-bot', platform: 'feishu', enabled: true, ...BOT_FIELDS }
const CRON_IN: cron.CronIn = {
  schedule_kind: 'once', run_at: WHEN, bot_id: BOT, name: '日报', cron_expression: '0 9 * * *', timezone: 'Asia/Shanghai',
  prompt: '写日报', system_prompt: '简短', precheck_script: 'exit 0', precheck_timeout_seconds: 30, enabled: true, expires_at: WHEN,
  target_users: [USER], target_chats: ['oc_demo'], notify_emails: ['demo@example.com'], notify_webhook: true,
  notify_webhook_url: 'https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=demo',
}
const SYSTEM_IN: Omit<infrastructure.SystemInput, 'key'> = {
  name: '示例系统', description: '说明', base_url: 'https://demo.example.com', openapi_url: 'https://demo.example.com/openapi.json',
  token_provider: 'coreman', token_audience: 'demo', access_test_url: 'https://demo.example.com/me', token_delivery: 'proxy',
  mcp_url: null, companion_skill_id: SKILL, managed_mcp_skill_id: null, enabled: true, sort_order: 1, default_for_all_bots: false,
  allowed_bot_ids: [BOT], environment: 'test', batch_write_max: 10, batch_destructive_max: 5, proxy_calls_per_turn: 20,
  batch_interval_ms: 100, own_approval: false, test_write_confirm: true,
}
const BATCH_ALERT: infrastructure.BatchAlertIn = {
  enabled: true, threshold: 100, timezone: 'Asia/Shanghai', url: 'https://example.com/hook',
  headers: [{ name: 'X-Demo', value: '1' }], template: '{"text": "{{count}}"}',
}
const SKILL_IN: skills.SkillInput = {
  mcp_sso: null, name: 'demo-skill', source_id: ITEM, description: '说明', category: 'demo', security_level: 'internal', version: '1.0.0',
  env_groups: ['demo'], selectable_env_groups: { demo: '示例' }, data_sources: { mysql: 'MySQL' }, default_data_source: 'mysql',
  doris_enabled_groups: [], user_env_vars: { DEMO_KEY: { label: '密钥', placeholder: '', required: true } }, install_type: 'git',
  external_repo_url: 'https://example.com/demo.git', mcp_config: null, mcp_oauth: false, security_prompt_template: '{databases}', enabled: true,
}
const MCP_IN: skills.SkillInput = {
  ...SKILL_IN, install_type: 'mcp', external_repo_url: null, mcp_sso: { url: 'https://mcp.example.com', audience: 'demo' },
  mcp_config: null, selectable_env_groups: {}, env_groups: [], data_sources: null, default_data_source: null, user_env_vars: {},
}
const SOURCE_IN = {
  key: 'demo', label: '示例仓库', git_url: 'https://example.com/demo.git', git_username: 'demo', categories: { demo: '示例' }, sort_order: 1,
  access_token: 'x', remove_access_token: false,
}
const systemRow = () => row<infrastructure.BusinessSystem>({ key: 'demo', version: VERSION })
const skillRow = () => row<skills.Skill>({ id: SKILL, revision: VERSION })
const cronRow = () => row<cron.CronOut>({ id: ITEM, version: VERSION })

export const SAMPLES = {
  'admin.users': {
    list: [[{ page: 2, per_page: 50, keyword: '张', team_id: TEAM, role: 'member', status: 'active', unassigned: true }]],
    get: [[USER]],
    patch: [[USER, { team_id: TEAM, role: 'member', locale: 'zh', bot_accessible: true, position: '产品', skills: '飞书', status: 'active' }]],
  } satisfies Calls<typeof admin.users>,
  'admin.teams': {
    list: [[]],
    create: [[{ slug: 'demo', name_zh: '示例', name_ja: 'サンプル', name_en: 'Demo', sort_order: 1, enabled: true, is_default: false }]],
    update: [[TEAM, { slug: 'demo', name_zh: '示例', name_ja: 'サンプル', name_en: 'Demo', sort_order: 1, enabled: true, is_default: false }]],
    remove: [[TEAM]],
    replaceRules: [[TEAM, [{ platform: 'wecom', dept_path_contains: '研发', sort_order: 1 }]]],
  } satisfies Calls<typeof admin.teams>,
  'admin.departments': { tree: [[], ['feishu']] } satisfies Calls<typeof admin.departments>,
  'admin.platformApps': {
    list: [[{ page: 1, per_page: 50, platform: 'feishu' }]],
    create: [[{ platform: 'feishu', name: '示例', capabilities: ['login'], corp_id: 'corp', app_id: 'cli_demo', secret: 'x', callback_token: 't', callback_aes_key: 'k'.repeat(43), extra: {}, enabled: true }]],
    update: [[APP, { platform: 'feishu', name: '示例', capabilities: ['login'], corp_id: 'corp', app_id: 'cli_demo', secret: 'x', callback_token: 't', callback_aes_key: 'k'.repeat(43), extra: {}, enabled: true }, VERSION]],
    remove: [[APP]], test: [[APP]], sync: [[APP]], runs: [[APP]],
  } satisfies Calls<typeof admin.platformApps>,
  'admin.syncRuns': { get: [[71]] } satisfies Calls<typeof admin.syncRuns>,
  'admin.auth': { providers: [[]], feishuQr: [['/work-tasks?a=1&b=2']], wecomQr: [['/work-tasks?a=1&b=2']] } satisfies Calls<typeof admin.auth>,
  'admin.relays': {
    list: [[{ is_active: true, per_page: 200 }]], probe: [[RELAY]], models: [[RELAY]],
  } satisfies Calls<typeof admin.relays>,
  'admin.catalog': {
    list: [[], ['codex']],
    create: [[{ provider: 'codex', model: 'codex/demo-1.5', display_name: '示例', is_default: false, retired: false, supports_xhigh: true, supports_max: false, sort_order: 1, work_tier: 'fast' }]],
    patch: [['codex', 'codex/demo-1.5', { display_name: '示例', is_default: false, retired: true, supports_xhigh: true, supports_max: false, sort_order: 1, work_tier: 'fast' }]],
    remove: [['codex', 'codex/demo-1.5']],
    replace: [[{ provider: 'codex', new: 'demo-2', old: ['demo-1'], display_name: '示例', supports_xhigh: true, supports_max: false, make_default: true, dry_run: true }]],
  } satisfies Calls<typeof admin.catalog>,
  'admin.bots': {
    list: [[{ page: 1, per_page: 50, scope: 'team', keyword: '示例', platform: 'feishu', enabled: true, runtime_node_id: NODE, provider: 'claude', model: 'demo-model' }]],
    usedModels: [[]], get: [[BOT]],
    create: [
      [BOT_IN],
      [{ ...BOT_IN, credentials: {}, feishu_registration_id: ITEM }],
      [{ ...BOT_IN, platform: 'wecom', credentials: {}, wecom_provision_id: ITEM }],
    ],
    validate: [[{ ...BOT_IN, credentials: {}, feishu_registration_id: ITEM }], [{ ...BOT_IN, platform: 'wecom', credentials: {}, wecom_provision_id: ITEM }]],
    patch: [[BOT, BOT_FIELDS, VERSION]],
    remove: [[BOT]],
    switchRelay: [[BOT, { relay_server_id: RELAY, model: 'demo-model', workspace_mode: 'copy', target_directory: '/srv/demo', allow_stored_memory: true }, VERSION]],
    startSwitch: [[BOT, { relay_server_id: RELAY, model: 'demo-model', workspace_mode: 'copy', target_directory: '/srv/demo', allow_stored_memory: true }, VERSION]],
    switchJob: [[BOT, 71]], cancelSwitch: [[BOT, 71]], toggle: [[BOT]], activeTasks: [[BOT]], members: [[BOT]],
    addMember: [[BOT, USER]], removeMember: [[BOT, USER]], allowedUsers: [[BOT]], setAllowedUsers: [[BOT, [USER]]],
    approvers: [[BOT]], setApprovers: [[BOT, [USER]]],
  } satisfies Calls<typeof admin.bots>,
  'admin.repoGates': {
    list: [[]],
    save: [['demo-org/demo-repo', { kind: 'internal', approvers: [USER], note: '说明', watch_live: true, by_hand: false, releases: [{ env: 'prod', workflow: 'release.yml', inputs: { tag: '{tag}' }, migrate_inputs: { migrate: 'true' }, verify: false }] }]],
    remove: [['demo-org/demo-repo']],
  } satisfies Calls<typeof admin.repoGates>,
  'admin.announcements': {
    list: [[]],
    create: [
      [{ scope: 'bot', bot_id: BOT, relay_server_id: null, content: '维护', is_active: true, start_at: WHEN, end_at: '2026-01-06T01:00:00Z' }],
      [{ scope: 'relay', bot_id: null, relay_server_id: RELAY, content: '维护', is_active: true, start_at: null, end_at: null }],
      [{ scope: 'global', content: '维护', is_active: true, start_at: null, end_at: null }],
    ],
    update: [[ITEM, { scope: 'bot', bot_id: BOT, relay_server_id: null, content: '维护', is_active: true, start_at: WHEN, end_at: null }]],
    toggle: [[ITEM]], remove: [[ITEM]],
  } satisfies Calls<typeof admin.announcements>,
  'admin.auditLogs': {
    list: [[{ page: 1, per_page: 50, actor: 'demo', action: 'bot.', target_type: 'bot', target_id: BOT, since: WHEN, until: WHEN }]],
  } satisfies Calls<typeof admin.auditLogs>,
  'admin.chatLogs': {
    list: [[{ page: 1, per_page: 50, bot_id: BOT, user: 'demo', status: 'error', chat_type: 'group', keyword: '报错', token_id: 'tok', since: WHEN, until: WHEN, all_time: true }]],
    get: [[71]],
    stats: [[{ bot_id: BOT, user: 'demo', status: 'error', chat_type: 'group', keyword: '报错', token_id: 'tok', since: WHEN, until: WHEN, all_time: true }]],
  } satisfies Calls<typeof admin.chatLogs>,
  'admin.runtime': {
    instances: [[]], leases: [[]], queue: [[]], tasks: [[{ status: 'active', limit: 200 }]], outbox: [[{ status: 'failed', limit: 200 }]],
    retryOutbox: [[71]], cancelTask: [[71], [71, '卡住了']], drain: [[{ instance_id: 'worker-1' }], [{ bot_key: 'demo-bot' }]],
  } satisfies Calls<typeof admin.runtime>,
  'admin.settings': {
    get: [[]], defaults: [[]],
    update: [[{
      prompt_org_context: 'a', prompt_security_policy: 'a', prompt_codex_contract: 'a', prompt_runtime_mode: 'a', prompt_cron_mode: 'a',
      prompt_runtime_tail: 'a', prompt_verbosity_1: 'a', prompt_verbosity_2: 'a', prompt_verbosity_3: 'a',
      assistant_eligibility: { mode: 'listed', department_ids: [ITEM], user_ids: [USER] }, assistant_backends: ['claude', 'codex'],
      assistant_node_concurrency: 2, assistant_daily_turn_budget: 200, assistant_web_domains: ['example.com'],
      bootstrap_admin_enabled: true, feishu_login_enabled: true, wecom_login_enabled: true, default_verbosity_level: 3,
      default_effort_level: 'high', max_context_tokens: 400_000, session_ttl_hours: 24, jwt_issuer: 'demo', max_concurrent_tasks: 20, fast_lane_slots: 2,
      card_icon_url: 'https://example.com/i.png', wecom_qr_provisioning_enabled: true, group_observe_threshold: 0.8,
      group_observe_quiet_seconds: 5, group_observe_max_wait_seconds: 30, group_observe_bot_streak_limit: 3, busy_confirm_minutes: 10,
      auto_switch_mode: 'observe', work_task_tier_mode: 'observe', work_task_notifier_bot_id: '',
    }]],
  } satisfies Calls<typeof admin.settings>,
  'advice.adviceApi': { get: [[]], request: [[]] } satisfies Calls<typeof advice.adviceApi>,
  'alerts.alerts': { get: [[]], save: [[[{ platform_app_id: APP, user_id: USER }], VERSION]] } satisfies Calls<typeof alerts.alerts>,
  'apiAccess.apiTokens': {
    list: [[]], bots: [[]], create: [['脚本', [BOT], 30]], revoke: [[TOKEN]],
  } satisfies Calls<typeof apiAccess.apiTokens>,
  'apiAccess.oauthGrants': { list: [[]], revoke: [[TOKEN]] } satisfies Calls<typeof apiAccess.oauthGrants>,
  'apiAccess.botApiAccess': { get: [[BOT, signal]], set: [[BOT, true]], removeAlias: [[BOT, ITEM]] } satisfies Calls<typeof apiAccess.botApiAccess>,
  'assistantsAdmin.assistantsAdmin': {
    list: [[]], extensions: [[]],
    prepare: [
      [{ skill_id: SKILL, system_key: null, revision: VERSION, background: true, tools: [{ name: 'demo_read', access: 'read' }], selected_env_groups: ['demo'], data_source: 'a' }],
      [{ skill_id: SKILL, system_key: null, revision: VERSION, background: false, tools: [] }],
    ],
    publish: [[ITEM, DIGEST], [ITEM, DIGEST, { entrypoints: ['demo'], allow_shared: true }]],
    revoke: [[ITEM]], deprovision: [[BOT]],
  } satisfies Calls<typeof assistantsAdmin.assistantsAdmin>,
  'autoSwitch.autoSwitch': {
    list: [[{ page: 1, per_page: 50, bot_id: BOT, outcome: 'switched', trigger: 'limit_hit', since: WHEN, until: WHEN }]], pending: [[]], gates: [[]],
  } satisfies Calls<typeof autoSwitch.autoSwitch>,
  'client.api': { me: [[]], bootstrapLogin: [['admin', 'demo-password']], logout: [[]] } satisfies Calls<typeof client.api>,
  'collaboration.humanCollaboration': {
    list: [[BOT, signal]], options: [[BOT, '张', signal]], create: [[BOT, USER, '审核文案']],
    update: [[BOT, ITEM, { enabled: false, responsibility: '审核文案' }, VERSION]], remove: [[BOT, ITEM, VERSION]],
  } satisfies Calls<typeof collaboration.humanCollaboration>,
  'collaboration.collaboration': { get: [[BOT, signal]], set: [[BOT, true]] } satisfies Calls<typeof collaboration.collaboration>,
  'cron.cron': {
    list: [[], [2, BOT]], create: [[CRON_IN]], update: [[ITEM, CRON_IN, VERSION]], run: [[cronRow()]], cancel: [[cronRow()]],
    disable: [[cronRow()]], remove: [[cronRow()]], runs: [[ITEM], [ITEM, 2]], testNotification: [[cronRow()]],
    notificationTests: [[ITEM]], notificationChats: [[BOT]], precheck: [['exit 0']],
  } satisfies Calls<typeof cron.cron>,
  'cron.smtp': {
    get: [[]],
    save: [[{ enabled: true, host: 'smtp.example.com', port: 465, security: 'tls', username: 'demo', password: 'x', sender: 'demo@example.com' }, VERSION]],
  } satisfies Calls<typeof cron.smtp>,
  'feishuApps.feishuApps': {
    startRegistration: [
      [{ purpose: 'create', name: '示例', description: '说明', avatar_url: 'https://example.com/a.png', reuse: true }],
      [{ purpose: 'update', bot_id: BOT, observe: true, visibility: true }],
    ],
    registration: [[ITEM]], cancelRegistration: [[ITEM]], overview: [[BOT]],
    updateBase: [[BOT, { language: 'zh_cn', name: '示例', description: '说明', help_use: 'https://example.com/help' }]],
    uploadAvatar: [[BOT, image]],
    updateBot: [[BOT, { language: 'zh_cn', get_started_desc: '你好', menu_enabled: true, menu_display_strategy: 1, menus: [{ menu_id: 'm1', parent_menu_id: null, name: '帮助', kind: 'link', pc_url: 'https://example.com', mobile_url: 'https://example.com', event_key: null, sort: 1, i18n_name: { zh_cn: '帮助', en_us: 'Help' }, icon_file_key: 'demo_icon', ud_icon: { token: 'home_outlined', color: 'blue' } }] }]],
    visibility: [[BOT]],
    updateVisibility: [[BOT, { visible_to_all: false, add_user_ids: [USER], remove_user_ids: [OTHER], add_department_ids: [TEAM], remove_department_ids: [ITEM] }]],
    publish: [[BOT, { version: '1.0.1', changelog: '更新', remark: '说明' }]],
    applyScopes: [[BOT]], observePermission: [[BOT]],
    createCommand: [[BOT, { command: 'demo', description: '说明', icon_key: 'home_outlined' }]],
    updateCommand: [[BOT, '7100000001', { description: '说明', icon_key: 'home_outlined' }]],
    addDefaultCommands: [[BOT]], deleteCommand: [[BOT, '7100000001']],
  } satisfies Calls<typeof feishuApps.feishuApps>,
  'feishuAuthorizations.feishuAuthorizations': { list: [[]], revoke: [[BOT]] } satisfies Calls<typeof feishuAuthorizations.feishuAuthorizations>,
  'groupObserve.groupObserve': {
    decisions: [[BOT], [BOT, { chat_id: 'oc_demo', would_speak: true, before_id: 71, limit: 30 }]], review: [[BOT, 71, 'should']],
  } satisfies Calls<typeof groupObserve.groupObserve>,
  'healthReport.healthReport': [[BOT, signal, () => {}]] satisfies Calls<typeof healthReport.healthReport>,
  'infrastructure.systems': {
    providers: [[]], list: [[], [2, 'test']], create: [[{ key: 'demo', ...SYSTEM_IN }]],
    update: [[systemRow(), SYSTEM_IN]], remove: [[systemRow()]],
    catalog: [['demo']], refreshCatalog: [['demo']], grants: [[BOT]], saveGrants: [[BOT, ['demo', 'other'], VERSION, ['demo']]],
  } satisfies Calls<typeof infrastructure.systems>,
  'infrastructure.batchAlert': { get: [[]], save: [[BATCH_ALERT, VERSION]], test: [[BATCH_ALERT]] } satisfies Calls<typeof infrastructure.batchAlert>,
  'infrastructure.systemBatches': {
    list: [[], [2, 50]], stop: [[ITEM]], items: [[ITEM], [ITEM, 2, 20, 'failed']],
  } satisfies Calls<typeof infrastructure.systemBatches>,
  'infrastructure.systemAccess': {
    list: [['pending'], ['all', 2]], decide: [[ITEM, 'reject'], [ITEM, 'approve', '可以']],
  } satisfies Calls<typeof infrastructure.systemAccess>,
  'infrastructure.credentials': {
    clients: [[], [2]],
    create: [[{ app_key: 'demo-app', name: '示例', scopes: ['org'], bot_ids: [BOT], silent_writes: ['demo.save'], task_creator_ids: [USER], enabled: true }]],
    update: [[row<infrastructure.ApiClient>({ app_key: 'demo-app', name: '示例', scopes: ['org'], bot_ids: [BOT], silent_writes: ['demo.save'], task_creator_ids: [USER], enabled: true, version: VERSION })]],
    rotate: [[row<infrastructure.ApiClient>({ app_key: 'demo-app', version: VERSION })]], silentWriteOptions: [[]], groupRoutes: [['demo-app']],
    groupRouteOptions: [[], [BOT]], addGroupRoute: [['demo-app', { bot_id: BOT, chat_id: 'oc_demo', service_user_id: USER }]],
    removeGroupRoute: [['demo-app', ITEM]], keys: [[]], rotateKey: [[]],
  } satisfies Calls<typeof infrastructure.credentials>,
  'knowledge.knowledge': {
    overview: [[]],
    save: [[{ bot_key: 'demo-bot', enabled: true, hour: 3, timezone: 'Asia/Shanghai', quota_7d: 80, quota_5h: 60, review: 'daily', sensitive_keywords: ['薪资'], readers: 'selected', reader_bots: ['demo-bot'], reader_topics: ['systems'], members_can_browse: true, shadow: true }]],
    runs: [[{ page: 1, per_page: 20 }]], chats: [[{ page: 1, per_page: 20, state: 'manual' }]],
    exclude: [['feishu', 'oc_demo']], include: [['feishu', 'oc_demo']],
    items: [[{ page: 1, per_page: 20, source_kind: 'chat', kind: 'fact', status: 'pending', q: '发票' }]], purge: [[[71]]],
    pages: [[{ page: 1, per_page: 20, topic: 'systems', visibility: 'held', edition: 'shadow', q: '发票' }]], page: [['systems/orders'], ['systems/orders', 'shadow']], setHidden: [[71, true]],
    addSentence: [[71, { version: 3, section: '规则', text: '退货由订单助手处理' }]],
    changeSentence: [[71, { version: 3, action: 'edit', text: '退货由订单助手处理', reason: '写错了' }], [71, { version: 3, action: 'confirm' }]],
    changePage: [[71, { version: 3, title: '订单', summary: '查订单时读', merge_into: 'systems/orders' }]],
    revisions: [[{ page: 1, per_page: 20, path: 'systems/orders', edition: 'live' }]], undo: [[71]],
    todo: [[{ page: 1, per_page: 20 }]], compare: [[]], switchSource: [['platform'], ['workspace']],
    feedback: [[{ page: 1, per_page: 20, status: 'open' }]], handleFeedback: [[71, 'resolved']], usage: [[]],
  } satisfies Calls<typeof knowledge.knowledge>,
  'knowledge.knowledgeBrowse': {
    overview: [[]], pages: [[{ page: 1, per_page: 20, topic: 'systems', q: '退货' }]], page: [['systems/orders']], report: [['systems/orders', '归属写错了']],
  } satisfies Calls<typeof knowledge.knowledgeBrowse>,
  'memories.memories': {
    list: [[BOT, true]], get: [[BOT, ITEM]],
    create: [[BOT, { file_name: 'a.md', content: '正文', name: '名字', description: '说明', type: 'user' }]],
    update: [[BOT, ITEM, { file_name: 'a.md', content: '正文', name: '名字', description: '说明', type: 'user' }, VERSION]],
    remove: [[BOT, ITEM, VERSION]], collect: [[BOT]], deploy: [[BOT]],
  } satisfies Calls<typeof memories.memories>,
  'myAssistant.myAssistant': {
    overview: [[]], board: [[]], declineGap: [['G-7']], grantGap: [['G-7']], requestGap: [['G-7', '要查订单']], withdrawGap: [['G-7']],
    jobs: [[]], cancelJob: [[ITEM]], followups: [[]],
    addFollowup: [[{ category: 'decide', title: '定方案', notes: '备注', review_on: '2026-01-05', due_on: '2026-01-06' }]],
    updateFollowup: [['F-7', { category: 'waiting', title: '定方案', notes: '备注', review_on: '2026-01-05', due_on: '2026-01-06' }]],
    closeFollowup: [['F-7', 'talked'], ['F-7', 'other', '不做了']],
    rescheduleFollowup: [['F-7', '2026-01-07'], ['F-7', '2026-01-07', '等结果']], supplementFollowup: [['F-7', '补充说明']],
    recentApprovals: [[]], notes: [[]], page: [['人/示例']], pageLinks: [['人/示例']], renamePage: [['人/示例', '人/新名字']],
    savePage: [[{ path: '人/示例', body: '正文', summary: '摘要', title: '示例', pinned: true, version: VERSION }]], deletePage: [['人/示例']],
    settings: [[]], changeMessageRange: [['group']], chatChoices: [[], ['项目']],
    saveSettings: [[{
      timezone: 'Asia/Shanghai', always_on: false, work_start: '09:00', work_end: '18:00', workdays: [1, 2], focus_chats: ['oc_demo'],
      chat_scope: 'listed', ignored_chats: ['oc_a'], managed_chats: ['oc_b'], digest_times: ['09:00'], quiet_enabled: true, quiet_start: '22:00',
      quiet_end: '08:00', daily_turn_budget: 100,
    }]],
    setWatch: [[true]], pause: [[true]], shift: [['auto']], regenerateVoice: [[]], reset: [[]], deprovision: [[]], purge: [[]],
    accessLog: [[], [71]],
    importArchive: [[new File(['x'], 'demo.zip'), { dryRun: true, overwrite: false }], [new File(['x'], 'demo.zip'), { dryRun: false, overwrite: true, expect: DIGEST }]],
    exportArchive: [[]],
  } satisfies Calls<typeof myAssistant.myAssistant>,
  'modelProviders.modelProviders': {
    list: [[]], get: [[ITEM]],
    create: [[{ slug: 'gw', display_name: '示例网关', endpoints: { anthropic: 'https://a.example.com', openai_responses: 'https://r.example.com/v1', openai_chat: 'https://c.example.com/v1' }, api_key: 'x', extra_headers: { 'X-Demo': 'x' }, models: [{ id: 'demo-model', display_name: '示例模型' }], is_active: true }]],
    update: [[ITEM, { slug: 'gw', display_name: '示例网关', endpoints: { anthropic: 'https://a.example.com', openai_responses: 'https://r.example.com/v1', openai_chat: 'https://c.example.com/v1' }, api_key: 'x', extra_headers: { 'X-Demo': 'x' }, models: [{ id: 'demo-model', display_name: '示例模型' }], is_active: true, version: VERSION }]],
    remove: [[ITEM]], test: [[ITEM, { protocol: 'openai_chat', model_id: 'demo-model' }]],
  } satisfies Calls<typeof modelProviders.modelProviders>,
  'modelProviders.providerBindings': {
    list: [[RELAY]],
    create: [[RELAY, { provider_id: ITEM, protocol: 'openai_chat', allowed_models: ['demo-model'], is_active: true }]],
    update: [[RELAY, ITEM, { protocol: 'openai_chat', allowed_models: ['demo-model'], is_active: true }]],
    remove: [[RELAY, ITEM]], setSubscriptionModels: [[RELAY, false]],
  } satisfies Calls<typeof modelProviders.providerBindings>,
  'onboarding.onboarding': { status: [[]], complete: [[]] } satisfies Calls<typeof onboarding.onboarding>,
  'personalCredentials.personalCredentials': {
    request: [[ITEM]], submit: [[ITEM, { DEMO_KEY: 'x' }], [ITEM, { DEMO_KEY: 'x' }, { OTHER_KEY: OTHER }]], confirm: [[ITEM, 'nonce-1']], cancel: [[ITEM]],
    items: [[]], bots: [[]], updateItem: [[ITEM, 'x']], rename: [[ITEM, '新名字']], setBots: [[ITEM, [BOT]]], removeItem: [[ITEM]],
  } satisfies Calls<typeof personalCredentials.personalCredentials>,
  'runtimeNodes.runtimeBotUsage': [[[RELAY, OTHER], 7]] satisfies Calls<typeof runtimeNodes.runtimeBotUsage>,
  'runtimeNodes.runtimeRebalance': {
    plan: [[]], apply: [[[{ bot_id: BOT, from_relay_id: RELAY, to_relay_id: OTHER, model: 'demo-model' }]]],
  } satisfies Calls<typeof runtimeNodes.runtimeRebalance>,
  'runtimeNodes.runtimeNodes': {
    refreshLogin: [[NODE, 'claude']], list: [[]],
    patch: [[NODE, { name: '节点', workspace_root: '/srv/demo', team_id: TEAM, visibility: 'private', is_active: true, draining: false }]],
    remove: [[NODE]], evacuate: [[NODE, { provider: 'claude', cross_backend: true }, true], [NODE, { provider: 'claude', cross_backend: true }, false]],
    createLink: [[{ name: '节点', workspace_root: '/srv/demo', team_id: TEAM, visibility: 'all', options: { control_proxy: 'http://proxy.example.com:8080', environment: 'auto', proxy: '', ca_pem: '', claude_path: '', codex_path: '', git_hosts: ['example.com'], max_concurrent: 4 } }]],
  } satisfies Calls<typeof runtimeNodes.runtimeNodes>,
  'runtimeNodes.runtimeSeats': {
    create: [[NODE, 'claude', '备用']], startLogin: [[NODE, 'claude', SEAT], [NODE, 'claude', SEAT, 'token']],
    completeLogin: [[NODE, 'claude', SEAT, { session_id: 'session-1', code: '1234' }], [NODE, 'claude', SEAT, { method: 'import_token', token: 'x' }]],
    activate: [[NODE, 'claude', SEAT]], pause: [[NODE, 'claude', SEAT]], resume: [[NODE, 'claude', SEAT]], remove: [[NODE, 'claude', SEAT]],
    probeQuota: [[NODE, 'claude', SEAT]],
  } satisfies Calls<typeof runtimeNodes.runtimeSeats>,
  'selfReminders.selfReminders': {
    list: [[]], cancel: [[ITEM]], pause: [[ITEM]], resume: [[ITEM]], remove: [[ITEM]],
  } satisfies Calls<typeof selfReminders.selfReminders>,
  'skills.skills': {
    list: [[], [2]], sources: [[]], sourceSync: [[row<skills.Source>({ id: ITEM, version: VERSION })]],
    sourceSave: [[null, SOURCE_IN], [row<skills.Source>({ id: ITEM, version: VERSION }), SOURCE_IN]],
    save: [[null, SKILL_IN], [skillRow(), SKILL_IN], [null, MCP_IN]], setEnabled: [[skillRow(), false]], upgrade: [[skillRow()]], remove: [[skillRow()]],
    setGlobal: [[skillRow(), { is_global: true, keep_installed: false }]], localInstall: [[skillRow()]],
    envExports: [[skillRow(), { selected_env_groups: ['demo'], data_source: 'a' }]], presets: [[]],
    presetSave: [[row<skills.Preset>({ group_key: 'demo-preset', label: '示例', vars: { DEMO: '1' }, tags: ['a'], version: VERSION })]],
    installed: [[BOT]],
    install: [[BOT, SKILL, { selected_env_groups: ['demo'], data_source: 'a', user_env_vars: { DEMO_KEY: 'x' }, requested_security_prompt: '只读', reinstall_code: true }]],
    uninstall: [[BOT, row<skills.Installed>({ skill_id: SKILL, revision: VERSION })]], mcpLoginStart: [[BOT, SKILL]],
    mcpLoginComplete: [[BOT, SKILL, { session_id: 'session-1', callback_url: 'http://127.0.0.1:1/cb?code=1' }]],
    mcpPool: [[SKILL]], mcpPoolSet: [[SKILL, true]], mcpPoolLoginStart: [[SKILL]],
    mcpPoolLoginComplete: [[SKILL, { login_id: ITEM, callback_url: 'http://127.0.0.1:1/cb?code=1', label: '账号一' }]],
    mcpPoolAccount: [[SKILL, ITEM, { label: '账号一', enabled: false }]], mcpPoolRemove: [[SKILL, ITEM]], mcpLogout: [[BOT, SKILL]],
    approvals: [[], [2]],
    review: [[row<skills.Approval>({ id: ITEM, version: VERSION }), { decision: 'approve', approved_databases: ['demo'], approved_security_prompt: '只读', comment: '可以' }]],
  } satisfies Calls<typeof skills.skills>,
  'skills.allSkills': [[]] satisfies Calls<typeof skills.allSkills>,
  'statistics.statistics': {
    get: [[{ start: '2026-01-01', end: '2026-01-05', timezone: 'Asia/Shanghai' }]], prices: [[]],
    savePrice: [[row<statistics.ModelPrice>({ provider: 'claude', model: 'demo-model', effective_from: '2026-01-01', input_usd: '1.5', output_usd: 2, cache_read_usd: 0, cache_write_usd: 0, version: VERSION })]],
  } satisfies Calls<typeof statistics.statistics>,
  'wecomBinding.wecomBinding': {
    get: [[]], startScan: [[]], pollScan: [[]], cancelScan: [[]], update: [[{ authorization_level: 'readonly', enabled: true }]], check: [[]], renewed: [[]], unbind: [[]],
  } satisfies Calls<typeof wecomBinding.wecomBinding>,
  'wecomBots.wecomBots': { startProvision: [[{ reuse: true }]], provision: [[ITEM]], cancelProvision: [[ITEM]] } satisfies Calls<typeof wecomBots.wecomBots>,
  'workTasks.workTasks': {
    list: [[], [{ view: 'all', status: 'review', q: '发版', include_shadow: true, before_id: 71, limit: 50, records: true, unfinished: true }]],
    get: [[TASK], [TASK, 71, 50]], events: [[TASK, 71, 50]], markdown: [[TASK]], stats: [[], [7]],
    create: [[{ title: '标题', summary: '摘要', brief: '说明', assignee: { type: 'bot', id: BOT }, reviewer_user_id: USER, review_required: true, priority: 'high', due_at: WHEN, start: true }]],
    assign: [[TASK, { assignee: { type: 'human', id: USER }, note: '请看', review_required: false, start: false, mode: 'whole', card: 'T-72', children: 'keep' }]],
    ready: [[TASK, '改好了']], giveBack: [[TASK, '还差列表页']],
    start: [[TASK]], startFollowUps: [[TASK, { k1: 'skip' }]],
    answer: [[TASK, { ask_id: ITEM, option: 'items', text: '可以', picks: { a: '1' }, notes: { a: '备注' }, assignee: { type: 'human', id: USER } }]],
    comment: [[TASK, '进展']], complete: [[TASK, '做完了']], cancel: [[TASK, '不做了']], reopen: [[TASK, '还有问题']],
    update: [[TASK, { title: '标题', summary: '摘要', brief: '说明', priority: 'high', due_at: WHEN, reviewer_user_id: USER, review_required: true }]],
    watch: [[TASK, true]], writes: [[TASK]], attachments: [[TASK]], attachmentUrl: [[TASK, 71]], attachmentThumbUrl: [[TASK, 71]],
    uploadAttachment: [[TASK, image]], deleteAttachment: [[TASK, 71]],
  } satisfies Calls<typeof workTasks.workTasks>,
  'workspace.workspace': {
    get: [[BOT]], list: [[BOT], [BOT, 'docs']], read: [[BOT, 'docs/a.md'], [BOT, 'docs/a.md', 1024]],
    write: [[BOT, { path: 'docs/a.md', content: '正文', expected_hash: DIGEST }]], initialize: [[BOT]], gitStatus: [[BOT]], gitDiff: [[BOT, 'docs/a.md']],
    archives: [[BOT]], usage: [[BOT]], preview: [[BOT, RELAY, '/srv/demo', signal]],
  } satisfies Calls<typeof workspace.workspace>,
  'workspace.workspaceFleet': {
    usage: [[]], copies: [[]], confirm: [[ITEM], [ITEM, WHEN]], drop: [[ITEM]],
  } satisfies Calls<typeof workspace.workspaceFleet>,
}

/** web/src/api 里导出但不发请求的函数。 */
export const NOT_REQUESTS = [
  'client.http', 'client.call', 'client.callRaw', 'client.readCookie', 'client.attachCsrf', 'client.setUnauthorizedHandler', 'client.onResponseError', 'client.ApiError',
  'statistics.totalTokens',
]
