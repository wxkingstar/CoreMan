import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import { AxiosError, type AxiosResponse } from 'axios'
import ElementPlus, { ElMessage, ElMessageBox } from 'element-plus'
import { createPinia, setActivePinia } from 'pinia'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import type { Component } from 'vue'
import { createMemoryHistory, createRouter } from 'vue-router'

vi.mock('qrcode', () => ({ default: { toDataURL: vi.fn().mockResolvedValue('data:image/png;base64,qr') } }))

import { http } from '@/api/client'
import { i18n } from '@/i18n'
import { useAuthStore } from '@/stores/auth'
import MyCredentialsView from '@/views/MyCredentialsView.vue'
import MyFeishuView from '@/views/MyFeishuView.vue'
import MyWecomView from '@/views/MyWecomView.vue'
import PlatformAppsView from '@/views/PlatformAppsView.vue'
import RepoGatesView from '@/views/RepoGatesView.vue'
import RuntimeNodesView from '@/views/RuntimeNodesView.vue'
import RuntimeView from '@/views/RuntimeView.vue'
import SettingsView from '@/views/SettingsView.vue'
import SetupView from '@/views/SetupView.vue'
import SkillsView from '@/views/SkillsView.vue'
import StatisticsView from '@/views/StatisticsView.vue'
import SwitchRelayDialog from '@/views/SwitchRelayDialog.vue'
import SystemAccessRequestsPanel from '@/views/SystemAccessRequestsPanel.vue'
import SystemBatchesPanel from '@/views/SystemBatchesPanel.vue'
import SystemsView from '@/views/SystemsView.vue'
import TeamsPanel from '@/views/TeamsPanel.vue'
import WorkTaskDetailView from '@/views/WorkTaskDetailView.vue'
import { taskDetail } from './workTaskPages'

const t = i18n.global.t
const AT = '2030-01-05T00:00:00Z'
const page = (...items: unknown[]) => ({ items, total: items.length, page: 1, per_page: 50 })

// 只换掉网络层：读取按登记的内容答，写请求由用例决定什么时候有结果。
let reads: Record<string, unknown>
let answered: Record<string, unknown>
let sent: { key: string; body: unknown; fail: () => void; succeed: (data: unknown) => void }[]
const writes = () => sent.map((request) => request.key)
const reply = (config: unknown, data: unknown) => ({ status: 200, statusText: '', headers: {}, config, data: { code: 0, data: structuredClone(data) } }) as AxiosResponse
const originalAdapter = http.defaults.adapter

/** 遮罩的收起动画在测试环境里走不完，换成把「是否在加载」写到元素上。 */
const loading = (element: HTMLElement, { value }: { value: boolean }) => { element.dataset.loading = String(!!value) }

type Find = () => Element | null | undefined
const at = (name: string): Find => () => document.querySelector(`[data-test="${name}"]`)
/** 按文字找按钮，同名的取第 index 个。 */
const labelled = (text: string, index = 0, within = 'body'): Find => () =>
  [...document.querySelectorAll(`${within} button`)].filter((button) => button.textContent?.trim() === text)[index]

const confirmBoxes = () => [...document.querySelectorAll<HTMLElement>('.is-message-box')].filter((box) => box.style.display !== 'none')

/** 人点不点得到：置灰、转圈、盖着遮罩或确认框的点不到。 */
function reachable(find: Find): boolean {
  const target = find()
  if (!target) throw new Error('页面上没有要点的东西')
  if (target.closest(':disabled, .is-disabled, .is-loading, [data-loading="true"]')) return false
  return !confirmBoxes().length || confirmBoxes()[0]!.contains(target)
}
/** 像人一样点，返回有没有点到。 */
async function click(find: Find): Promise<boolean> {
  if (!reachable(find)) return false
  ;(find() as HTMLElement).click()
  await flushPromises()
  return true
}
async function fill(input: HTMLInputElement | HTMLTextAreaElement | null, value: string) {
  input!.value = value
  input!.dispatchEvent(new Event('input'))
  input!.dispatchEvent(new Event('change'))
  await flushPromises()
}
/** 在确认框上连点两下「确定」，等它收起。 */
async function agree(answer?: string) {
  const box = confirmBoxes()[0]!
  if (answer) await fill(box.querySelector('input'), answer)
  const confirm = box.querySelector<HTMLElement>('.el-message-box__btns .el-button--primary')!
  confirm.click()
  confirm.click()
  await flushPromises()
  await vi.waitFor(() => expect(confirmBoxes()).toHaveLength(0), { timeout: 5000 })
}

/** 不点确定，直接关掉确认框。 */
async function dismiss() {
  confirmBoxes()[0]!.querySelector<HTMLElement>('.el-message-box__headerbtn')!.click()
  await flushPromises()
  await vi.waitFor(() => expect(confirmBoxes()).toHaveLength(0), { timeout: 5000 })
}

let wrapper: VueWrapper
async function show(view: Component, props: Record<string, unknown> = {}, path = '/') {
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [{ path: '/', name: 'home', component: { template: '<i />' } }, { path: '/work-tasks/:code', name: 'work-task', component: { template: '<i />' } }, { path: '/:rest(.*)*', component: { template: '<i />' } }],
  })
  await router.push(path)
  wrapper = mount(view, { props, global: { plugins: [ElementPlus, i18n, router], directives: { loading } }, attachTo: document.body })
  await flushPromises()
}

beforeEach(() => {
  setActivePinia(createPinia())
  useAuthStore().user = { id: 'u1', login_name: 'demo', display_name: '李雷', role: 'platform_admin', locale: 'zh', email: null, avatar_url: null, source: 'sync', team_id: null }
  reads = {}
  answered = {}
  sent = []
  http.defaults.adapter = (config) => {
    const key = `${(config.method ?? 'get').toUpperCase()} ${config.url}`
    if (key.startsWith('GET ')) {
      return key in reads ? Promise.resolve(reply(config, reads[key])) : Promise.reject(new AxiosError(`没有登记 ${key}`, AxiosError.ERR_NETWORK, config))
    }
    if (key in answered) return Promise.resolve(reply(config, answered[key]))
    return new Promise((resolve, reject) => {
      const body: unknown = typeof config.data === 'string' ? JSON.parse(config.data) : config.data
      sent.push({
        key, body,
        fail: () => reject(new AxiosError('', AxiosError.ERR_NETWORK, config)),
        succeed: (data) => resolve(reply(config, data)),
      })
    })
  }
  vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} })
})
afterEach(async () => {
  vi.useRealTimers()
  wrapper.unmount()
  ElMessage.closeAll()
  ElMessageBox.close()
  await flushPromises()
  vi.unstubAllGlobals()
  http.defaults.adapter = originalAdapter
  document.body.innerHTML = ''
})

const credentials = [
  { id: 'c1', env_key: 'DEMO_PIN', label: '公用 PIN', secret: true, value: null, updated_at: AT, last_used_at: null, bindings: [] },
]
const showCredentials = async () => {
  reads = { 'GET /api/me/credential-items': credentials, 'GET /api/me/credential-bots': [{ id: 'b1', name: '周报助手', platform: 'feishu' }] }
  await show(MyCredentialsView)
}
const credentialLocks: Find[] = [() => document.querySelector('.credentials .el-select__wrapper'), labelled(t('myCredentials.refresh'))]

const showFeishu = async () => {
  const grant = (id: string) => ({ bot_id: id, bot_name: `助手 ${id}`, status: 'connected', scopes: [], expires_at: null })
  reads = { 'GET /api/me/feishu-authorizations': { items: [grant('b1'), grant('b2')] } }
  await show(MyFeishuView)
}
const WECOM = '/api/me/wecom-binding'
const wecomBinding = {
  status: 'bound', enabled: true, authorization_level: 'readonly', wecom_bot_id: 'demo', bot_name: '示例机器人', authorizer_name: '李雷', bound_at: AT, verified_at: AT,
  next_expiry: null, error: null, capabilities: [], retention_notice: '', scan: null, identity_linked: true, auth_ttl_days: 7,
}
const showWecom = async () => {
  reads = { [`GET ${WECOM}`]: wecomBinding }
  await show(MyWecomView)
}
const showApps = async () => {
  const app = { id: 'p1', platform: 'wecom', name: '通讯录', capabilities: ['contact_sync'], corp_id: 'demo', app_id: '1', secret: 'su••••ue', callback_token: null, callback_aes_key: null, extra: {}, enabled: true, version: 3, created_at: AT, updated_at: AT }
  reads = { 'GET /api/admin/platform-apps': page(app), 'GET /api/admin/platform-apps/p1/sync-runs': [] }
  await show(PlatformAppsView)
}
const REPO = 'example-org/web-app'
const showGates = async () => {
  reads = { 'GET /api/admin/repo-gates': [{ repo: REPO, kind: 'internal', note: '', approvers: [{ id: 'u1', name: '李雷', active: true }], releases: [], watch_live: false, by_hand: false, updated_by: 'demo', updated_at: AT }] }
  await show(RepoGatesView)
}
const showNodes = async (over: object = {}) => {
  const node = {
    id: 'n1', name: 'demo-node', hostname: 'host1', username: 'ai', ip: null, platform: 'linux', architecture: 'arm64', environment: 'host', workspace_root: '/work', version: '1.0.0',
    online: true, is_active: true, draining: false, heartbeat_at: null, service_status: 'systemd', team_id: null, team_name: null, max_concurrent: 10, active_calls: 0, git_hosts: [],
    proxy: null, visibility: 'all', owner_id: null, owner_name: null, can_manage: true, root_edit_supported: true, capabilities: {}, backends: [], ...over,
  }
  reads = { 'GET /api/admin/runtime-nodes': [node], 'GET /api/admin/teams': [], 'GET /api/admin/model-catalog': [] }
  await show(RuntimeNodesView)
}
/** 节点的操作收在「更多」里；菜单收起后各项还留在页面末尾。 */
const nodeMenu = async (over: object = {}) => { await showNodes(over); await click(at('runtime-more')) }
const renameNode = async () => {
  await click(at('runtime-more'))
  await click(at('edit-runtime'))
  await fill(document.querySelector('[data-test="runtime-name"]'), 'renamed-node')
}
const showRuntime = async () => {
  const runtime = '/api/admin/runtime'
  reads = {
    [`GET ${runtime}/queue`]: { queued: { normal: 0, fast: 0 }, claimed: 0, running: 1, outbox_pending: 0, outbox_failed: 0, streams_active: 0 },
    [`GET ${runtime}/instances`]: [{ id: 'worker-1', service: 'worker', version: '1.0.0', started_at: AT, heartbeat_at: AT, alive: true, capacity: 30, running: 1, drain_requested_at: null, stopped_at: null }],
    [`GET ${runtime}/leases`]: [{ bot_id: 'b1', bot_key: 'demo-bot', bot_name: '示例助手', platform: 'feishu', holder_instance: 'gateway-1', generation: 1, connection_state: 'subscribed', acquired_at: AT, heartbeat_at: AT, drain_requested_by: null, released_at: null }],
    [`GET ${runtime}/tasks`]: [{ id: 5, bot_id: 'b1', bot_key: 'demo-bot', bot_name: '示例助手', kind: 'chat', lane: 'normal', priority: 0, session_key: 's1', status: 'running', claimed_by: 'worker-1', run_after: AT, claimed_at: AT, started_at: AT, heartbeat_at: AT, cancel_requested_at: null, cancel_reason: null, attempts: 1 }],
    [`GET ${runtime}/outbox`]: [],
  }
  await show(RuntimeView)
}
const editSettings = async () => {
  reads = { 'GET /api/admin/settings': { max_concurrent_tasks: 30, prompt_group_rules: '' }, 'GET /api/admin/departments': [] }
  await show(SettingsView)
  Object.assign((wrapper.vm as unknown as { form: object }).form, { max_concurrent_tasks: 40, prompt_group_rules: '群里先说结论' })
  await flushPromises()
}
const providers = { claude: { installed: true, login: 'ready' } }
const setup = async () => {
  reads = {
    'GET /api/admin/onboarding': {
      completed_at: null, public_base_url: window.location.origin, deployment: 'standard',
      steps: { runtime: { done: true, nodes: [{ id: 'n1', name: 'demo-node', online: true, providers }] }, bot: { done: false, bot: null }, first_message: { done: false, last: null } },
    },
    'GET /api/admin/settings/defaults': { default_model: null, default_verbosity_level: 1, default_effort_level: null, wecom_qr_provisioning_enabled: false },
    'GET /api/admin/runtime-nodes': [{ id: 'n1', online: true, workspace_root: '/work', capabilities: providers }],
    'GET /api/admin/relay-servers': page({ id: 'r1', runtime_node_id: 'n1', unavailable_reason: null, effective_models: ['demo/model'] }),
    'GET /api/admin/relay-servers/r1/models': { models: ['demo/model'], default: 'demo/model' },
    'GET /api/admin/model-catalog': [],
  }
  await show(SetupView)
  await fill(document.querySelector('[data-test="bot-name"]'), 'Demo Bot')
}
const reusable = { id: 's1', status: 'succeeded', purpose: 'create', url: null, expires_at: AT, error: null, reused: true, app_id: 'cli_demo' }
const source = (id: string) => ({ id, key: id, label: id, git_url: `https://git.example.com/${id}.git`, skill_count: 0, version: 1 })
const showSkills = async (over: object = {}) => {
  const skill = (id: string) => ({
    id, name: id, revision: 2, source_id: 'tools', description: '', category: null, security_level: 'public', version: '1.0', env_groups: [], selectable_env_groups: {}, data_sources: null,
    default_data_source: null, doris_enabled_groups: [], user_env_vars: {}, install_type: 'git', external_repo_url: null, enabled: true, has_mcp_config: false, mcp_oauth: false, is_global: false, ...over,
  })
  reads = { 'GET /api/admin/skills': page(skill('weekly'), skill('search')), 'GET /api/admin/skill-sources': [source('tools'), source('demos')], 'GET /api/admin/env-presets': [] }
  await show(SkillsView)
}
const editPrice = async () => {
  const none = { messages: 0, users: 0, bots: 0, cost_usd: 0, cost_usd_measured: 0 }
  const price = { provider: 'claude', model: 'demo-model', effective_from: '2030-01-01', input_usd: '1', output_usd: '2', cache_read_usd: '3', cache_write_usd: '4', version: 1, source: 'custom' }
  reads = { 'GET /api/admin/statistics': { start: '2030-01-01', end: '2030-01-02', timezone: 'UTC', total: none, daily: [], by_user: [], by_bot: [] }, 'GET /api/admin/model-prices': [price] }
  await show(StatisticsView)
  await click(labelled(t('common.edit')))
}
const switching = async (pick: string) => {
  const relay = (id: string) => ({ id, name: `node-${id}`, runtime_node_id: id, runtime_name: `node-${id}`, model_provider: 'claude', unavailable_reason: null, runtime_online: true, workspace_root: '/work', team_name: null, rate_limit_5h_used_pct: null, rate_limit_7d_used_pct: null })
  reads = { 'GET /api/admin/relay-servers': page(relay('r1'), relay('r2')) }
  for (const id of ['r1', 'r2']) reads[`GET /api/admin/relay-servers/${id}/models`] = { provider: 'claude', mode: 'inherit', models: ['claude/a', 'claude/b'], default: 'claude/a' }
  answered['POST /api/admin/bots/b1/workspace/switch-preview'] = { directory: '/work/demo-bot', exists: false, empty: true, owned: false, marked: false, source_online: true, shared: false, memory_snapshot_at: null }
  await show(SwitchRelayDialog, { visible: true, bot: { id: 'b1', version: 5, relay_server_id: 'r1', model: 'claude/a', backend: 'claude', bot_key: 'demo-bot', working_dir: '/work/demo-bot' } })
  await click(pick === 'model' ? () => [...document.querySelectorAll('.el-select-dropdown__item')].find((option) => option.textContent?.trim() === 'claude/b') : () => document.querySelector(`[data-test="pick-${pick}"] input`))
}
const showRequests = async () => {
  const request = (id: string) => ({ id, status: 'pending', bot_id: 'b1', bot_name: '示例助手', system_key: 'demo', system_name: '演示系统', reason: '查订单', requested_by: '李雷', created_at: AT })
  reads = { 'GET /api/admin/system-access-requests': page(request('a1'), request('a2')) }
  await show(SystemAccessRequestsPanel)
}
const batch = (id: string) => ({
  id, phase: 'running', pause_reason: null, stopping: false, bot_id: 'b1', bot_name: '示例助手', user_id: 'u1', user_name: '李雷', system: 'demo', system_name: '演示系统', operation_id: 'updateItem',
  operation_summary: '改商品', risk: 'write', count: 10, ok: 3, failed: 0, unknown: 0, skipped: 0, pending: 7, duration_seconds: 1, created_at: AT, started_at: AT, finished_at: null,
})
const showBatches = async () => {
  reads = { 'GET /api/admin/system-batches': page(batch('x1'), batch('x2')) }
  await show(SystemBatchesPanel)
}
const showSystems = async () => {
  const system = (key: string) => ({ key, name: key, description: '', base_url: `https://${key}.example.com`, openapi_url: `https://${key}.example.com/openapi.json`, token_provider: 'builtin', enabled: true, sort_order: 0, default_for_all_bots: false, allowed_bot_ids: null, version: 1 })
  reads = { 'GET /api/admin/systems': page(system('orders'), system('stock')), 'GET /api/admin/system-batches': page(), 'GET /api/admin/system-access-requests': page() }
  await show(SystemsView)
}
const catalog = { status: 'ok', module_count: 1, operation_count: 2, hidden_count: 0, lint: [] }
const editSystem = async () => {
  await showSystems()
  Object.assign(reads, { 'GET /api/admin/systems/orders/catalog': catalog, 'GET /api/admin/token-providers': [], 'GET /api/admin/bots': page(), 'GET /api/admin/skills': page() })
  await click(labelled(t('common.edit')))
}
const showTeams = async () => {
  reads = { 'GET /api/admin/teams': [{ id: 't1', slug: 'dev', name_zh: '研发', name_ja: null, name_en: null, sort_order: 0, enabled: true, is_default: false, member_count: 0, rules: [] }] }
  await show(TeamsPanel)
}
const openRules = async () => { await showTeams(); await click(at('rules-t1')) }
/** 够宽时操作按钮在标题右边，不在加载遮罩底下。 */
const showTask = async (over: Parameters<typeof taskDetail>[1], wide = false) => {
  vi.stubGlobal('matchMedia', () => ({ matches: wide, addEventListener() {}, removeEventListener() {} }))
  reads = { 'GET /api/admin/work-tasks/T-7': taskDetail(7, over), 'GET /api/admin/work-tasks/T-7/writes': [], 'GET /api/admin/work-tasks/T-7/attachments': [] }
  await show(WorkTaskDetailView, {}, '/work-tasks/T-7')
}
const writeOff = async () => { await click(at('cancel-task')); await fill(document.querySelector('.assign-box textarea'), '不做了') }
const me = { type: 'human', id: 'u1', name: '李雷' } as const

interface Submission {
  name: string
  open: () => Promise<unknown>
  press: Find
  /** 应当发出的那一个写请求。 */
  request: string
  /** 先弹确认框，点了确定才发。 */
  confirms?: boolean
  /** 确认框里要填的内容。 */
  answer?: string
  /** 请求回来之前点不动的地方；不写就是 press 自己。 */
  locked?: Find[]
  /** 请求回来之前点得动、但什么也不该发生的地方。 */
  ignored?: Find[]
  /** 请求里必须带的内容：同一个地址管着几个动作时用来分清是哪一个。 */
  body?: object
  /** 成功时接口的回答；不写就是没有内容。 */
  result?: unknown
  /** 成功后表单会收起，先重新打开再按。 */
  reopen?: () => Promise<unknown>
  /** 失败后原来的按钮不在了，不能就地重试。 */
  closes?: boolean
}

const wecomButtons = ['check', 'renewed', 'rebind', 'unbind', 'enabled-switch', 'level-all'].map(at)
const SUBMISSIONS: Submission[] = [
  { name: 'a new name for a credential', open: showCredentials, press: at('rename-c1'), confirms: true, request: 'PUT /api/me/credential-items/c1/label', locked: credentialLocks },
  { name: 'a new value for a credential', open: showCredentials, press: at('update-c1'), confirms: true, answer: '246810', request: 'PUT /api/me/credential-items/c1', locked: credentialLocks },
  { name: 'deletion of a credential', open: showCredentials, press: at('delete-c1'), confirms: true, request: 'DELETE /api/me/credential-items/c1', locked: credentialLocks },

  { name: 'the end of a Feishu authorization', open: showFeishu, press: at('revoke-b1'), confirms: true, request: 'DELETE /api/me/feishu-authorizations/b1', result: { remote_revoked: true }, locked: [at('revoke-b1'), at('revoke-b2'), labelled(t('myFeishu.refresh'))] },

  { name: 'a WeCom renewal', open: showWecom, press: at('renewed'), confirms: true, request: `POST ${WECOM}/renewed`, result: wecomBinding, locked: wecomButtons },
  { name: 'the end of a WeCom binding', open: showWecom, press: at('unbind'), confirms: true, request: `DELETE ${WECOM}`, result: wecomBinding, locked: wecomButtons },
  { name: 'a WeCom permission check', open: showWecom, press: at('check'), request: `POST ${WECOM}/check`, result: wecomBinding, locked: wecomButtons },
  { name: 'pausing a WeCom binding', open: showWecom, press: at('enabled-switch'), request: `PATCH ${WECOM}`, body: { enabled: false }, result: wecomBinding, locked: ['check', 'renewed', 'rebind', 'unbind', 'level-all'].map(at), ignored: [at('enabled-switch')] },
  { name: 'another WeCom access level', open: showWecom, press: at('level-all'), request: `PATCH ${WECOM}`, body: { authorization_level: 'all' }, result: wecomBinding, locked: wecomButtons },
  { name: 'a scan that replaces a WeCom binding', open: showWecom, press: at('rebind'), confirms: true, request: `POST ${WECOM}/scan`, locked: [], closes: true },

  { name: 'deletion of a platform app', open: showApps, press: at('delete-p1'), confirms: true, request: 'DELETE /api/admin/platform-apps/p1', locked: [] },
  { name: 'deletion of a repository gate', open: showGates, press: at(`delete-${REPO}`), confirms: true, request: `DELETE /api/admin/repo-gates/${REPO}`, locked: [] },

  { name: 'disabling a runtime', open: () => nodeMenu(), press: at('toggle-runtime'), confirms: true, request: 'PATCH /api/admin/runtime-nodes/n1', body: { is_active: false }, locked: [at('runtime-more')] },
  { name: 'enabling a runtime', open: () => nodeMenu({ is_active: false }), press: at('toggle-runtime'), request: 'PATCH /api/admin/runtime-nodes/n1', body: { is_active: true }, locked: [at('runtime-more')], ignored: [at('toggle-runtime'), at('delete-runtime')] },
  { name: 'draining a runtime', open: () => nodeMenu(), press: at('drain-runtime'), confirms: true, request: 'PATCH /api/admin/runtime-nodes/n1', body: { draining: true }, locked: [at('runtime-more')] },
  { name: 'deletion of a runtime', open: () => nodeMenu(), press: at('delete-runtime'), confirms: true, request: 'DELETE /api/admin/runtime-nodes/n1', locked: [at('runtime-more')], ignored: [at('delete-runtime')] },
  { name: 'a new name for a runtime', open: async () => { await showNodes(); await renameNode() }, reopen: renameNode, press: at('save-runtime'), request: 'PATCH /api/admin/runtime-nodes/n1', body: { name: 'renamed-node' } },
  { name: 'a login check of a runtime', open: () => showNodes({ capabilities: { claude: { installed: true, login: 'required', login_refresh_v1: true } } }), press: at('refresh-login'), request: 'POST /api/admin/runtime-nodes/n1/claude/refresh-login' },
  { name: 'a link that installs a runtime', open: async () => { await showNodes(); await click(at('install-runtime')) }, press: at('create-runtime-link'), request: 'POST /api/admin/runtime-nodes/install-links', result: { command: 'demo', expires_at: AT }, reopen: () => click(at('install-runtime')) },

  { name: 'cancellation of a running task', open: showRuntime, press: at('cancel-5'), confirms: true, request: 'POST /api/admin/runtime/tasks/5/cancel', locked: [] },
  { name: 'draining of a service instance', open: showRuntime, press: at('drain-worker-1'), confirms: true, request: 'POST /api/admin/runtime/drain', body: { instance_id: 'worker-1' }, locked: [] },
  { name: 'draining of a connection', open: showRuntime, press: at('drain-bot-demo-bot'), confirms: true, request: 'POST /api/admin/runtime/drain', body: { bot_key: 'demo-bot' }, locked: [] },

  ...['save', 'save-runtime', 'save-prompts'].map((name) => (
    { name: `platform settings through ${name}`, open: editSettings, press: at(name), request: 'PUT /api/admin/settings', result: { max_concurrent_tasks: 40, prompt_group_rules: '群里先说结论' }, locked: ['save', 'save-runtime', 'save-prompts'].map(at) }
  )),

  { name: 'the check before a scan', open: setup, press: at('scan-create'), request: 'POST /api/admin/bots' },
  {
    name: 'the first employee', press: at('registration-reuse'), request: 'POST /api/admin/bots', locked: [at('registration-reuse'), at('scan-create')], closes: true,
    open: async () => {
      await setup()
      answered = { 'POST /api/admin/bots': { valid: true }, 'POST /api/admin/feishu-app-registrations': reusable }
      await click(at('scan-create'))
      delete answered['POST /api/admin/bots']
    },
  },
  { name: 'leaving the guide', open: setup, press: labelled(t('onboarding.skip')), confirms: true, request: 'POST /api/admin/onboarding/complete', locked: [] },

  { name: 'a skill for everyone', open: () => showSkills(), press: at('global-weekly'), confirms: true, request: 'PUT /api/admin/skills/weekly/global', body: { is_global: true }, result: { is_global: false }, locked: [] },
  { name: 'the end of a skill for everyone', open: () => showSkills({ is_global: true }), press: at('global-weekly'), confirms: true, request: 'PUT /api/admin/skills/weekly/global', body: { is_global: false, keep_installed: false }, result: { is_global: true }, locked: [] },
  { name: 'deletion of a skill', open: () => showSkills(), press: at('delete-weekly'), confirms: true, request: 'DELETE /api/admin/skills/weekly', locked: [at('delete-weekly'), at('delete-search')] },
  { name: 'the upgrade of a skill', open: () => showSkills(), press: at('upgrade-weekly'), confirms: true, request: 'POST /api/admin/skills/weekly/upgrade', result: { queued: [], skipped: [] }, locked: [at('upgrade-weekly'), at('upgrade-search')] },

  { name: 'turning a skill off', open: () => showSkills(), press: at('enabled-weekly'), request: 'PATCH /api/admin/skills/weekly', body: { enabled: false }, result: { enabled: true } },
  { name: 'an import of a skill source', open: () => showSkills(), press: labelled(t('skillEditor.sync')), request: 'POST /api/admin/skill-sources/tools/sync', result: { created: 0, updated: 0, unchanged: 1, skipped: 0 }, locked: [labelled(t('skillEditor.sync')), labelled(t('skillEditor.sync'), 1)] },

  { name: 'a model price', open: editPrice, press: labelled(t('common.save'), 0, '.el-dialog'), request: 'PUT /api/admin/model-prices', reopen: () => click(labelled(t('common.edit'))) },

  { name: 'another model for an employee', open: () => switching('model'), press: at('switch-confirm'), request: 'POST /api/admin/bots/b1/switch-relay', locked: [at('switch-confirm'), at('switch-cancel')] },
  { name: 'another runtime for an employee', open: () => switching('r2'), press: at('switch-confirm'), request: 'POST /api/admin/bots/b1/switch-relay', locked: [at('switch-confirm'), at('switch-cancel')] },

  { name: 'approval of a system request', open: showRequests, press: at('approve-a1'), confirms: true, request: 'POST /api/admin/system-access-requests/a1/decide', body: { decision: 'approve' }, locked: [at('approve-a1'), at('reject-a1')], ignored: [at('approve-a2'), at('reject-a2')] },
  { name: 'rejection of a system request', open: showRequests, press: at('reject-a1'), confirms: true, answer: '先走别的流程', request: 'POST /api/admin/system-access-requests/a1/decide', body: { decision: 'reject', note: '先走别的流程' }, locked: [at('approve-a1'), at('reject-a1')], ignored: [at('approve-a2'), at('reject-a2')] },
  { name: 'stopping of a batch', open: showBatches, press: at('stop-batch-x1'), confirms: true, request: 'POST /api/admin/system-batches/x1/stop', result: batch('x1'), ignored: [at('stop-batch-x2')] },
  { name: 'an access test of a business system', open: showSystems, press: labelled(t('infra.testAccess')), request: 'POST /api/admin/systems/test-access', body: { system_key: 'orders' }, result: { success: true, status_code: 200, message: '' }, ignored: [labelled(t('infra.testAccess'), 1)] },
  { name: 'deletion of a business system', open: showSystems, press: labelled(t('common.delete')), confirms: true, request: 'DELETE /api/admin/systems/orders', locked: [] },
  { name: 'a reload of system operations', open: editSystem, press: at('refresh-catalog'), request: 'POST /api/admin/systems/orders/catalog/refresh', result: catalog },
  { name: 'the assignment rules of a team', open: openRules, reopen: () => click(at('rules-t1')), press: at('save-rules'), request: 'PUT /api/admin/teams/t1/rules' },
  { name: 'deletion of a team', open: showTeams, press: at('delete-team-t1'), confirms: true, request: 'DELETE /api/admin/teams/t1', locked: [] },

  { name: 'the start of a task', open: () => showTask({ needs_drive: true }), press: at('start-task'), request: 'POST /api/admin/work-tasks/T-7/start', result: taskDetail(7, { needs_drive: true }) },
  {
    name: 'delivery of a task', press: at('note-submit'), request: 'POST /api/admin/work-tasks/T-7/complete', result: taskDetail(7, { assignee: me }), reopen: () => click(at('deliver')),
    open: async () => { await showTask({ assignee: me }, true); await click(at('deliver')) },
  },
  {
    name: 'cancellation of a task', press: at('note-submit'), request: 'POST /api/admin/work-tasks/T-7/cancel', result: taskDetail(7, { assignee: me }), reopen: () => writeOff(),
    open: async () => { await showTask({ assignee: me }, true); await writeOff() },
  },
]

it.each(SUBMISSIONS)('sends $name once however often it is pressed, and again after a failure', async (submission) => {
  const { open, press, request, body = {}, result = null, confirms = false, answer, locked = [press], ignored = [], reopen, closes = false } = submission
  await open()
  expect(writes()).toEqual([])

  if (confirms) {
    // 关掉确认框就是不做了：什么都不发，也不能把按钮锁死。
    expect(await click(press)).toBe(true)
    await dismiss()
    expect(writes()).toEqual([])
  }
  expect(await click(press)).toBe(true)
  if (confirms) {
    // 还没点确定：什么都不发，再点也不会多弹一个。
    await click(press)
    expect(writes()).toEqual([])
    expect(confirmBoxes()).toHaveLength(1)
    await agree(answer)
  }
  expect(writes()).toEqual([request])
  expect(sent[0]!.body ?? {}).toMatchObject(body)

  for (const [index, find] of locked.entries()) expect([index, await click(find)]).toEqual([index, false])
  for (const find of ignored) await click(find)
  expect(confirmBoxes()).toHaveLength(0)
  expect(writes()).toEqual([request])

  sent[0]!.fail()
  await flushPromises()
  if (closes) return
  for (const [index, find] of locked.entries()) expect([index, reachable(find)]).toEqual([index, true])
  expect(await click(press)).toBe(true)
  if (confirms) await agree(answer)
  expect(writes()).toEqual([request, request])
  expect(sent[1]!.body).toEqual(sent[0]!.body)

  // 成功以后还能再按：不能停在「处理中」。
  sent[1]!.succeed(result)
  await flushPromises()
  await reopen?.()
  expect(await click(press)).toBe(true)
})

// 换机在后台跑好几分钟：排上之后到结束之前都不能再排一次，没换成的可以再来。
it('keeps the switch locked while the background job is running', async () => {
  await switching('r2')
  vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'setInterval', 'clearInterval'] })
  const job = 'GET /api/admin/bots/b1/switch-jobs/9'
  reads[job] = { status: 'running', phase: 'copying', result: null, error: null }
  answered['POST /api/admin/bots/b1/switch-relay'] = { task_id: 9 }
  await click(at('switch-confirm'))
  expect(at('switch-cancel-job')()).not.toBeNull()
  expect(await click(at('switch-confirm'))).toBe(false)
  await vi.advanceTimersByTimeAsync(3000)
  expect(await click(at('switch-confirm'))).toBe(false)
  reads[job] = { status: 'failed', phase: 'copying', result: null, error: '没换成' }
  await vi.advanceTimersByTimeAsync(3000)
  expect(await click(at('switch-confirm'))).toBe(true)
})

// 这两处点第二下会再发一次：带的必须是同一个目标状态，不能又翻回去。
it('asks for the same state when the switch of a platform app is pressed twice', async () => {
  await showApps()
  await click(at('toggle-p1'))
  await click(at('toggle-p1'))
  expect(new Set(writes())).toEqual(new Set(['PUT /api/admin/platform-apps/p1']))
  expect(sent.map((request) => (request.body as { enabled: boolean }).enabled)).not.toContain(true)
})
it('asks for the same state when watching a task is pressed twice', async () => {
  await showTask({ watching: false }, true)
  await click(labelled(t('workTasks.watch')))
  await click(labelled(t('workTasks.watch')))
  expect(new Set(writes())).toEqual(new Set(['POST /api/admin/work-tasks/T-7/watch']))
  expect(sent.map((request) => request.body)).not.toContainEqual({ on: false })
})
