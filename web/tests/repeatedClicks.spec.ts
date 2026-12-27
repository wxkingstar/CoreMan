import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import ElementPlus, { ElMessage } from 'element-plus'
import { createPinia, setActivePinia } from 'pinia'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type { Component } from 'vue'
import { createMemoryHistory, createRouter } from 'vue-router'
import AlertSettings from '@/components/AlertSettings.vue'
import AssistantExtensions from '@/components/AssistantExtensions.vue'
import AssistantPlatformSettings from '@/components/AssistantPlatformSettings.vue'
import BatchAlertDialog from '@/components/BatchAlertDialog.vue'
import BotApiAccess from '@/components/BotApiAccess.vue'
import BotCollaborators from '@/components/BotCollaborators.vue'
import BotHumanCollaborators from '@/components/BotHumanCollaborators.vue'
import BotMemories from '@/components/BotMemories.vue'
import BotSkills from '@/components/BotSkills.vue'
import NotificationSettings from '@/components/NotificationSettings.vue'
import RelayLiveStatus from '@/components/RelayLiveStatus.vue'
import RuntimeBotsDialog from '@/components/RuntimeBotsDialog.vue'
import RuntimeRebalanceDialog from '@/components/RuntimeRebalanceDialog.vue'
import RuntimeSeatsDialog from '@/components/RuntimeSeatsDialog.vue'
import SystemGrants from '@/components/SystemGrants.vue'
import WorkspaceDrawer from '@/components/WorkspaceDrawer.vue'
import { i18n } from '@/i18n'
import { answerConfirm, deferred, fakeApi, Refused } from './panelHarness'

// 弹窗渲染到 body 下，元素都从 document 里找；真按钮置灰或转圈时点了不会有反应。
function find<T extends HTMLElement = HTMLElement>(selector: string) {
  const found = document.querySelector<T>(selector)
  if (!found) throw new Error(`页面上没有 ${selector}`)
  return found
}
function label(text: string) {
  const found = [...document.querySelectorAll('button')].find(node => node.textContent?.trim() === text)
  if (!found) throw new Error(`页面上没有「${text}」按钮`)
  return found
}
const test = (name: string) => find(`[data-test="${name}"]`)
const press = async (...elements: HTMLElement[]) => {
  for (const element of elements) { element.click(); await flushPromises() }
}
function type(selector: string, value: string) {
  const input = find<HTMLInputElement>(selector)
  input.value = value
  input.dispatchEvent(new Event('input'))
  return flushPromises()
}

const emptyPage = { items: [], total: 0 }
const bot = '/api/admin/bots/b1'
let wrapper: VueWrapper
async function open(component: Component, props: Record<string, unknown> = {}) {
  const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/bots/:id', name: 'bot-detail', component: { template: '<div />' } }, { path: '/:rest(.*)*', component: { template: '<div />' } }] })
  wrapper = mount(component, { props, global: { plugins: [ElementPlus, i18n, router] }, attachTo: document.body }) as VueWrapper
  await flushPromises()
}

beforeEach(() => {
  setActivePinia(createPinia())
  for (const kind of ['success', 'warning', 'error'] as const) vi.spyOn(ElMessage, kind).mockReturnValue({ close: () => {} })
})
afterEach(() => {
  wrapper.unmount()
  document.body.innerHTML = ''
  vi.restoreAllMocks()
})

interface Case {
  open: [Component, Record<string, unknown>?]
  /** 打开页面要读的内容。 */
  reads: Parameters<typeof fakeApi>[0]
  /** 点按钮之前要先填好、点开的东西。 */
  prepare?: () => unknown
  button: () => HTMLElement
  /** 等结果时还会去点的别的入口；默认只再点同一个按钮。 */
  also?: () => HTMLElement[]
  sends: string
}

const extensions = '/api/admin/assistants/extensions'
const candidate = { id: 'c1', files: ['SKILL.md'], digest: 'a'.repeat(64), size: 1, tools: [], background: false }
const target = { skill_id: 's1', system_key: null, kind: 'git', name: 'demo', revision: 4, problem: null, release: null }
const extensionCase = (over: object): Pick<Case, 'open' | 'reads'> => ({
  open: [AssistantExtensions], reads: { [`GET ${extensions}`]: { targets: [{ ...target, ...over }] }, [`POST ${extensions}/prepare`]: candidate },
})

const batchAlert: Pick<Case, 'open' | 'reads'> = {
  open: [BatchAlertDialog, { modelValue: true }],
  reads: { 'GET /api/admin/batch-alert': { version: 3, enabled: true, threshold: 1000, timezone: '', url_host: 'hooks.example.com', header_names: [], template: '{}', variables: [] } },
}

const alias = { id: 'a1', alias: 'ops', chat_id: 'oc_ops', created_by: null, created_at: '2026-01-02T00:00:00Z' }
const apiAccess: Pick<Case, 'open' | 'reads'> = {
  open: [BotApiAccess, { botId: 'b1', canEdit: true, active: true }], reads: { [`GET ${bot}/api-access`]: { enabled: true, aliases: [alias] } },
}
const botHelp = (accept: boolean): Pick<Case, 'open' | 'reads'> => ({
  open: [BotCollaborators, { botId: 'b1', canEdit: true, active: true }],
  reads: { [`GET ${bot}/bot-help`]: { accept_bot_help: accept, permission: 'granted', active_count: 0 } },
})

const humans = `${bot}/human-collaborators`
const human = { id: 'h1', user_id: 'u2', name: '库存专家', position: null, department: null, responsibility: '库存', enabled: true, version: 4, reachable: true, active_count: 0 }
const humanCase = (enabled = true): Pick<Case, 'open' | 'reads'> => ({
  open: [BotHumanCollaborators, { botId: 'b1', canEdit: true, active: true }],
  reads: { [`GET ${humans}`]: [{ ...human, enabled }] },
})
/** 改好说明但还没保存。 */
async function editHuman() {
  await press(label('编辑说明'))
  await type('textarea[data-test="human-responsibility"]', '盘点差异')
}

const memories = `${bot}/memories`
const memoryCase: Pick<Case, 'open' | 'reads'> = {
  open: [BotMemories, { botId: 'b1' }],
  reads: { [`GET ${memories}`]: [{ id: 'm1', bot_id: 'b1', file_name: 'a.md', name: null, description: null, type: null, content_hash: 'h', file_mtime: null, collected_from: null, deleted_at: null, version: 2 }] },
}
const skill = { skill_id: 's1', name: 'demo', status: 'installed', revision: 6, version: '1.0', selected_env_groups: [], user_env_vars: {}, security_prompt: null, error_message: null, mcp_oauth: true, mcp_authorized: true, mcp_authorized_at: '2026-01-02T00:00:00Z', mcp_authorized_by: null }
const skillCase: Pick<Case, 'open' | 'reads'> = {
  open: [BotSkills, { botId: 'b1' }], reads: { 'GET /api/admin/skills': emptyPage, [`GET ${bot}/skills`]: { items: [skill], pending_approvals: [] } },
}

const side = (id: string) => ({ relay_id: id, runtime: id, provider: 'claude', model: 'demo-model' })
const planOf = (name: string) => ({
  computed_at: '2026-12-12T00:00:00Z', target_pct: 90, fill_pct: 70, priority: ['claude'], pools: [], assistants: 0,
  items: [{ bot_id: `id-${name}`, bot_key: name, name, avatar_url: null, model_pinned: false, weekly_tokens: 1, messages: 1, changed: true, movable: true, reason: 'over', lossy: false, from: side('r1'), to: side('r2') }],
})

const seats = '/api/admin/runtime-nodes/n1/claude/seats'
const seatCase = (over: object = {}): Pick<Case, 'open' | 'reads'> => {
  const claude = {
    installed: true, login: 'ready', seat_switch_v1: true, seat_quota_probe_v1: true, claude_setup_token_v1: true,
    seats: [{ id: 'default', label: '', account: '', login: 'ready', active: true }, { id: 'spare', label: '备用', account: '', login: 'ready', active: false, ...over }],
  }
  return {
    open: [RuntimeSeatsDialog, { visible: true, node: { id: 'n1', name: 'demo-node', capabilities: { claude }, backends: [] } }],
    reads: { [`POST ${seats}/spare/login`]: { session_id: 'x1', authorization_url: 'https://example.com/a', user_code: '', needs_code: true, expires_in: 900 } },
  }
}

const system = { key: 'orders', name: '订单', description: '', base_url: 'https://orders.example.com', openapi_url: '', enabled: true, sort_order: 0, default_for_all_bots: false, allowed_bot_ids: null, version: 1, token_delivery: 'proxy' }

const files = `${bot}/workspace`
const entry = (path: string) => ({ name: path, path, type: 'file', size: 4 })
const workspaceReads = {
  [`GET ${files}`]: { directory: '/srv/demo', state: 'ready' }, [`GET ${files}/files`]: { entries: [entry('a.md'), entry('b.md')] },
  [`GET ${files}/file`]: { content: 'text', data: btoa('text'), hash: 'h1', editable: true, size: 4, eof: true },
}
const fileButton = (name: string) => {
  const found = [...document.querySelectorAll<HTMLElement>('.file-list button')].find(node => node.textContent?.trim().endsWith(name))
  if (!found) throw new Error(`文件列表里没有 ${name}`)
  return found
}
async function editFile() {
  await press(fileButton('a.md'))
  await type('textarea[data-test="workspace-editor"]', 'my edits')
}

const cases: Record<string, Case> = {
  'alert recipients: save': {
    open: [AlertSettings], reads: { 'GET /api/admin/alert-settings': { channels: [], version: 1 }, 'GET /api/admin/platform-apps': emptyPage, 'GET /api/admin/users': emptyPage },
    button: () => label('保存'), sends: 'PUT /api/admin/alert-settings',
  },
  'assistant extensions: prepare': { ...extensionCase({}), prepare: () => press(test('select')), button: () => test('prepare'), sends: `POST ${extensions}/prepare` },
  'assistant extensions: publish': {
    ...extensionCase({}), prepare: async () => { await press(test('select')); await press(test('prepare')) }, button: () => test('publish'), sends: `PUT ${extensions}/c1`,
  },
  'assistant extensions: revoke': { ...extensionCase({ release: { ...candidate, valid: true } }), button: () => test('revoke'), sends: `DELETE ${extensions}/c1` },
  'assistant platform settings: save': {
    open: [AssistantPlatformSettings, { isPlatformAdmin: true }], reads: { 'GET /api/admin/settings': {}, 'GET /api/admin/departments/tree': [] },
    prepare: () => type('textarea[data-test="assistant-domains"]', 'docs.example.com'), button: () => test('save-assistant-platform'), sends: 'PUT /api/admin/settings',
  },
  'batch alert: save': { ...batchAlert, button: () => test('alert-save'), sends: 'PUT /api/admin/batch-alert' },
  'batch alert: test': { ...batchAlert, button: () => test('alert-test'), sends: 'POST /api/admin/batch-alert/test' },
  'API access: unbind': { ...apiAccess, button: () => test('remove-alias-ops'), sends: `DELETE ${bot}/api-aliases/a1` },
  'API access: switch': { ...apiAccess, button: () => test('api-access-switch'), sends: `PATCH ${bot}/api-access` },
  'help from other bots: turn on': { ...botHelp(false), button: () => test('accept-switch'), sends: `PATCH ${bot}/bot-help` },
  'help from other bots: turn off': { ...botHelp(true), button: () => test('accept-switch'), sends: `PATCH ${bot}/bot-help` },
  'colleagues: save': { ...humanCase(), prepare: editHuman, button: () => test('save-human'), sends: `PATCH ${humans}/h1` },
  'colleagues: pause': { ...humanCase(), button: () => label('暂停协作'), sends: `PATCH ${humans}/h1` },
  'colleagues: resume': { ...humanCase(false), button: () => label('启用协作'), sends: `PATCH ${humans}/h1` },
  'colleagues: remove': { ...humanCase(), button: () => label('移除同事'), sends: `DELETE ${humans}/h1` },
  'memories: save': {
    ...memoryCase, prepare: async () => { await press(label('新建')); await type('.el-dialog input[maxlength="200"]', 'b.md') }, button: () => test('memory-save'), sends: `POST ${memories}`,
  },
  'memories: delete': { ...memoryCase, button: () => label('删除'), sends: `DELETE ${memories}/m1` },
  'memories: collect': { ...memoryCase, button: () => label(i18n.global.t('memory.collect')), sends: `POST ${memories}/collect` },
  'memories: deploy': { ...memoryCase, button: () => label(i18n.global.t('memory.deploy')), sends: `POST ${memories}/deploy` },
  'skills: revoke authorization': { ...skillCase, button: () => test('mcp-revoke'), sends: `DELETE ${bot}/skills/s1/mcp-login` },
  'skills: uninstall': { ...skillCase, button: () => label('停用 / 撤回'), sends: `DELETE ${bot}/skills/s1` },
  'mail settings: save': {
    open: [NotificationSettings], reads: { 'GET /api/admin/notification-settings': { enabled: true, host: 'smtp.example.com', port: 465, security: 'tls', username: '', sender: '', version: 1, has_password: false } },
    prepare: () => type('input[type="password"]', 'demo-password'), button: () => test('save-smtp'), sends: 'PUT /api/admin/notification-settings',
  },
  // 额度探测和健康检查占同一个节点，一个没排上之前另一个也不能点。
  'runtime live status: probe': {
    open: [RelayLiveStatus, { relayId: 'r1', name: 'demo' }], reads: { 'GET /api/admin/relay-servers/r1/live-status': { active_tasks: [] } },
    prepare: () => press(find('button')), button: () => label(i18n.global.t('relayAgent.quotaProbe')),
    also: () => [label(i18n.global.t('relayAgent.quotaProbe')), label(i18n.global.t('relayAgent.healthCheck'))], sends: 'POST /api/admin/relay-servers/r1/agent-probe',
  },
  'runtime rebalance: save': {
    open: [RuntimeRebalanceDialog, { visible: true }], reads: { 'GET /api/admin/runtime-rebalance': planOf('one') },
    button: () => test('rebalance-save'), sends: 'POST /api/admin/runtime-rebalance/apply',
  },
  'seats: add': { ...seatCase(), prepare: () => type('input[data-test="seat-label-claude"]', '新席位'), button: () => test('seat-add-claude'), sends: `POST ${seats}` },
  'seats: switch to': { ...seatCase(), button: () => test('activate-spare'), sends: `POST ${seats}/spare/activate` },
  'seats: pause': { ...seatCase(), button: () => test('pause-spare'), sends: `POST ${seats}/spare/pause` },
  'seats: resume': { ...seatCase({ paused: true }), button: () => test('resume-spare'), sends: `POST ${seats}/spare/resume` },
  'seats: remove': { ...seatCase(), button: () => test('remove-spare'), sends: `DELETE ${seats}/spare` },
  'seats: refresh quota': { ...seatCase(), button: () => test('probe-spare'), sends: `POST ${seats}/spare/quota-probe` },
  'seats: sign in': { ...seatCase(), button: () => test('login-spare'), sends: `POST ${seats}/spare/login` },
  'seats: sign in with a long-lived token': { ...seatCase(), button: () => test('login-token-spare'), sends: `POST ${seats}/spare/login` },
  'seats: finish signing in': {
    ...seatCase(), prepare: async () => { await press(test('login-spare')); await type('input[data-test="seat-login-code"]', 'code') },
    button: () => test('seat-login-finish'), sends: `POST ${seats}/spare/login/complete`,
  },
  'business systems: save': {
    open: [SystemGrants, { botId: 'b1' }], reads: { 'GET /api/admin/systems': { items: [system], total: 1 }, [`GET ${bot}/system-grants`]: { is_assistant: false, system_keys: [], write_keys: [], version: 3 } },
    prepare: () => press(find('input[value="orders"]')), button: () => test('save-grants'), sends: `PUT ${bot}/system-grants`,
  },
  'working directory: save file': {
    open: [WorkspaceDrawer, { botId: 'b1', visible: true }], reads: workspaceReads, prepare: editFile, button: () => label(i18n.global.t('workspaceFiles.save')), sends: `PUT ${files}/file`,
  },
}

describe('clicking again before the answer is back', () => {
  it.each(Object.entries(cases))('%s is sent once, and can be tried again after a refusal', async (_name, row) => {
    const api = fakeApi({ ...row.reads })
    answerConfirm(...Array<'yes'>(6).fill('yes'))
    await open(...row.open)
    await row.prepare?.()
    const answer = deferred<Refused>()
    api.on(row.sends, () => answer.promise)
    const sent = () => api.sent.filter(request => `${request.method} ${request.url}` === row.sends)
    await press(row.button())
    expect(sent()).toHaveLength(1)
    await press(...(row.also?.() ?? [row.button(), row.button()]))
    expect(sent()).toHaveLength(1)
    answer.resolve(new Refused(500, '暂时处理不了')); await flushPromises()
    // 失败以后不能一直锁着，填好的内容和版本也要原样再发一次。
    await press(row.button())
    expect(sent()).toHaveLength(2)
    expect(sent()[1]).toEqual(sent()[0])
  })

  it.each([
    'assistant extensions: revoke', 'API access: unbind', 'help from other bots: turn off', 'colleagues: pause', 'colleagues: remove',
    'memories: delete', 'memories: deploy', 'skills: revoke authorization', 'skills: uninstall',
    'runtime rebalance: save', 'seats: switch to', 'seats: pause', 'seats: remove',
  ])('%s sends nothing when not confirmed, and can be asked again', async (name) => {
    const row = cases[name]
    const api = fakeApi({ ...row.reads })
    answerConfirm('no', 'yes')
    await open(...row.open)
    await press(row.button())
    expect(api.writes()).toEqual([])
    await press(row.button())
    expect(api.writes().map(request => `${request.method} ${request.url}`)).toEqual([row.sends])
  })

  // 已经处理完、列表还没重新读回来时，旧的一行仍在页面上。
  it.each([
    ['memories: delete', `GET ${memories}`],
    ['skills: revoke authorization', `GET ${bot}/skills`],
    ['skills: uninstall', `GET ${bot}/skills`],
  ])('%s is not sent again for a row that is still being refreshed', async (name, list) => {
    const row = cases[name]
    const api = fakeApi({ ...row.reads, [row.sends]: null })
    answerConfirm('yes', 'yes', 'yes')
    await open(...row.open)
    const refreshed = deferred<object>()
    api.on(list, () => refreshed.promise)
    await press(row.button(), row.button())
    expect(api.writes()).toHaveLength(1)
    refreshed.resolve(row.reads[list] as object); await flushPromises()
    await press(row.button())
    expect(api.writes()).toHaveLength(2)
  })

  it.each<[string, object, string?]>([
    ['alert recipients: save', { channels: [], version: 2 }, '2'],
    ['assistant platform settings: save', {}],
    ['batch alert: test', { ok: true, reason: '', response: '' }],
    ['API access: switch', { enabled: false, aliases: [] }],
    ['help from other bots: turn on', { accept_bot_help: false, permission: 'granted', active_count: 0 }],
    ['mail settings: save', { version: 2, has_password: true }, '2'],
    ['runtime live status: probe', {}],
    ['seats: refresh quota', { seats: [{ id: 'spare', label: '备用', account: '', login: 'ready', active: false }], observed: true }],
    ['business systems: save', { is_assistant: false, system_keys: [], write_keys: [], version: 4 }, '4'],
  ])('%s can be sent again after it succeeded', async (name, reply, version) => {
    const row = cases[name]
    const api = fakeApi({ ...row.reads, [row.sends]: reply })
    await open(...row.open)
    for (const times of [1, 2]) {
      // 探测按钮在弹窗里，只用打开一次。
      if (times === 1 || name !== 'runtime live status: probe') await row.prepare?.()
      await press(row.button())
      expect(api.writes()).toHaveLength(times)
    }
    // 带着上一次保存后的新版本，否则会被当成别人改过。
    if (version) expect(api.writes()[1].ifMatch?.replace(/"/g, '')).toBe(version)
  })

  it('locks the alert recipients while they are being saved', async () => {
    const { open: page, reads, sends } = cases['alert recipients: save']
    const channels = [{ platform_app_id: 'p1', user_id: 'u1' }]
    const answer = deferred<object>()
    fakeApi({ ...reads, 'GET /api/admin/alert-settings': { channels, version: 1 }, [sends]: () => answer.promise })
    await open(...page)
    const shown = () => document.querySelectorAll('.alert-row').length
    await press(label('保存'), label('删除'))
    // 保存成功会用返回的名单盖掉页面上的，这时改的会丢。
    expect(shown()).toBe(1)
    answer.resolve({ channels, version: 2 }); await flushPromises()
    await press(label('删除'))
    expect(shown()).toBe(0)
  })

  it('does not add a seat while another seat is being changed', async () => {
    const { open: page, reads } = seatCase()
    const answer = deferred<Refused>()
    const api = fakeApi({ ...reads, [`POST ${seats}/spare/pause`]: () => answer.promise })
    answerConfirm('yes')
    await open(...page)
    await type('input[data-test="seat-label-claude"]', '新席位')
    await press(test('pause-spare'), test('seat-add-claude'))
    expect(api.writes().map(request => request.url)).toEqual([`${seats}/spare/pause`])
    answer.resolve(new Refused(500, '暂时处理不了')); await flushPromises()
    await press(test('seat-add-claude'))
    expect(api.writes().map(request => request.url)).toEqual([`${seats}/spare/pause`, seats])
  })

  it('sends the sign-in code once when Enter is pressed again', async () => {
    const { open: page, reads } = seatCase()
    const answer = deferred<Refused>()
    const api = fakeApi({ ...reads, [`POST ${seats}/spare/login/complete`]: () => answer.promise })
    await open(...page)
    await press(test('login-spare'))
    await type('input[data-test="seat-login-code"]', 'code')
    const enter = () => { find('input[data-test="seat-login-code"]').dispatchEvent(new KeyboardEvent('keyup', { key: 'Enter' })); return flushPromises() }
    await enter()
    await enter()
    expect(api.sent.filter(request => request.url.endsWith('/complete'))).toHaveLength(1)
    answer.resolve(new Refused(500, '暂时处理不了')); await flushPromises()
  })
})

describe('leaving or moving on while a request is on its way', () => {
  it('keeps the colleague form open until saving is over', async () => {
    const { open: page, reads } = humanCase()
    const answer = deferred<Refused>()
    fakeApi({ ...reads, [`PATCH ${humans}/h1`]: () => answer.promise })
    const confirm = answerConfirm('yes', 'yes')
    await open(...page)
    await editHuman()
    await press(test('save-human'))
    const visible = () => wrapper.findComponent({ name: 'ElDrawer' }).props('modelValue')
    // 右上角的叉没有置灰，靠关闭函数自己挡。
    await press(find('.el-drawer__close-btn'))
    expect(confirm).not.toHaveBeenCalled()
    expect(visible()).toBe(true)
    answer.resolve(new Refused(500, '暂时处理不了')); await flushPromises()
    expect(find('.el-drawer').textContent).toContain('暂时处理不了')
    expect(find<HTMLTextAreaElement>('textarea[data-test="human-responsibility"]').value).toBe('盘点差异')
    await press(find('.el-drawer__close-btn'))
    expect(confirm).toHaveBeenCalledTimes(1)
    expect(visible()).toBe(false)
  })

  it('asks once before pausing a colleague, however often it is clicked', async () => {
    const { open: page, reads } = humanCase()
    const api = fakeApi({ ...reads, [`PATCH ${humans}/h1`]: { ...human, enabled: false, version: 5 } })
    const answer = deferred<never>()
    const confirm = answerConfirm().mockReturnValue(answer.promise)
    await open(...page)
    await press(label('暂停协作'), label('暂停协作'), label('移除同事'))
    expect(confirm).toHaveBeenCalledTimes(1)
    expect(api.writes()).toEqual([])
    answer.resolve('confirm' as never); await flushPromises()
    expect(api.writes()).toMatchObject([{ method: 'PATCH', url: `${humans}/h1`, body: { enabled: false } }])
  })

  it('opens one file at a time and asks once before dropping the edits', async () => {
    const answer = deferred<object>()
    const api = fakeApi({ ...workspaceReads })
    const confirm = answerConfirm('yes', 'yes', 'yes')
    await open(WorkspaceDrawer, { botId: 'b1', visible: true })
    await editFile()
    api.on(`GET ${files}/file`, () => answer.promise)
    const opened = () => api.sent.filter(request => request.url === `${files}/file`).map(request => request.params.path)
    await press(fileButton('b.md'), fileButton('b.md'), fileButton('a.md'))
    expect(confirm).toHaveBeenCalledTimes(1)
    expect(opened()).toEqual(['a.md', 'b.md'])
    answer.resolve({ content: 'other', data: btoa('other'), hash: 'h2', editable: true, size: 5, eof: true }); await flushPromises()
    expect(find<HTMLTextAreaElement>('textarea[data-test="workspace-editor"]').value).toBe('other')
  })

  it('shows the usage of the window chosen last, whatever comes back late', async () => {
    const usage = (name: string) => ({ items: [{ bot_id: name, bot_key: name, name, avatar_url: null, kind: 'standard', enabled: true, model: null, relay_id: 'r1', runtime_name: 'demo', model_provider: 'claude', messages: 1, input_tokens: 1, output_tokens: 1, cache_read_tokens: null, cache_creation_tokens: null, cost_usd: null, tokens_measured: 1, cost_measured: 0 }] })
    const week = deferred<unknown>(), month = deferred<unknown>()
    const waiting = [week, month]
    fakeApi({ 'GET /api/admin/relay-servers/bot-usage': () => waiting.shift()!.promise })
    await open(RuntimeBotsDialog, { visible: true, relayIds: ['r1'], title: 'demo' })
    const choose = (index: number) => press(document.querySelectorAll<HTMLElement>('.el-radio-button__original-radio')[index]!)
    const dialog = () => test('runtime-bots-dialog').textContent
    await choose(2)
    week.resolve(usage('late-week')); await flushPromises()
    expect(dialog()).not.toContain('late-week')
    // 旧请求回来不算加载完，否则空表会被当成没有用量。
    expect(find('.el-loading-mask').style.display).toBe('')
    month.resolve(usage('this-month')); await flushPromises()
    expect(dialog()).toContain('this-month')
    wrapper.unmount()

    const slow = deferred<unknown>()
    const answers = [slow.promise, Promise.resolve(usage('this-month'))]
    fakeApi({ 'GET /api/admin/relay-servers/bot-usage': () => answers.shift()! })
    await open(RuntimeBotsDialog, { visible: true, relayIds: ['r1'], title: 'demo' })
    await choose(2)
    slow.resolve(new Refused(500, '旧请求超时')); await flushPromises()
    expect(dialog()).toContain('this-month')
    expect(dialog()).not.toContain('旧请求超时')
  })

  it('keeps the plan computed last when an earlier one comes back late', async () => {
    const slow = deferred<unknown>()
    const answers = [slow.promise, Promise.resolve(planOf('new-plan'))]
    fakeApi({ 'GET /api/admin/runtime-rebalance': () => answers.shift()! })
    await open(RuntimeRebalanceDialog, { visible: true })
    await wrapper.setProps({ visible: false })
    await wrapper.setProps({ visible: true }); await flushPromises()
    slow.resolve(planOf('old-plan')); await flushPromises()
    expect(test('rebalance-items').textContent).toContain('new-plan')
    expect(test('rebalance-items').textContent).not.toContain('old-plan')
  })

  it('is not disturbed by an earlier plan that failed late', async () => {
    const slow = deferred<unknown>(), next = deferred<unknown>()
    const answers = [slow.promise, next.promise]
    fakeApi({ 'GET /api/admin/runtime-rebalance': () => answers.shift()! })
    await open(RuntimeRebalanceDialog, { visible: true })
    await wrapper.setProps({ visible: false })
    await wrapper.setProps({ visible: true }); await flushPromises()
    slow.resolve(new Refused(500, '旧请求超时')); await flushPromises()
    const page = () => document.body.textContent
    expect(page()).not.toContain('旧请求超时')
    // 新方案还没算完，不能先显示成加载完。
    expect(find('.el-loading-mask').style.display).toBe('')
    next.resolve(planOf('new-plan')); await flushPromises()
    expect(test('rebalance-items').textContent).toContain('new-plan')
  })
})
