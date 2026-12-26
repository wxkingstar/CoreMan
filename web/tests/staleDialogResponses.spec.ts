// 弹窗、抽屉换了对象，或搜索词、筛选变了之后，先发出、后返回的旧结果不能显示到新的内容里。
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import ElementPlus, { ElMessage } from 'element-plus'
import { createPinia, setActivePinia } from 'pinia'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { createMemoryHistory, createRouter } from 'vue-router'
import { bots, catalog, chatLogs, platformApps, relays, settings, users } from '@/api/admin'
import { cron } from '@/api/cron'
import { memories } from '@/api/memories'
import { myAssistant } from '@/api/myAssistant'
import { skills } from '@/api/skills'
import BotMemories from '@/components/BotMemories.vue'
import SyncRunsDialog from '@/components/SyncRunsDialog.vue'
import UserPicker from '@/components/UserPicker.vue'
import AssistantNotes from '@/components/assistant/AssistantNotes.vue'
import ChatLogDetailDrawer from '@/components/chatLogs/ChatLogDetailDrawer.vue'
import CronNotificationTestDialog from '@/components/cron/CronNotificationTestDialog.vue'
import McpAuthorizeDialog from '@/components/skills/McpAuthorizeDialog.vue'
import SkillLocalInstallDialog from '@/components/skills/SkillLocalInstallDialog.vue'
import SkillMcpPoolDialog from '@/components/skills/SkillMcpPoolDialog.vue'
import { i18n } from '@/i18n'
import { useAuthStore } from '@/stores/auth'
import BotsView from '@/views/BotsView.vue'
import CatalogPanel from '@/views/CatalogPanel.vue'
import ChatLogsView from '@/views/ChatLogsView.vue'
import CronView from '@/views/CronView.vue'
import SettingsView from '@/views/SettingsView.vue'

vi.mock('@/components/AlertSettings.vue', () => ({ default: { template: '<div />' } }))
vi.mock('@/components/NotificationSettings.vue', () => ({ default: { template: '<div />' } }))
vi.mock('@/components/AssistantPlatformSettings.vue', () => ({ default: { template: '<div />' } }))
vi.mock('@/views/BotForm.vue', () => ({ default: { props: ['bot'], template: '<div data-test="bot-form">{{ bot?.name }}</div>' } }))

function deferred() {
  let resolve!: (value: unknown) => void, reject!: (error: Error) => void
  const promise = new Promise((a, b) => { resolve = a; reject = b })
  return { promise: promise as never, resolve, reject }
}
const pageOf = (...items: unknown[]) => ({ items, total: items.length, page: 1, per_page: 50 }) as never

let wrapper: VueWrapper
async function show(component: Parameters<typeof mount>[0], props: Record<string, unknown> = {}, stubs: Record<string, boolean> = {}) {
  const page = { template: '<div />' }
  const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/', component: page }, { path: '/bots/:id', name: 'bot-detail', component: page }] })
  await router.push('/')
  wrapper = mount(component, { props, global: { plugins: [ElementPlus, i18n, router], stubs }, attachTo: document.body }) as VueWrapper
  await flushPromises()
  return wrapper
}
const vm = <T>() => wrapper.vm as unknown as T
type Dialog = { open: (row: unknown) => Promise<void> }
const el = <T extends HTMLElement>(test: string) => document.querySelector<T>(`[data-test="${test}"]`)

let toast: ReturnType<typeof vi.spyOn>
beforeEach(() => {
  setActivePinia(createPinia())
  useAuthStore().user = { id: 'me', login_name: 'x', display_name: 'X', role: 'platform_admin', locale: 'zh', email: null, avatar_url: null, source: 'sync', team_id: null }
  toast = vi.spyOn(ElMessage, 'error').mockReturnValue({ close: () => {} })
})
afterEach(() => { wrapper.unmount(); document.body.innerHTML = ''; vi.restoreAllMocks() })

it('记忆：取消「显示已删除」后不再列出已删除的', async () => {
  const slow = deferred()
  const row = (name: string) => ({ id: name, bot_id: 'b1', file_name: `${name}.md`, version: 1, deleted_at: null, file_mtime: null })
  vi.spyOn(memories, 'list').mockImplementation(async (_bot, deleted) => (deleted ? slow.promise : [row('在用')] as never))
  const w = await show(BotMemories, { botId: 'b1' })
  const toggle = w.findComponent({ name: 'ElSwitch' }).exists() ? w.findComponent({ name: 'ElSwitch' }) : w.findComponent({ name: 'ElCheckbox' })
  toggle.vm.$emit('update:modelValue', true); await flushPromises()
  toggle.vm.$emit('update:modelValue', false); await flushPromises()
  slow.resolve([row('在用'), row('已删')]); await flushPromises()
  expect(w.findAll('.el-table__row')).toHaveLength(1)
})

const skill = (id: string) => ({ id, skill_id: id, name: id, install_type: 'git', enabled: true, selectable_env_groups: {}, data_sources: null, default_data_source: null })
async function closeThenOpen(next: string) {
  wrapper.findComponent({ name: 'ElDialog' }).vm.$emit('update:modelValue', false); await flushPromises()
  void vm<Dialog>().open(skill(next)); await flushPromises()
}

it('技能授权：上一个技能迟到的授权地址不出现在下一个技能里', async () => {
  const a = deferred(), b = deferred()
  vi.spyOn(skills, 'mcpLoginStart').mockReturnValueOnce(a.promise).mockReturnValueOnce(b.promise)
  await show(McpAuthorizeDialog, { botId: 'b1' })
  void vm<Dialog>().open(skill('A')); await flushPromises()
  await closeThenOpen('B')
  a.resolve({ session_id: 'sa', authorization_url: 'https://a.example.com', expires_in: 600 }); await flushPromises()
  expect(el('mcp-open')).toBeNull()
})
it('技能授权：上一个技能迟到的失败不关掉下一个技能的弹窗', async () => {
  const a = deferred(), b = deferred()
  vi.spyOn(skills, 'mcpLoginStart').mockReturnValueOnce(a.promise).mockReturnValueOnce(b.promise)
  const w = await show(McpAuthorizeDialog, { botId: 'b1' })
  void vm<Dialog>().open(skill('A')); await flushPromises()
  await closeThenOpen('B')
  a.reject(new Error('A 超时')); await flushPromises()
  expect(w.findComponent({ name: 'ElDialog' }).props('modelValue')).toBe(true)
})
it('技能授权：上一个技能授权完成时不关掉下一个技能的弹窗', async () => {
  const done = deferred()
  vi.spyOn(skills, 'mcpLoginStart').mockImplementation(async (_bot, id) => ({ session_id: id, authorization_url: `https://${id}.example.com`, expires_in: 600 }) as never)
  vi.spyOn(skills, 'mcpLoginComplete').mockReturnValue(done.promise)
  const w = await show(McpAuthorizeDialog, { botId: 'b1' })
  void vm<Dialog>().open(skill('A')); await flushPromises()
  const state = vm<{ callback: string; complete: () => Promise<void> }>()
  state.callback = 'http://localhost/callback'
  void state.complete(); await flushPromises()
  await closeThenOpen('B')
  done.resolve({}); await flushPromises()
  expect(w.findComponent({ name: 'ElDialog' }).props('modelValue')).toBe(true)
  expect(w.emitted('authorized')).toHaveLength(1)
})
it('本地安装：上一个技能迟到的命令和明文不出现在下一个技能里', async () => {
  const command = deferred(), text = deferred()
  vi.spyOn(skills, 'localInstall').mockReturnValueOnce(command.promise).mockResolvedValueOnce({ command: 'install B', expires_at: '2026-10-15T10:30:00Z' })
  vi.spyOn(skills, 'envExports').mockReturnValueOnce(text.promise)
  const w = await show(SkillLocalInstallDialog)
  void vm<Dialog>().open(skill('A')); await flushPromises()
  await w.get('[data-test="env-export-reveal"]').trigger('click')
  await closeThenOpen('B')
  command.resolve({ command: 'install A', expires_at: '2026-10-15T10:30:00Z' })
  text.resolve({ text: "export KEY='plain-of-A'" }); await flushPromises()
  expect(document.querySelector<HTMLTextAreaElement>('textarea[data-test="local-install-command"]')!.value).toBe('install B')
  expect(document.querySelector('textarea[data-test="env-export-text"]')).toBeNull()
})
const pool = (label: string) => ({ enabled: true, poolable: true, accounts: [{ id: label, label, enabled: true, status: 'active', cooling_until: null, usage_today: 0, limited_today: 0, last_limited_at: null, last_used_at: null, last_error: null, authorized_by: null, authorized_at: '2026-12-11T00:00:00Z' }] }) as never
it('账号池：上一个技能迟到的账号不列在下一个技能里', async () => {
  const a = deferred()
  vi.spyOn(skills, 'mcpPool').mockReturnValueOnce(a.promise).mockResolvedValueOnce(pool('账号乙'))
  await show(SkillMcpPoolDialog)
  void vm<Dialog>().open(skill('A')); await flushPromises()
  await closeThenOpen('B')
  a.resolve(pool('账号甲')); await flushPromises()
  expect(el('mcp-pool-accounts')!.textContent).toContain('账号乙')
})
it('账号池：在上一个技能里改账号，结果迟到时不换掉下一个技能的账号', async () => {
  const saved = deferred()
  vi.spyOn(skills, 'mcpPool').mockResolvedValueOnce(pool('账号甲')).mockResolvedValueOnce(pool('账号乙'))
  vi.spyOn(skills, 'mcpPoolAccount').mockReturnValue(saved.promise)
  await show(SkillMcpPoolDialog)
  void vm<Dialog>().open(skill('A')); await flushPromises()
  void vm<{ setEnabled: (row: unknown, on: boolean) => Promise<void> }>().setEnabled({ id: 'x' }, false)
  await closeThenOpen('B')
  saved.resolve(pool('账号甲')); await flushPromises()
  expect(el('mcp-pool-accounts')!.textContent).toContain('账号乙')
})

it('换新版本：预览期间改过表单，旧方案作废', async () => {
  const slow = deferred()
  vi.spyOn(catalog, 'list').mockResolvedValue([{ provider: 'codex', model: 'codex/old', display_name: null, is_default: true, retired: false, supports_xhigh: false, supports_max: false, sort_order: 1, backend: 'codex' }] as never)
  vi.spyOn(catalog, 'replace').mockReturnValue(slow.promise)
  const w = await show(CatalogPanel)
  await w.get('[data-test="replace-model-codex/old"]').trigger('click'); await flushPromises()
  const type = async (value: string) => {
    const input = document.querySelector<HTMLInputElement>('input[data-test="replace-new"], [data-test="replace-new"] input')!
    input.value = value; input.dispatchEvent(new Event('input')); await flushPromises()
  }
  await type('codex/new-a')
  el('replace-preview')!.click(); await flushPromises()
  await type('codex/new-b')
  slow.resolve({ provider: 'codex', new: 'codex/new-a', old: ['codex/old'], created: true, default_before: null, default_after: null, bots: [], relays: [] }); await flushPromises()
  expect(el('replace-plan')).toBeNull()
  expect(el<HTMLButtonElement>('replace-apply')!.disabled).toBe(true)
})

const syncRun = (id: number) => ({ id, status: 'success', started_at: '2026-09-10T00:00:00Z', finished_at: null, stats: {}, error: `run-${id}`, triggered_by: null })
it('同步记录：取不到时说明原因，不留着上一个应用的记录', async () => {
  vi.spyOn(platformApps, 'runs').mockResolvedValueOnce([syncRun(21)] as never).mockRejectedValueOnce(new Error('网络不通'))
  const w = await show(SyncRunsDialog, { modelValue: true, appId: 'p1' })
  expect(document.body.textContent).toContain('run-21')
  await w.setProps({ modelValue: false }); await w.setProps({ modelValue: true, appId: 'p2' }); await flushPromises()
  expect(document.body.textContent).not.toContain('run-21')
  expect(toast).toHaveBeenCalledWith('网络不通')
})
it('同步记录：上一个应用迟到的记录不盖掉现在这个', async () => {
  const slow = deferred()
  vi.spyOn(platformApps, 'runs').mockReturnValueOnce(slow.promise).mockResolvedValueOnce([syncRun(22)] as never)
  const w = await show(SyncRunsDialog, { modelValue: true, appId: 'p1' })
  await w.setProps({ modelValue: false }); await w.setProps({ modelValue: true, appId: 'p2' }); await flushPromises()
  slow.resolve([syncRun(21)]); await flushPromises()
  expect(document.body.textContent).toContain('run-22')
})

it('对话详情：只显示最后点开的那一条', async () => {
  const slow = deferred()
  const log = (id: number, text: string) => ({ id, tools_used: [], status: 'success', request_at: '2026-09-11T00:00:00Z', message_content: text, response_content: text })
  vi.spyOn(chatLogs, 'get').mockReturnValueOnce(slow.promise).mockResolvedValueOnce(log(2, '第二条') as never)
  await show(ChatLogDetailDrawer)
  void vm<Dialog>().open(1); void vm<Dialog>().open(2); await flushPromises()
  slow.resolve(log(1, '第一条')); await flushPromises()
  expect(el('drawer')!.textContent).toContain('第二条')
})

it('对话统计：改了条件后只显示最后一次的', async () => {
  const slow = deferred()
  const stats = (total: number) => ({ total, by_status: {}, avg_latency_ms: 1, tokens: { input: 0, output: 0, cache_read: 0, cache_creation: 0 }, by_bot: [{ bot_id: 'b', bot_key: 'k', bot_name: `机器人${total}`, total, success: total, error: 0, avg_latency_ms: 1 }] })
  vi.spyOn(chatLogs, 'list').mockResolvedValue(pageOf())
  vi.spyOn(bots, 'list').mockResolvedValue(pageOf())
  vi.spyOn(chatLogs, 'stats').mockReturnValueOnce(slow.promise).mockResolvedValueOnce(stats(222) as never)
  const w = await show(ChatLogsView)
  const page = vm<{ tab: string; onTabChange: (name: string) => void; search: () => void }>()
  page.tab = 'stats'; page.onTabChange('stats'); page.search(); await flushPromises()
  slow.resolve(stats(111)); await flushPromises()
  expect(w.text()).toContain('机器人222')
  expect(w.text()).not.toContain('机器人111')
})

it('测试发送：只显示最后打开的那个任务的投递', async () => {
  const slow = deferred()
  const sent = (error: string) => [{ id: 1, platform: 'wecom', channel: 'webhook', status: 'failed', attempts: 1, error }]
  vi.spyOn(cron, 'notificationTests').mockReturnValueOnce(slow.promise).mockResolvedValueOnce(sent('乙的投递') as never)
  await show(CronNotificationTestDialog)
  const dialog = vm<{ show: (row: unknown, errors: object) => Promise<void> }>()
  void dialog.show({ id: 'a' }, {}); void dialog.show({ id: 'b' }, {}); await flushPromises()
  slow.resolve(sent('甲的投递')); await flushPromises()
  expect(document.querySelector('.el-table__row')!.textContent).toContain('乙的投递')
})

const note = (name: string) => ({ path: name, title: name, summary: '', pinned: false, version: 1, size: 1, updated_by: 'owner', updated_at: '2026-11-12T08:00:00Z', body: `${name}的正文` })
async function notes() {
  const slow = deferred()
  vi.spyOn(myAssistant, 'notes').mockResolvedValue({ items: [note('甲'), note('乙')], locked: false } as never)
  vi.spyOn(myAssistant, 'page').mockImplementation(async path => (path === '甲' ? slow.promise : note(path) as never))
  vi.spyOn(myAssistant, 'pageLinks').mockImplementation(async path => ({ path, linked_from: [], links_to: [], unresolved: [] }) as never)
  await show(AssistantNotes, {}, { AssistantTransfer: true })
  return { slow, page: vm<{ open: (n: unknown) => Promise<void>; edit: (n: unknown) => Promise<void>; editor: { open: boolean; path: string } }>() }
}
it('知识库：只显示最后点开的那一页', async () => {
  const { slow, page } = await notes()
  void page.open(note('甲')); void page.open(note('乙')); await flushPromises()
  slow.resolve(note('甲')); await flushPromises()
  expect(document.querySelector('.el-drawer__body')!.textContent).toContain('乙的正文')
})
it('知识库：正在编辑乙时，迟到的甲不关掉编辑框', async () => {
  const { slow, page } = await notes()
  void page.open(note('甲')); void page.edit(note('乙')); await flushPromises()
  slow.resolve(note('甲')); await flushPromises()
  expect(page.editor).toMatchObject({ open: true, path: '乙' })
})

const bot = (id: string) => ({ id, bot_key: id, platform: 'feishu', name: `员工${id}`, enabled: true, active_tasks: { count: 1, oldest_started_at: '2026-12-01T00:00:00Z' }, permissions: { can_edit: true }, version: 1 })
async function botsPage() {
  vi.spyOn(bots, 'list').mockResolvedValue(pageOf(bot('a'), bot('b')))
  vi.spyOn(bots, 'usedModels').mockResolvedValue([])
  vi.spyOn(relays, 'list').mockResolvedValue(pageOf())
  vi.spyOn(catalog, 'list').mockResolvedValue([])
  await show(BotsView)
  return vm<{ openActive: (row: unknown) => Promise<void>; openEdit: (row: unknown) => Promise<void>; activeRows: { task_id: number }[] }>()
}
it('员工列表：「进行中」弹框只列最后点的那个员工的', async () => {
  const slow = deferred()
  vi.spyOn(bots, 'activeTasks').mockImplementation(async id => (id === 'a' ? slow.promise : [{ task_id: 2, kind: 'chat', started_at: '2026-12-01T00:00:00Z' }] as never))
  const page = await botsPage()
  void page.openActive(bot('a')); void page.openActive(bot('b')); await flushPromises()
  slow.resolve([{ task_id: 1, kind: 'chat', started_at: '2026-12-01T00:00:00Z' }]); await flushPromises()
  expect(page.activeRows.map(r => r.task_id)).toEqual([2])
})
it('员工列表：编辑框打开的是最后点的那个员工', async () => {
  const slow = deferred()
  vi.spyOn(bots, 'get').mockImplementation(async id => (id === 'a' ? slow.promise : bot('b') as never))
  const page = await botsPage()
  void page.openEdit(bot('a')); void page.openEdit(bot('b')); await flushPromises()
  slow.resolve(bot('a')); await flushPromises()
  expect(el('bot-form')!.textContent).toBe('员工b')
})

it('选人：连着改关键词，只列最后一次搜到的', async () => {
  const slow = deferred()
  const user = (id: string) => ({ id, display_name: id, login_name: id })
  vi.spyOn(users, 'list').mockReturnValueOnce(slow.promise).mockResolvedValueOnce(pageOf(user('new')))
  await show(UserPicker, { modelValue: [] })
  const picker = vm<{ search: (k: string) => Promise<void>; options: { id: string }[] }>()
  void picker.search('旧'); void picker.search('新'); await flushPromises()
  slow.resolve(pageOf(user('old'))); await flushPromises()
  expect(picker.options.map(o => o.id)).toEqual(['new'])
})
it('定时任务选员工：连着改关键词，只列最后一次搜到的', async () => {
  const slow = deferred()
  vi.spyOn(cron, 'list').mockResolvedValue(pageOf())
  vi.spyOn(bots, 'list').mockImplementation(async q => (q?.keyword === '旧' ? slow.promise : pageOf(bot('new'))))
  await show(CronView)
  const page = vm<{ searchBots: (k: string) => Promise<void>; botOptions: { id: string }[] }>()
  void page.searchBots('旧'); void page.searchBots('新'); await flushPromises()
  slow.resolve(pageOf(bot('old'))); await flushPromises()
  expect(page.botOptions.map(o => o.id)).toEqual(['new'])
})
it('设置里选通知员工：连着改关键词，只列最后一次搜到的', async () => {
  const slow = deferred()
  vi.spyOn(settings, 'get').mockResolvedValue({ work_task_notifier_bot_id: '' } as never)
  vi.spyOn(catalog, 'list').mockResolvedValue([])
  vi.spyOn(bots, 'list').mockImplementation(async q => (q?.keyword === '旧' ? slow.promise : pageOf(bot('new'))))
  await show(SettingsView)
  const page = vm<{ searchNotifier: (k: string) => Promise<void>; notifierOptions: { id: string }[] }>()
  void page.searchNotifier('旧'); void page.searchNotifier('新'); await flushPromises()
  slow.resolve(pageOf(bot('old'))); await flushPromises()
  expect(page.notifierOptions.map(o => o.id)).toEqual(['new'])
})
