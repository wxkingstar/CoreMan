// 列表连着换页签、筛选、翻页时，先发出、后返回的旧结果不能盖掉最后一次选的内容。
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { createPinia, setActivePinia } from 'pinia'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { createMemoryHistory, createRouter } from 'vue-router'
import { bots, users } from '@/api/admin'
import { cron } from '@/api/cron'
import { groupObserve } from '@/api/groupObserve'
import { credentials, systems } from '@/api/infrastructure'
import { skills } from '@/api/skills'
import * as skillsApi from '@/api/skills'
import { workTasks } from '@/api/workTasks'
import BotGroupObserve from '@/components/BotGroupObserve.vue'
import UserPicker from '@/components/UserPicker.vue'
import CronHistoryDrawer from '@/components/cron/CronHistoryDrawer.vue'
import { i18n } from '@/i18n'
import { useAuthStore } from '@/stores/auth'
import CredentialsView from '@/views/CredentialsView.vue'
import CronView from '@/views/CronView.vue'
import SkillApprovalsView from '@/views/SkillApprovalsView.vue'
import SystemsView from '@/views/SystemsView.vue'
import WorkTasksView from '@/views/WorkTasksView.vue'

vi.mock('@/api/skills', async original => ({ ...await original<typeof import('@/api/skills')>(), allSkills: vi.fn(async () => []) }))
vi.mock('@/views/SystemBatchesPanel.vue', () => ({ default: { template: '<div />' } }))
vi.mock('@/views/SystemAccessRequestsPanel.vue', () => ({ default: { template: '<div />' } }))

function deferred() {
  let resolve!: (value: unknown) => void
  const promise = new Promise(r => { resolve = r })
  return { promise: promise as never, resolve }
}
const pageOf = (...items: unknown[]) => ({ items, total: 200, page: 1, per_page: 50 }) as never
const table = (w: VueWrapper) => w.findAll('.el-table__row').map(r => r.text()).join('\n')
/** 点到第几页：同时触发页码变化和重新加载，和用户点分页一样。 */
async function turn(w: VueWrapper, page: number) {
  await w.findAll('.el-pager li.number').find(li => li.text() === String(page))!.trigger('click')
  await flushPromises()
}

let wrapper: VueWrapper
async function show(component: Parameters<typeof mount>[0], props: Record<string, unknown> = {}, path = '/') {
  const router = createRouter({ history: createMemoryHistory(), routes: [
    { path: '/', component: { template: '<div />' } },
    { path: '/work-tasks', name: 'work-tasks', component: { template: '<div />' } },
    { path: '/work-tasks/:code', name: 'work-task', component: { template: '<div />' } },
  ] })
  await router.push(path)
  wrapper = mount(component, { props, global: { plugins: [ElementPlus, i18n, router] }, attachTo: document.body }) as VueWrapper
  await flushPromises()
  return wrapper
}

beforeEach(() => {
  setActivePinia(createPinia())
  useAuthStore().user = { id: 'me', login_name: 'x', display_name: 'X', role: 'platform_admin', locale: 'zh', email: null, avatar_url: null, source: 'sync', team_id: null }
  vi.spyOn(bots, 'list').mockResolvedValue(pageOf())
  vi.spyOn(systems, 'providers').mockResolvedValue([])
  vi.spyOn(credentials, 'keys').mockResolvedValue([])
  vi.spyOn(credentials, 'silentWriteOptions').mockResolvedValue([])
})
afterEach(() => { wrapper.unmount(); document.body.innerHTML = ''; vi.restoreAllMocks(); vi.mocked(skillsApi.allSkills).mockResolvedValue([]) })

const system = (key: string, extra: object = {}) => ({ key, name: key, description: '', base_url: '', openapi_url: '', enabled: true, sort_order: 0, default_for_all_bots: false, allowed_bot_ids: null, version: 1, ...extra })

it('业务系统：切到「测试」后只列测试系统', async () => {
  const slow = deferred()
  vi.spyOn(systems, 'list').mockImplementation(async (_page, env) => (env === 'test' ? pageOf(system('sys-test')) : slow.promise))
  const w = await show(SystemsView)
  await w.findAll('[data-test="environment-tabs"] .el-tabs__item').find(x => x.text() === i18n.global.t('infra.environments.test'))!.trigger('click')
  await flushPromises()
  slow.resolve(pageOf(system('sys-production')))
  await flushPromises()
  expect(table(w)).toContain('sys-test')
  expect(table(w)).not.toContain('sys-production')
})

it('业务系统：编辑乙时不显示甲迟到的操作目录', async () => {
  const slow = deferred()
  const catalog = (n: number) => ({ status: 'ok', error: null, module_count: 1, operation_count: n, hidden_count: 0, fetched_at: null, spec_bytes: null, lint: [], lint_errors: 0, lint_warnings: 0 })
  vi.spyOn(systems, 'list').mockResolvedValue(pageOf(system('one', { openapi_url: 'https://one.example' }), system('two', { openapi_url: 'https://two.example' })))
  vi.spyOn(systems, 'catalog').mockImplementation(async key => (key === 'one' ? slow.promise : catalog(222) as never))
  const w = await show(SystemsView)
  const edits = w.findAll('.el-table__row button').filter(b => b.text() === i18n.global.t('common.edit'))
  await edits[0].trigger('click'); await flushPromises()
  await edits[1].trigger('click'); await flushPromises()
  slow.resolve(catalog(111)); await flushPromises()
  expect(document.querySelector('[data-test="catalog-summary"]')!.textContent).toContain('222')
})

const client = (name: string, extra: object = {}) => ({ app_key: name, name, scopes: ['tasks', 'work_tasks'], bot_ids: [], silent_writes: [], task_creator_ids: [], enabled: true, version: 1, ...extra })

it('调用方：连着翻页只认最后一页', async () => {
  const slow = deferred()
  vi.spyOn(credentials, 'clients').mockImplementation(async page => (page === 2 ? slow.promise : pageOf(client(`client-p${page}`))))
  const w = await show(CredentialsView)
  // 加载中分页会收起来，靠地址栏前进后退仍能连着换页，这里直接改页码。
  const vm = w.vm as unknown as { page: number; load: () => Promise<void> }
  vm.page = 2; void vm.load()
  vm.page = 3; void vm.load()
  await flushPromises()
  slow.resolve(pageOf(client('client-p2'))); await flushPromises()
  expect(table(w)).toContain('client-p3')
})

it('调用方：打开乙的承接群时不列出甲迟到的群', async () => {
  const slow = deferred()
  const route = (id: string) => ({ id, bot_id: 'b1', chat_id: `chat-${id}`, chat_name: `群-${id}`, service_user_id: 'u1', service_user_name: '服务号' })
  vi.spyOn(credentials, 'clients').mockResolvedValue(pageOf(client('one'), client('two')))
  vi.spyOn(credentials, 'groupRouteOptions').mockResolvedValue({ bot_chats: [], alert_sources: [], service_users: [] })
  vi.spyOn(credentials, 'groupRoutes').mockImplementation(async key => (key === 'one' ? slow.promise : [route('two')] as never))
  const w = await show(CredentialsView)
  const open = w.findAll('[data-test="client-groups"]')
  await open[0].trigger('click'); await flushPromises()
  await open[1].trigger('click'); await flushPromises()
  slow.resolve([route('one')]); await flushPromises()
  expect(document.body.textContent).toContain('群-two')
  expect(document.body.textContent).not.toContain('群-one')
})

it('调用方：编辑乙时不带出甲迟到的任务创建人', async () => {
  const slow = deferred()
  vi.spyOn(credentials, 'clients').mockResolvedValue(pageOf(client('one', { task_creator_ids: ['u1'] }), client('two', { task_creator_ids: ['u2'] })))
  vi.spyOn(users, 'get').mockImplementation(async id => (id === 'u1' ? slow.promise : { id, display_name: '乙的人', login_name: 'two' } as never))
  const w = await show(CredentialsView)
  const edits = w.findAll('.el-table__row button').filter(b => b.text() === i18n.global.t('common.edit'))
  await edits[0].trigger('click'); await flushPromises()
  await edits[1].trigger('click'); await flushPromises()
  slow.resolve({ id: 'u1', display_name: '甲的人', login_name: 'one' }); await flushPromises()
  expect((w.getComponent(UserPicker).props('initial') as { display_name: string }[]).map(u => u.display_name)).toEqual(['乙的人'])
})

const job = (name: string) => ({ id: name, bot_id: 'b1', name, cron_expression: '0 9 * * *', timezone: 'Asia/Shanghai', prompt: 'p', enabled: true, target_users: [], target_chats: [], notify_emails: [], version: 1, can_edit: true })

it('定时任务：连着翻页只认最后一页', async () => {
  const slow = deferred()
  vi.spyOn(cron, 'list').mockImplementation(async page => (page === 2 ? slow.promise : pageOf(job(`job-p${page}`))))
  const w = await show(CronView)
  await turn(w, 2); await turn(w, 3)
  slow.resolve(pageOf(job('job-p2'))); await flushPromises()
  expect(table(w)).toContain('job-p3')
})

it('技能审批：连着翻页只认最后一页', async () => {
  const slow = deferred()
  const row = (name: string) => ({ id: name, skill_id: name, skill_name: name, bot_name: name, status: 'pending', requested_databases: [], requested_security_prompt: '' })
  vi.spyOn(skills, 'approvals').mockImplementation(async page => (page === 2 ? slow.promise : pageOf(row(`skill-p${page}`))))
  const w = await show(SkillApprovalsView)
  await turn(w, 2); await turn(w, 3)
  slow.resolve(pageOf(row('skill-p2'))); await flushPromises()
  expect(table(w)).toContain('skill-p3')
})

const run = (id: number, prompt: string) => ({ id, task_id: id, status: 'success', prompt, reply: prompt, error_message: null, precheck_meta: null, delivery: {}, deliveries: [], started_at: '2026-12-01T01:00:00Z', finished_at: null, trigger_kind: 'scheduled', input_tokens: null, output_tokens: null })

it('执行记录：只显示最后打开的那个任务的', async () => {
  const slow = deferred()
  vi.spyOn(cron, 'runs').mockReturnValueOnce(slow.promise).mockResolvedValueOnce({ items: [run(2, '周报内容')], total: 1 } as never)
  const w = await show(CronHistoryDrawer)
  const drawer = w.vm as unknown as { open: (row: unknown) => void }
  drawer.open({ id: 'j1', name: '日报' })
  drawer.open({ id: 'j2', name: '周报' })
  await flushPromises()
  slow.resolve({ items: [run(1, '日报内容')], total: 1 }); await flushPromises()
  await w.get('.el-table__expand-icon').trigger('click')
  expect(w.get('.el-drawer__title').text()).toContain('周报')
  expect(w.get('.run-detail').text()).toContain('周报内容')
})

const task = (id: number) => ({
  id, code: `T-${id}`, title: `任务 ${id}`, summary: '', status: 'todo', source: 'web', mirror: false, platform: null, chat_id: null,
  requester: null, principal: null, assignee: null, reviewer: null, dispatcher: null, priority: 'normal', due_at: null, start_mode: 'manual',
  needs_drive: false, now: '', ask: null, can_manage: true, related_codes: [], artifacts: [], created_at: '2026-12-01T00:00:00Z', updated_at: '2026-12-01T00:00:00Z', closed_at: null,
})
const tasks = (...items: unknown[]) => ({ items, counts: {}, needs_me: 0 }) as never

it('任务列表：换栏目后只列最后选的那一栏', async () => {
  const slow = deferred()
  vi.spyOn(workTasks, 'list').mockImplementation(async params => (params?.view === 'created' ? slow.promise : tasks(task(2))))
  const w = await show(WorkTasksView, {}, '/work-tasks?view=created')
  await w.findAll('[data-test="work-task-views"] input')[3].setValue(true)
  await flushPromises()
  slow.resolve(tasks(task(1))); await flushPromises()
  expect(w.get('[data-test="tasks-main"]').text()).toContain('T-2')
  expect(w.get('[data-test="tasks-main"]').text()).not.toContain('T-1')
})

const decision = (id: number, text: string) => ({ id, chat_id: 'c', outcome: 'interject', would_speak: true, probability: 1, messages: [{ sender: 'a', sender_kind: 'human', text }], review: null, created_at: '2026-01-02T00:00:00Z' })

it('旁听记录：连点「加载更多」只取一次，行不重复', async () => {
  const rows = (from: number, n: number) => Array.from({ length: n }, (_, i) => decision(from - i, `消息 ${from - i}`))
  const next = deferred()
  const list = vi.spyOn(groupObserve, 'decisions').mockImplementation(async (_bot, query) => (query?.before_id ? next.promise : { items: rows(1000, 50), chats: [] } as never))
  const w = await show(BotGroupObserve, { botId: 'b1', mode: 'on' })
  const more = w.get('.observe-more')
  await more.trigger('click'); await more.trigger('click')
  next.resolve({ items: rows(950, 10), chats: [] }); await flushPromises()
  expect(list.mock.calls.filter(([, q]) => q?.before_id)).toHaveLength(1)
  expect(w.findAll('.el-table__row')).toHaveLength(60)
})

it('旁听记录：换群后只显示最后选的那个群', async () => {
  const slow = deferred()
  vi.spyOn(groupObserve, 'decisions').mockImplementation(async (_bot, query) => (
    query?.chat_id === 'A' ? slow.promise : { items: query?.chat_id === 'B' ? [decision(2, 'B 群')] : [], chats: [] } as never))
  const w = await show(BotGroupObserve, { botId: 'b1', mode: 'on' })
  const select = w.findComponent({ name: 'ElSelect' })
  select.vm.$emit('update:modelValue', 'A'); await flushPromises()
  select.vm.$emit('update:modelValue', 'B'); await flushPromises()
  slow.resolve({ items: [decision(1, 'A 群')], chats: [] }); await flushPromises()
  expect(w.get('.el-table__row').text()).toContain('B 群')
})
