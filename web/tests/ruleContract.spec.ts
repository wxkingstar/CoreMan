import { DOMWrapper, flushPromises, type VueWrapper } from '@vue/test-utils'
import { ElMessage, ElMessageBox } from 'element-plus'
import type { Component } from 'vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { ApiError, setUnauthorizedHandler } from '@/api/client'
import { bots as botsApi } from '@/api/admin'
import { BOARD_GROUPS } from '@/api/myAssistant'
import { workspace } from '@/api/workspace'
import { i18n } from '@/i18n'
import { useAuthStore } from '@/stores/auth'
import { displayZone, setDisplayZone, DISPLAY_ZONES } from '@/utils/displayZone'
import { toForm, validate } from '@/utils/assistantSettings'
import { taskJumpOpen } from '@/utils/taskJump'
import { closeAll, open, Refusal, sentSoFar, serve, type Reply, type Sent } from './pageContract.helpers'

/**
 * 管理台把后端的规则又写了一遍：输入框的上下限、列表页的筛选参数名、每页条数、按错误码决定怎么提示。
 * 这里打开真实页面，与 `tests/fixtures/web_rules.json` 逐项对照；后端一侧由
 * `tests/api/test_web_rule_contract.py` 用真实的校验、接口与应答核对同一份清单。
 */
interface Limit { min?: number; max?: number; max_length?: number; max_items?: number; max_bytes?: number }
interface Rules {
  limits: Record<string, Limit>
  max_per_page: number
  timezones: string[]
  choices: Record<string, string[]>
  requests: Record<string, { path: string; query: Record<string, string> }>
  refusals: Record<string, { status: number; code: number; message: string; errors?: { loc?: string[]; type: string; msg?: string }[] }>
}
const fixture = (name: string) => JSON.parse(readFileSync(resolve(__dirname, `../../tests/fixtures/${name}.json`), 'utf8'))
const rules: Rules = fixture('web_rules')
const labels: { switch_job_ends: string[]; groups: Record<string, { values: string[] }> } = fixture('web_labels')
const t = i18n.global.t
const DEMO = '00000000-0000-0000-0000-000000000001'

const files = import.meta.glob<{ default: Component }>('../src/**/*.vue')
const load = async (name: string) => (await files[`../src/${name}.vue`]()).default
/** `<script setup>` 里的函数与状态：打开对话框、换筛选用，断言只看页面和请求。 */
// eslint-disable-next-line @typescript-eslint/no-explicit-any
const inside = (wrapper: VueWrapper) => wrapper.vm as unknown as Record<string, any>

beforeEach(() => {
  vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} })
  // 只关心输入框和请求：给的数据不全，组件会对缺的字段报类型警告。
  vi.spyOn(console, 'warn').mockImplementation(() => {})
  i18n.global.locale.value = 'zh'
})
afterEach(() => {
  closeAll()
  taskJumpOpen.value = false
  setUnauthorizedHandler(null)
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
  // 任何一次打开页面、弹框，要的条数都不能超过后端给的上限：超过就是 422，整页打不开。
  expect(sentSoFar.splice(0).filter(sent => Number(sent.query.per_page) > rules.max_per_page)).toEqual([])
})

/** 表单里标签为 `label` 的那一项的第 `nth` 个输入框（对话框挂在 body 上）。 */
function field(label: string, nth = 0): HTMLInputElement {
  const item = [...document.querySelectorAll('.el-form-item')].filter(one => one.querySelector(':scope > .el-form-item__label')?.textContent?.trim() === t(label))
  expect(item, label).toHaveLength(1)
  return item[0].querySelectorAll<HTMLInputElement>('input, textarea')[nth]
}
const at = (selector: string) => {
  const found = document.querySelectorAll(selector)
  expect(found.length, selector).toBeGreaterThan(0)
  return (found[0].matches('input, textarea') ? found[0] : found[0].querySelector('input, textarea')) as HTMLInputElement
}
/** 这个输入框自己拦得住的范围。 */
function bounds(input: HTMLInputElement): Limit {
  const number = (name: string) => input.hasAttribute(name) ? { [name === 'maxlength' ? 'max_length' : name]: Number(input.getAttribute(name)) } : {}
  return { ...number('min'), ...number('max'), ...number('maxlength') }
}

const PREFS = {
  timezone: 'UTC', always_on: true, work_start: '09:00', work_end: '18:00', workdays: [1], focus_chats: [], chat_scope: 'all', ignored_chats: [], managed_chats: [],
  digest_times: ['09:00'], quiet_enabled: false, quiet_start: '22:00', quiet_end: '08:00', daily_turn_budget: null, platform_daily_turn_budget: 200,
  limits: { focus_chats: 5, ignored_chats: 200, managed_chats: 200, budget_min: 10 },
} as unknown as Parameters<typeof toForm>[0]
const QUESTION = {
  id: 'a1', kind: 'question', to: null, question: 'Q', why: '', other: true, needs_text: ['other'], mine: true, can_answer: true,
  options: [{ key: 'items', label: 'I' }, { key: 'done', label: 'D' }], items: [{ key: 'q1', question: 'Q1', options: [{ key: 'a', label: 'A' }], recommended: 'a' }],
}
const BY_GROUP = <T>(value: T) => Object.fromEntries(BOARD_GROUPS.map(group => [group, value]))
const NODE = { id: 'n1', name: 'demo', hostname: 'h', username: 'u', ip: null, workspace_root: '/home/demo', team_id: null, visibility: 'all', backends: [], capabilities: {}, online: true, can_manage: true, root_edit_supported: true }

/** 打开每个表单，按清单里的名字读出页面上的范围。 */
const FORMS: Record<string, () => Promise<Record<string, Limit>>> = {
  async 'assistant platform settings'() {
    serve({ '/api/admin/settings': {} })
    await open(await load('components/AssistantPlatformSettings'), '/a', { isPlatformAdmin: true })
    return { 'assistant.node_concurrency': bounds(field('assistant.platform.concurrency')), 'assistant.daily_turn_budget': bounds(field('assistant.platform.budget')) }
  },
  async 'batch alert'() {
    serve({ '/api/admin/batch-alert': { enabled: true, threshold: 1000, timezone: 'UTC', template: '', headers: [] } })
    await open(await load('components/BatchAlertDialog'), '/a', { modelValue: true })
    return { 'batch_alert.threshold': bounds(field('batchAlert.threshold')) }
  },
  async 'bot form'() {
    serve()
    const wrapper = await open(await load('views/BotForm'), '/a', { mode: 'edit', bot: BOT })
    const select = wrapper.get('[data-test="sse_timeout"]').getComponent({ name: 'ElSelect' })
    await select.get('.el-select__wrapper').trigger('click')
    const offered = select.findAllComponents({ name: 'ElOption' }).map(option => option.props('value') as number)
    return { 'bot.turn_seconds': { min: Math.min(...offered), max: Math.max(...offered) } }
  },
  async 'scheduled task'() {
    serve()
    const wrapper = await open(await load('components/cron/CronEditorDialog'), '/a', { botOptions: [] })
    await inside(wrapper).open()
    inside(wrapper).precheckOpen = ['precheck']
    await flushPromises()
    return {
      'cron.name': bounds(field('cron.name')), 'cron.prompt': bounds(field('cron.prompt')), 'cron.system_prompt': bounds(field('cron.systemPrompt')),
      'cron.precheck_script': bounds(at('.el-collapse-item textarea')),
    }
  },
  async 'new work task'() {
    serve()
    await open(await load('components/workTasks/WorkTaskCreateDialog'), '/a', { modelValue: true })
    return { 'task.title': bounds(at('[data-test="create-title"]')), 'task.summary': bounds(field('workTasks.oneLine')), 'task.brief': bounds(field('workTasks.briefInput')) }
  },
  async 'work task question'() {
    serve()
    const wrapper = await open(await load('components/workTasks/WorkTaskAsk'), '/a', { code: 'T-1', ask: QUESTION })
    const note = bounds(at('[data-test="ask-item-q1-note"]'))
    // 回答有三个输入框：逐条作答的补充、「已完成」的结果、选了选项之后写的理由。
    const answers = [bounds(at('[data-test="ask-items-extra"]')), bounds(at('[data-test="ask-result"]'))]
    await wrapper.get('[data-test="ask-option-other"]').trigger('click')
    answers.push(bounds(at('[data-test="ask-text"]')))
    expect(answers).toEqual([answers[0], answers[0], answers[0]])
    return { 'task.item_note': note, 'task.answer': answers[0] }
  },
  async 'announcement'() {
    serve()
    const wrapper = await open(await load('views/AnnouncementsView'))
    inside(wrapper).openCreate()
    await flushPromises()
    return { 'announcement.content': bounds(at('[data-test="form-content"]')) }
  },
  async 'assistant notes'() {
    serve()
    const wrapper = await open(await load('components/assistant/AssistantNotes'))
    inside(wrapper).create()
    await flushPromises()
    return { 'note.path': bounds(field('assistant.notes.path')), 'note.title': bounds(field('assistant.notes.title')), 'note.summary': bounds(field('assistant.notes.summary')) }
  },
  async 'assistant follow-ups'() {
    serve({ '/api/me/assistant/followups': { today: '2026-11-13', total: 0, groups: { decide: [], promised: [], waiting: [], remind: [] } } })
    await open(await load('components/assistant/AssistantFollowups'))
    return { 'followup.title': bounds(at('.followup-title')) }
  },
  async 'follow-up action'() {
    serve()
    const wrapper = await open(await load('components/assistant/FollowupActionDialog'), '/a', { today: '2026-11-13' })
    inside(wrapper).open('supplement', { id: 'F1', title: 'x' })
    await flushPromises()
    return { 'followup.supplement': bounds(at('[data-test="action-text"]')) }
  },
  async 'capability request'() {
    serve({ '/api/me/assistant/board': { today: '2026-11-13', counts: BY_GROUP(0), groups: BY_GROUP([]), approvals: [], approvals_total: 0, gaps: [], bot_id: DEMO } })
    const wrapper = await open(await load('components/assistant/AssistantBoard'))
    const prompt = vi.spyOn(ElMessageBox, 'prompt').mockRejectedValue('cancel')
    await inside(wrapper).request({ id: 'g1' })
    const check = (prompt.mock.calls[0][2] as unknown as { inputValidator: (text: string) => true | string }).inputValidator
    const size = rules.limits['gap.reason'].max_length!
    expect([check(''), check('x'.repeat(size + 1))]).toEqual([t('assistant.board.gap.reasonInvalid'), t('assistant.board.gap.reasonInvalid')])
    return { 'gap.reason': check('x'.repeat(size)) === true ? { max_length: size } : {} }
  },
  async 'credential request'() {
    const field = { key: 'DEMO_PIN', label: 'PIN', secret: true, placeholder: '' }
    serve({ '/api/me/credential-requests/undefined': { id: 'r1', bot_name: 'demo', platform: 'wecom', purpose: 'x', fields: [field], save: true, status: 'open', expires_at: '2026-10-03T02:00:00Z', security_note: '' } })
    await open(await load('views/CredentialRequestView'))
    return { 'credential.value': bounds(at('[data-test="field-DEMO_PIN"]')) }
  },
  async 'knowledge base'() {
    serve({ '/api/admin/knowledge': OVERVIEW, '/api/admin/knowledge/compare': COMPARE })
    await open(await load('views/KnowledgeView'))
    return { 'knowledge.hour': bounds(field('knowledge.settings.hour')), 'knowledge.quota_7d': bounds(field('knowledge.settings.quota7d')), 'knowledge.quota_5h': bounds(field('knowledge.settings.quota5h')) }
  },
  async 'runtime node'() {
    serve({ '/api/admin/runtime-nodes': [NODE] })
    const wrapper = await open(await load('views/RuntimeNodesView'))
    const page = inside(wrapper)
    page.openEdit(NODE)
    page.dialog = true
    await flushPromises()
    // 证书没有长度限制的输入框，超过大小时在下面写明。
    const cert = (size: number) => { const [head, tail] = ['-----BEGIN CERTIFICATE-----', '-----END CERTIFICATE-----']; return head + 'x'.repeat(size - head.length - tail.length) + tail }
    const size = rules.limits['node.ca_pem'].max_bytes!
    const problem = (text: string) => { page.form.options.ca_pem = text; return page.caPemError as string }
    expect(problem(cert(size + 1))).toBe(t('runtimeNodes.caPemTooLarge'))
    return {
      'node.name': bounds(at('[data-test="runtime-name"]')), 'node.workspace_root': bounds(at('[data-test="runtime-root"]')),
      'node.max_concurrent': bounds(field('runtimeNodes.concurrency')), 'node.ca_pem': problem(cert(size)) === '' ? { max_bytes: size } : {},
    }
  },
  async 'access token'() {
    serve()
    const wrapper = await open(await load('views/MyApiTokensView'))
    await inside(wrapper).openCreate()
    await flushPromises()
    return { 'token.name': bounds(at('[data-test="token-name"]')), 'token.days': bounds(field('apiAccess.tokens.days')) }
  },
  async 'platform settings'() {
    serve({ '/api/admin/settings': {}, '/api/admin/alert-settings': { channels: [] } })
    await open(await load('views/SettingsView'))
    const observe = (nth: number) => bounds(document.querySelectorAll<HTMLInputElement>('[data-test="group-observe-settings"] input')[nth])
    const prompts = [...document.querySelectorAll<HTMLTextAreaElement>('[data-test^="prompt-"] textarea')].map(input => bounds(input as never))
    expect(prompts.length).toBeGreaterThan(1)
    expect(prompts).toEqual(prompts.map(() => prompts[0]))
    return {
      'settings.session_ttl_hours': bounds(at('[data-test="session-ttl"]')), 'settings.max_concurrent_tasks': bounds(at('[data-test="max-concurrent"]')),
      'settings.fast_lane_slots': bounds(at('[data-test="fast-lane-slots"]')), 'settings.busy_confirm_minutes': bounds(field('settings.busyConfirmMinutes')),
      'settings.group_observe_threshold': observe(0), 'settings.group_observe_quiet_seconds': observe(1),
      'settings.group_observe_max_wait_seconds': observe(2), 'settings.group_observe_bot_streak_limit': observe(3), 'settings.prompt': prompts[0],
    }
  },
  async 'business system'() {
    serve()
    const wrapper = await open(await load('views/SystemsView'))
    await inside(wrapper).edit(null)
    inside(wrapper).form.token_delivery = 'proxy'
    await flushPromises()
    return Object.fromEntries(['batch_write_max', 'batch_destructive_max', 'proxy_calls_per_turn', 'batch_interval_ms'].map(name => [`system.${name}`, bounds(at(`[data-test="limit-${name}"]`))]))
  },
  async 'assistant digest times'() {
    const count = rules.limits['assistant.digest_times'].max_items!
    const problem = (n: number) => validate({ ...toForm(PREFS), digest_times: Array.from({ length: n }, (_, hour) => `${String(hour).padStart(2, '0')}:00`).join(', ') }, PREFS).digest_times
    expect(problem(count + 1)).toBe('digestTimes')
    return { 'assistant.digest_times': problem(count) === undefined ? { max_items: count } : {} }
  },
}
const OVERVIEW = {
  enabled: true, bot_key: 'lead', bot_problem: null, schedule: { hour: 2, timezone: 'UTC' }, quota: { seven_day: 95, five_hour: 80 }, review: 'daily', sensitive_keywords: [],
  cold_start: false, purge_pending: false, items: {}, last_run: null, candidates: [{ bot_key: 'lead', name: 'demo-bot' }],
  platform: { source: 'workspace', switched_at: null, shadow: false, waiting: 0 }, readers: { mode: 'off', bot_keys: [], topics: [], members_can_browse: false }, reader_candidates: [],
}
const SIZE = { pages: 0, current: 0, unconfirmed: 0, chars: 0 }
const COMPARE = { live: SIZE, shadow: SIZE, only_live: [], only_shadow: [], waiting: 0, runs: [] }
const BOT = {
  id: DEMO, bot_key: 'demo', platform: 'wecom', name: 'demo-bot', description: '', avatar_url: null, enabled: true, team_id: null, team_name: null, created_by: 'me', created_by_name: 'U',
  relay_server_id: 'r1', relay_name: 'n', relay_url: null, model: 'demo-model', backend: 'claude', working_dir: '/home/demo/demo', workspace_state: 'ready', workspace_error: null,
  verbosity_level: 1, effort_level: null, sse_timeout_seconds: 3600, welcome_message: null, rich_cards: true, dev_mode: false, notify_webhook_url: null,
  group_observe: 'off', group_observe_scope: '', group_role: 'member', unprompted_system_tokens: false, auto_switch: 'on', group_observe_ready: false, member_count: 0, allowed_user_count: 0,
  permissions: { role: 'creator', can_view_sensitive: true, can_view_env_full: false, can_edit: true, can_switch_relay: true, can_toggle: true, can_delete: true, can_manage_members: true, can_reassign_team: true },
  version: 1, created_at: '', updated_at: '', system_prompt: 'x', credentials: { bot_id: 'b', secret: '••••' }, env_vars: {},
}

describe('limits on the forms match the backend', () => {
  const seen = new Set<string>()
  it.each(Object.keys(FORMS))('%s', async (form) => {
    const shown = await FORMS[form]()
    for (const name of Object.keys(shown)) seen.add(name)
    const { ...expected } = Object.fromEntries(Object.keys(shown).map((name) => {
      const { min, max, max_length, max_items, max_bytes } = rules.limits[name]
      return [name, JSON.parse(JSON.stringify({ min, max, max_length, max_items, max_bytes }))]
    }))
    expect(shown).toEqual(expected)
  })
  it('covers every limit in the list', () => expect([...seen].sort()).toEqual(Object.keys(rules.limits).sort()))
})

/** 地址栏带着筛选条件打开列表页：刷新、分享链接时就是这样。 */
const byAddress = (component: string, extra: Record<string, string> = {}) => async (query: Record<string, string>) => {
  await open(await load(component), `/a?${new URLSearchParams({ ...query, ...extra })}`)
}
const plain = (component: string, props: Record<string, unknown> = {}) => async () => { await open(await load(component), '/a', props) }
const REPLIES: Record<string, unknown | Reply> = {
  '/api/admin/knowledge': OVERVIEW, '/api/admin/knowledge/compare': COMPARE,
  // 满一页才有「加载更多」。
  '/api/admin/work-tasks': { items: Array.from({ length: 50 }, (_, i) => ({ id: 56 - i, code: `T-${i}`, title: 'x', status: 'review', children: [], assignee: null, creator: null })), counts: {}, needs_me: 0 },
  [rules.requests.observe.path]: { items: Array.from({ length: 50 }, (_, i) => ({ id: 56 - i, outcome: 'spoke', messages: [], chat_id: 'oc_demo', probability: null })), chats: [] },
  '/api/admin/chat-logs/stats': { total: 0, by_status: {}, avg_latency_ms: null, tokens: { input: 0, output: 0, cache_read: 0, cache_creation: 0 }, by_bot: [] },
  '/api/admin/runtime/queue': { queued: { normal: 0, fast: 0 }, claimed: 0, running: 0, outbox_pending: 0, outbox_failed: 0, streams_active: 0 },
}
const PAGES: Record<string, (query: Record<string, string>) => Promise<unknown>> = {
  audit_logs: byAddress('views/AuditLogsView'),
  auto_switch: byAddress('views/AutoSwitchEventsView'),
  bots: byAddress('views/BotsView'),
  chat_logs: byAddress('views/ChatLogsView'),
  async chat_stats(query) {
    const wrapper = await open(await load('views/ChatLogsView'), `/a?${new URLSearchParams(query)}`)
    inside(wrapper).onTabChange('stats')
    await flushPromises()
  },
  cron_jobs: byAddress('views/CronView'),
  async cron_runs() {
    inside(await open(await load('components/cron/CronHistoryDrawer'))).open({ id: DEMO, name: 'x' })
    await flushPromises()
  },
  async knowledge_chats(query) {
    const page = inside(await open(await load('views/KnowledgeView')))
    page.chatFilters.state = query.state
    await page.chats.load()
  },
  async knowledge_items({ source_kind, kind, status, q }) {
    const page = inside(await open(await load('views/KnowledgeView')))
    Object.assign(page.itemFilters, { source_kind, kind, status, q })
    await page.items.load()
  },
  platform_apps: byAddress('views/PlatformAppsView'),
  runtime_tasks: plain('views/RuntimeView'),
  runtime_outbox: plain('views/RuntimeView'),
  statistics: ({ start, end, timezone }) => { setDisplayZone(timezone as never); return byAddress('views/StatisticsView', { range: JSON.stringify([start, end]) })({}) },
  system_access: plain('views/SystemAccessRequestsPanel'),
  async system_access_all(query) {
    const page = inside(await open(await load('views/SystemAccessRequestsPanel')))
    page.status = query.status
    page.switchStatus()
    await flushPromises()
  },
  system_batches: plain('views/SystemBatchesPanel'),
  async system_batch_items(query) {
    const wrapper = await open(await load('views/SystemBatchItemsDrawer'), '/a', { batch: { id: DEMO }, modelValue: false })
    await wrapper.setProps({ modelValue: true })
    await flushPromises()
    inside(wrapper).filter = query.status
    inside(wrapper).reset()
    await flushPromises()
  },
  users: byAddress('views/UsersView'),
  async work_tasks({ view, status, q }) {
    const page = inside(await open(await load('views/WorkTasksView'), `/a?view=${view}&status=${status}&records=1`))
    page.query = q
    await page.load()
  },
  async work_tasks_more({ view, status }) {
    await inside(await open(await load('views/WorkTasksView'), `/a?view=${view}&status=${status}&records=1`)).load(true)
  },
  skills: plain('views/SkillsView'),
  skill_approvals: byAddress('views/SkillApprovalsView'),
  relays: plain('views/SwitchRelayDialog', { bot: BOT, visible: true }),
  bot_options: plain('views/AutoSwitchEventsView'),
  async observe(query) {
    const page = inside(await open(await load('components/BotGroupObserve'), '/a', { botId: DEMO, mode: 'on' }))
    page.chatId = query.chat_id
    await flushPromises()
    await page.load(true)
  },
  workspace_list: ({ path }) => workspace.list(DEMO, path),
  workspace_read: ({ path, offset }) => workspace.read(DEMO, path, Number(offset)),
}

describe('list pages send the filters the backend knows', () => {
  it('drives every request in the list', () => expect(Object.keys(PAGES).sort()).toEqual(Object.keys(rules.requests).sort()))

  it.each(Object.keys(PAGES))('%s', async (name) => {
    const { path, query } = rules.requests[name]
    const zone = displayZone.value
    const log = serve(REPLIES)
    try {
      await PAGES[name](query)
      await flushPromises()
      expect(log.filter(sent => sent.path === path).map(sent => sent.query)).toContainEqual(query)
    } finally { setDisplayZone(zone) }
  })

  // 运行监控之外，首页也列进行中的任务；新建表单与换运行时的弹框一样只要启用的运行时。
  it('the bot form asks for the same runtimes', async () => {
    const log = serve()
    await open(await load('views/BotForm'), '/a', { mode: 'create' })
    expect(log).toContainEqual(expect.objectContaining(rules.requests.relays))
  })
  it('only offers time zones the statistics accept', () => expect([...DISPLAY_ZONES].sort()).toEqual(rules.timezones))
})

/** 一组选项（下拉、单选、多选）里能选的全部取值；`where` 是表单项的文字（或一个 data-test），加 `#序号` 取同名的第几处。 */
function offered(wrapper: VueWrapper, place: string): string[] {
  const [where, nth] = place.split('#')
  const all = (...names: string[]) => names.flatMap(name => wrapper.findAllComponents({ name }))
  const spots = [
    ...all('ElFormItem').filter(one => one.props('label') === t(where)),
    ...all('ElSelect', 'ElRadioGroup').filter(one => one.attributes('data-test') === where),
  ].map(spot => [
    ...['ElOption', 'ElRadio', 'ElRadioButton'].flatMap(name => spot.findAllComponents({ name })).map(one => String(one.props('value'))),
    ...spot.findAllComponents({ name: 'ElCheckbox' }).map(one => String(one.props('label'))),
  ]).filter(values => values.length)
  if (nth === undefined) expect(spots, where).toHaveLength(1)
  return (spots[Number(nth ?? 0)] ?? []).sort()
}

const page = (name: string, props: Record<string, unknown> = {}, at = '/a') => async () => open(await load(name), at, props)
const dialog = (name: string, show: (vm: ReturnType<typeof inside>) => unknown, props: Record<string, unknown> = {}) => async () => {
  const wrapper = await open(await load(name), '/a', props)
  await show(inside(wrapper))
  await flushPromises()
  return wrapper
}
/**
 * 页面自己写死的选项：位置 → 清单里的哪一组（`web_labels.json` 的组名，或 `web_rules.json` 的 choices）。
 * 少写一个就选不到，写错一个就筛出空列表，后端都不报错。
 */
const CHOICES: Record<string, [() => Promise<VueWrapper>, Record<string, string>]> = {
  'bot list': [page('views/BotsView'), { 'bots.platform': 'bot.platform', 'bots.provider': 'bot.backend' }],
  'chat logs': [page('views/ChatLogsView'), { 'chatLogs.status': 'chat_log.status', 'chatLogs.chatType': 'chat_log.type' }],
  'automatic switches': [page('views/AutoSwitchEventsView'), { 'autoSwitch.outcome': 'switch.outcome', 'autoSwitch.trigger': 'switch.trigger' }],
  'platform apps': [page('views/PlatformAppsView'), { 'apps.platform': 'bot.platform' }],
  'platform app form': [dialog('components/platformApps/PlatformAppFormDialog', vm => vm.open(null)), { 'apps.capabilities': 'app.capability' }],
  'users': [page('views/UsersView'), { 'users.role': 'user.role', 'users.status': 'user.status' }],
  'knowledge base': [page('views/KnowledgeView'), {
    'knowledge.items.source': 'kb.item_source', 'knowledge.items.kind': 'kb.item_kind',
    // 群与条目的筛选都叫「状态」，群在前。
    'knowledge.chats.filter#0': 'kb.chat_filter', 'knowledge.items.status#1': 'kb.item_status', 'knowledge.settings.review': 'kb.review',
  }],
  'access requests': [page('views/SystemAccessRequestsPanel'), { 'access-filter': 'system_access.status' }],
  'bot form': [page('views/BotForm', { mode: 'edit', bot: { ...BOT, platform: 'feishu' } }), {
    'bots.autoSwitch': 'switch.bot_setting', 'groupObserve.mode': 'bot.group_observe', 'bots.verbosity': 'bot.verbosity', 'bots.effort': 'bot.effort_level',
  }],
  'platform settings': [page('views/SettingsView'), { 'settings.autoSwitchMode': 'switch.mode', 'settings.defaultVerbosity': 'bot.verbosity', 'settings.defaultEffort': 'bot.effort_level' }],
  'new task': [page('components/workTasks/WorkTaskCreateDialog', { modelValue: true }), { 'workTasks.priority': 'task.priority' }],
  'announcement': [dialog('views/AnnouncementsView', vm => vm.openCreate()), { 'announcements.scope': 'announcement.scope' }],
  'repository gate': [dialog('views/RepoGatesView', vm => vm.openCreate()), { 'repoGates.kind': 'repo_gate.kind' }],
  'business system': [dialog('views/SystemsView', vm => vm.edit(null)), { 'system-environment': 'system.environment' }],
  'closing a follow-up': [dialog('components/assistant/FollowupActionDialog', vm => vm.open('close', { id: 'F1', title: 'x' }), { today: '2026-11-13' }), { 'close-reasons': 'assistant.close_reason' }],
  'assistant settings': [page('components/assistant/AssistantSettings', { name: 'demo', runtime: null }), { 'assistant.settings.messageRange': 'assistant.message_range' }],
}

describe('pages offer exactly the values the backend knows', () => {
  const wanted = (name: string) => [...(rules.choices[name] ?? labels.groups[name].values)].sort()

  it.each(Object.keys(CHOICES))('%s', async (name) => {
    serve({
      ...REPLIES, '/api/admin/settings': {}, '/api/admin/alert-settings': { channels: [] },
      '/api/me/assistant/settings': { ...PREFS, authorization: { message_range: 'all', status: 'connected', enforced: null } },
    })
    const [show, places] = CHOICES[name]
    const wrapper = await show()
    expect(Object.fromEntries(Object.keys(places).map(where => [where, offered(wrapper, where)])))
      .toEqual(Object.fromEntries(Object.entries(places).map(([where, group]) => [where, wanted(group)])))
  })

  it('bot scopes, with the team one only for members of a team', async () => {
    serve()
    const wrapper = await open(await load('views/BotsView'))
    const scopes = () => wrapper.findAll('[data-test^="scope-"]').map(one => one.attributes('data-test')!.replace('scope-', '')).sort()
    expect(scopes()).toEqual(wanted('bots.scope').filter(scope => scope !== 'team'))
    useAuthStore().user!.team_id = DEMO
    await flushPromises()
    expect(scopes()).toEqual(wanted('bots.scope'))
  })

  it('task views and statuses', async () => {
    serve(REPLIES)
    const wrapper = await open(await load('views/WorkTasksView'), '/a?view=all')
    // 统计是页面自己的一栏，走另外的接口。
    expect(offered(wrapper, 'work-task-views')).toEqual([...wanted('work_tasks.view'), 'stats'].sort())
    const statuses = wrapper.getComponent({ name: 'ElSelect' }).findAllComponents({ name: 'ElOption' }).map(one => one.props('value') as string)
    expect(statuses.sort()).toEqual(wanted('task.status'))
  })

  const inSelects = (wrapper: VueWrapper) => wrapper.findAllComponents({ name: 'ElSelect' }).map(one => one.findAllComponents({ name: 'ElOption' }).map(option => String(option.props('value'))).sort())

  it('menus of a Feishu bot', async () => {
    serve()
    const menu = { menu_id: 'm1', parent_menu_id: null, name: 'x', kind: 'message', pc_url: null, mobile_url: null, event_key: null, sort: 0 }
    const online = { bot: { menu_enabled: true, menu_display_strategy: 1, menus: [menu] } }
    const wrapper = await open(await load('components/feishuApp/FeishuAppBotConfig'), '/a', { botId: DEMO, overview: { versions: { under_review: null, online }, errors: {} } })
    expect(inSelects(wrapper).slice(0, 2)).toEqual([wanted('feishu_app.menu_strategy'), wanted('feishu_app.menu_kind')])
  })

  it('categories of a follow-up', async () => {
    serve({ '/api/me/assistant/followups': { today: '2026-11-13', total: 0, groups: { decide: [], promised: [], waiting: [], remind: [] } } })
    expect(inSelects(await open(await load('components/assistant/AssistantFollowups')))).toEqual([wanted('assistant.followup_category')])
  })

  it('results of a batch', async () => {
    serve(REPLIES)
    const wrapper = await open(await load('views/SystemBatchItemsDrawer'), '/a', { batch: { id: DEMO }, modelValue: true })
    expect(offered(wrapper, 'batch-items-filter')).toEqual(['', ...wanted('system.batch_filter')].sort())
  })
})

describe('page size', () => {
  const top = rules.max_per_page
  const asked: number[] = []

  // 请求里带的每页条数由 afterEach 检查；这里再看分页下拉里让人选的。
  it.each(Object.keys(files).filter(file => file.includes('/views/') && !/(LoginView|SetupView)/.test(file)))('%s', async (file) => {
    const log = serve(REPLIES)
    let sizes: number[] = []
    // 有些页面缺数据渲染不出来：只看它已经发出的列表请求。
    try {
      const wrapper = await open((await files[file]()).default, '/a', {}, () => {})
      // 每页条数的下拉要点开才画出来，直接读传给分页组件的可选值。
      sizes = wrapper.findAllComponents({ name: 'ElPagination' }).flatMap(pager => pager.props('pageSizes') as number[])
    } catch { /* 见上 */ }
    asked.push(...sizes, ...log.map(sent => Number(sent.query.per_page ?? 0)))
    expect(sizes.filter(size => size > top)).toEqual([])
  })
  it('some page asks for the largest allowed', () => expect(Math.max(...asked)).toBe(top))
})

type Said = { warning: string[]; error: string[] }
function listen(): Said {
  const said: Said = { warning: [], error: [] }
  for (const kind of ['warning', 'error'] as const) {
    vi.spyOn(ElMessage, kind).mockImplementation(((message: string) => { said[kind].push(message); return { close: () => {} } }) as never)
  }
  return said
}
const refuse = (name: string) => new Refusal(rules.refusals[name])
const said = (name: string) => rules.refusals[name].message
/** 依次给出这些应答，最后一个一直用下去。 */
const inTurn = (...replies: unknown[]): Reply => { const left = [...replies]; return () => left.length > 1 ? left.shift() : left[0] }
const sentTo = (log: Sent[], method: string, path: string) => log.filter(sent => sent.method === method && sent.path === path)

describe('pages act on the errors the backend really sends', () => {
  const BOT_PAGE = `/api/admin/bots/${DEMO}`

  it.each(['version_conflict', 'directory_taken'])('editing a bot: %s', async (name) => {
    const log = serve({ [`PATCH ${BOT_PAGE}`]: refuse(name), [`GET ${BOT_PAGE}`]: { ...BOT, version: 5 } })
    const told = listen()
    const wrapper = await open(await load('views/BotForm'), '/a', { mode: 'edit', bot: BOT })
    await wrapper.get('[data-test="name"] input').setValue('renamed')
    await wrapper.get('[data-test="submit"]').trigger('click')
    await flushPromises()
    // 别人先改过：换上新版本号再存；目录被占用是另一回事，把原话给用户，不叫他刷新。
    const conflict = name === 'version_conflict'
    expect(told).toEqual(conflict ? { warning: [t('common.conflictReloaded')], error: [] } : { warning: [], error: [said(name)] })
    expect(sentTo(log, 'GET', BOT_PAGE)).toHaveLength(conflict ? 1 : 0)
  })

  const SWITCHABLE = {
    '/api/admin/relay-servers': { items: [{ id: 'r2', name: 'n2', runtime_node_id: 'n2', runtime_name: 'n2', model_provider: 'claude', effective_models: ['demo-model'], default_model: 'demo-model', unavailable_reason: null, is_active: true, team_id: null, health_status: 'healthy' }], total: 1, page: 1, per_page: 200 },
    '/api/admin/relay-servers/r2/models': { models: ['demo-model'], default: 'demo-model' },
    [`POST ${BOT_PAGE}/workspace/switch-preview`]: { directory: '/home/demo/x', exists: false, empty: true, owned: false, marked: false, source_online: true, shared: false, memory_snapshot_at: null },
  }
  async function chooseRuntime() {
    const dialog = inside(await open(await load('views/SwitchRelayDialog'), '/a', { bot: BOT, visible: true }))
    await dialog.pick('r2')
    dialog.targetDirectory = '/home/demo/x'
    await dialog.checkTarget()
    await flushPromises()
    return dialog
  }

  it.each(['version_conflict', 'switch_running'])('switching the runtime: %s', async (name) => {
    const log = serve({ ...SWITCHABLE, [`POST ${BOT_PAGE}/switch-relay`]: refuse(name), [`GET ${BOT_PAGE}`]: { ...BOT, version: 5 } })
    const told = listen()
    const dialog = await chooseRuntime()
    await dialog.confirm()
    await flushPromises()
    expect(sentTo(log, 'POST', `${BOT_PAGE}/switch-relay`)).toHaveLength(1)
    const conflict = name === 'version_conflict'
    expect(told).toEqual(conflict ? { warning: [t('common.conflictReloaded')], error: [] } : { warning: [], error: [said(name)] })
    expect(sentTo(log, 'GET', BOT_PAGE)).toHaveLength(conflict ? 1 : 0)
  })

  it.each(labels.switch_job_ends)('a switch that ended as %s stops the dialog from waiting', async (status) => {
    serve({ ...SWITCHABLE, [`POST ${BOT_PAGE}/switch-relay`]: { task_id: 9 }, [`${BOT_PAGE}/switch-jobs/9`]: { task_id: 9, status, phase: null, error: 'why', result: null, bot: null } })
    const told = listen()
    const dialog = await chooseRuntime()
    vi.useFakeTimers()
    try {
      const done = dialog.confirm() as Promise<void>
      await vi.advanceTimersByTimeAsync(1000)
      expect(dialog.saving).toBe(false)
      await done
    } finally { vi.useRealTimers() }
    expect(told.error).toEqual(['why'])
  })

  it.each(['version_conflict', 'app_taken'])('turning a platform app on or off: %s', async (name) => {
    serve({ 'PUT /api/admin/platform-apps/p1': refuse(name) })
    const told = listen()
    const page = inside(await open(await load('views/PlatformAppsView')))
    await page.toggle({ id: 'p1', platform: 'feishu', name: 'x', capabilities: ['login'], extra: {}, enabled: true, version: 1 })
    expect(told).toEqual(name === 'version_conflict' ? { warning: [t('common.conflict')], error: [] } : { warning: [], error: [said(name)] })
  })

  it.each(['note_conflict', 'note_exists'])('saving an assistant note: %s', async (name) => {
    const latest = { path: 'demo', title: 'demo', summary: '', body: 'newer', pinned: false, version: 5, updated_by: 'assistant', updated_at: '2026-11-13T00:00:00Z' }
    serve({ 'PUT /api/me/assistant/notes/page': refuse(name), 'POST /api/me/assistant/notes/read': latest })
    const told = listen()
    const page = inside(await open(await load('components/assistant/AssistantNotes')))
    Object.assign(page.editor, { open: true, isNew: false, path: 'demo', title: 'demo', body: 'mine', version: 1 })
    await page.save()
    const conflict = name === 'note_conflict'
    expect(told).toEqual(conflict ? { warning: [t('assistant.notes.conflict')], error: [] } : { warning: [], error: [said(name)] })
    // 换成助理刚写的那一版；不是版本冲突时用户写的内容留着。
    expect(page.editor).toMatchObject(conflict ? { body: 'newer', version: 5 } : { body: 'mine', version: 1 })
  })

  it('an import whose content changed since the preview is previewed again', async () => {
    const plan = { digest: 'd', create: [{ path: 'a', pinned: false }], overwrite: [], skip: [], followups: { create: 0, skip: [] } }
    const log = serve({ 'POST /api/me/assistant/import': inTurn(plan, refuse('import_changed'), plan) })
    const told = listen()
    const wrapper = await open(await load('components/assistant/AssistantTransfer'))
    await wrapper.get('[data-test="import-open"]').trigger('click')
    inside(wrapper).pick(new File(['zip'], 'notes.zip'))
    await flushPromises()
    await wrapper.get('[data-test="import-preview"]').trigger('click')
    await flushPromises()
    await wrapper.get('[data-test="import-confirm"]').trigger('click')
    await flushPromises()
    expect(told.error).toEqual([said('import_changed')])
    expect(log.map(sent => (sent.body as FormData).get('dry_run'))).toEqual(['true', 'false', 'true'])
  })

  // 自动生成的标识重名时表单认的是这句话：后端换个说法，新建就会直接报错。
  it('a taken identifier gets a suffix in the new bot form', async () => {
    const log = serve({ 'POST /api/admin/bots': inTurn(refuse('bot_key_taken'), { valid: true }) })
    const told = listen()
    const form = inside(await open(await load('views/BotForm'), '/a', { mode: 'create' }))
    form.form.name = 'Weekly'
    await form.onNameInput()
    await form.validateCreate()
    const first = form.autoBotKeyBase as string
    expect(sentTo(log, 'POST', '/api/admin/bots').map(sent => (sent.body as { bot_key: string }).bot_key)).toEqual([first, `${first}-2`])
    expect(told.error).toEqual([])
  })

  it('field errors are shown under the names on the form', async () => {
    const reasons = Object.fromEntries(rules.refusals.bot_invalid.errors!.map(({ loc, msg }) => [loc![1], msg!.replace('Value error, ', '')]))
    serve({ [`PATCH ${BOT_PAGE}`]: refuse('bot_invalid') })
    const told = listen()
    const wrapper = await open(await load('views/BotForm'), '/a', { mode: 'edit', bot: BOT })
    await wrapper.get('[data-test="name"] input').setValue('renamed')
    await wrapper.get('[data-test="submit"]').trigger('click')
    await flushPromises()
    const line = (name: string, label: string) => t('common.fieldError', { field: t(label), detail: reasons[name] })
    expect(told.error).toEqual([[line('name', 'bots.name'), line('sse_timeout_seconds', 'bots.sseTimeout'), line('env_vars', 'bots.envVars')].join(t('common.errorSeparator'))])
    const marked = wrapper.findAll('.el-form-item.is-error').map(item => item.attributes('data-test'))
    expect(marked).toEqual(['name', 'sse_timeout', 'env_vars'])
  })

  it.each(['bot_key_taken', 'directory_taken'])('the setup guide retries once with another identifier: %s', async (name) => {
    const log = serve({
      'POST /api/admin/bots': inTurn(refuse(name), { valid: true }),
      '/api/admin/runtime-nodes': [{ ...NODE, capabilities: { claude: { installed: true, login: 'ready' } } }],
      '/api/admin/relay-servers': { items: [{ id: 'r1', runtime_node_id: 'n1', unavailable_reason: null, effective_models: ['m'] }], total: 1 },
      '/api/admin/relay-servers/r1/models': { models: ['m'], default: 'm' },
      '/api/admin/onboarding': {
        completed_at: null, public_base_url: '', deployment: 'quickstart',
        steps: { runtime: { done: true, nodes: [] }, bot: { done: false, bot: null }, first_message: { done: false, last: null } },
      },
    })
    const told = listen()
    const page = inside(await open(await load('views/SetupView')))
    page.botName = 'Weekly Bot'
    await page.startScan()
    const keys = sentTo(log, 'POST', '/api/admin/bots').map(sent => sent.body as { bot_key: string; working_dir: string })
    expect(keys).toHaveLength(2)
    expect(keys[0].bot_key).toBe('weekly-bot')
    expect(keys[1].bot_key).toMatch(/^weekly-bot-.{4}$/)
    expect(keys[1].working_dir).toBe(`/home/demo/${keys[1].bot_key}`)
    expect(told.error).toEqual([])
  })

  it('jumping to a task that does not exist says which number', async () => {
    serve({ '/api/admin/work-tasks/T-99999': refuse('task_missing') })
    await open(await load('components/TaskJumpDialog'))
    taskJumpOpen.value = true
    await flushPromises()
    const input = new DOMWrapper(document.querySelector<HTMLInputElement>('[data-test="task-jump-input"]')!)
    await input.setValue('99999')
    await input.trigger('keydown', { key: 'Enter' })
    await flushPromises()
    expect(document.querySelector('[data-test="task-jump-hint"]')!.textContent).toContain(t('taskJump.notFound', { code: 'T-99999' }))
  })

  it('a search that is too long is refused with the reason, not shown as an empty list', async () => {
    serve({ '/api/admin/work-tasks': ({ query }: Sent) => query.q ? refuse('task_query_long') : { items: [], counts: {}, needs_me: 0 } })
    const wrapper = await open(await load('views/WorkTasksView'), '/a?view=all')
    inside(wrapper).query = 'x'.repeat(101)
    await inside(wrapper).load()
    await flushPromises()
    expect(wrapper.text()).toContain('String should have at most 100 characters')
  })

  it('an expired session signs the page out', async () => {
    const out = vi.fn()
    setUnauthorizedHandler(out)
    serve({ [BOT_PAGE]: refuse('signed_out') })
    await expect(botsApi.get(DEMO)).rejects.toEqual(expect.objectContaining({ status: 401, message: said('signed_out') }) as ApiError)
    expect(out).toHaveBeenCalledOnce()
  })
})
