import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import ElementPlus, { ElMessage } from 'element-plus'
import { createPinia, setActivePinia } from 'pinia'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { createMemoryHistory, createRouter, type Router } from 'vue-router'
import { bots, users } from '@/api/admin'
import { workTasks, type WorkTaskDetail } from '@/api/workTasks'
import AssigneePicker from '@/components/workTasks/AssigneePicker.vue'
import { i18n } from '@/i18n'
import { useAuthStore } from '@/stores/auth'
import WorkTaskDetailView from '@/views/WorkTaskDetailView.vue'
import WorkTasksView from '@/views/WorkTasksView.vue'

const recalled = vi.hoisted(() => ({ state: null as unknown }))
vi.mock('@/composables/usePageMemory', () => ({
  usePageMemory: () => ({ recall: () => recalled.state, ready: () => {}, markOrigin: () => {} }),
}))

function deferred() {
  let resolve!: (value: unknown) => void
  const promise = new Promise(r => { resolve = r })
  return { promise: promise as never, resolve }
}
const row = (id: number) => ({
  id, code: `T-${id}`, title: `任务 ${id}`, summary: '', status: 'todo', source: 'web', mirror: false, platform: null, chat_id: null,
  requester_name: null, requester: null, principal: null, assignee: null, reviewer: null, dispatcher: null, review_required: false,
  priority: 'normal', due_at: null, start_mode: 'manual', claimed_at: null, needs_drive: false, now: '', ask: null, can_manage: true,
  related_codes: [], artifacts: [], created_at: '2026-12-01T00:00:00Z', updated_at: '2026-12-01T00:00:00Z', closed_at: null,
})
const detail = (id: number, extra: object = {}) => ({
  ...row(id), linked: {}, watching: false, watchers: [], parent: null, children: [], events: [],
  overview: { state: 'running', steps_done: 0, steps_total: 0, asks: [], doing: [], plan: [], done: [], aftercare: [], decisions: [], stalled: null, latest: null },
  agent: { brief: '', digest: '', report: '', waiting_on: null, runs: [], decision: null }, ...extra,
}) as unknown as WorkTaskDetail
const list = (items: unknown[]) => ({ items, counts: {}, needs_me: 0 }) as never

let wrapper: VueWrapper, router: Router
async function open(path: string) {
  router = createRouter({ history: createMemoryHistory(), routes: [
    { path: '/work-tasks', name: 'work-tasks', component: WorkTasksView },
    { path: '/work-tasks/:code', name: 'work-task', component: WorkTaskDetailView },
  ] })
  await router.push(path)
  wrapper = mount({ template: '<router-view />' }, { global: { plugins: [ElementPlus, i18n, router] }, attachTo: document.body }) as VueWrapper
  await flushPromises()
}
const press = async (test: string) => { await wrapper.get(`[data-test="${test}"]`).trigger('click'); await flushPromises() }

beforeEach(() => {
  recalled.state = null
  setActivePinia(createPinia())
  useAuthStore().user = { id: 'me', login_name: 'x', display_name: 'X', role: 'platform_admin', locale: 'zh', email: null, avatar_url: null, source: 'sync', team_id: null }
  vi.spyOn(workTasks, 'writes').mockResolvedValue([])
  vi.spyOn(workTasks, 'attachments').mockResolvedValue([])
  for (const kind of ['success', 'error'] as const) vi.spyOn(ElMessage, kind).mockReturnValue({ close: () => {} })
})
afterEach(() => { wrapper.unmount(); document.body.innerHTML = ''; vi.restoreAllMocks() })

it('选执行人：切到「AI 员工」后，迟到的同事名单不盖上来', async () => {
  const slow = deferred()
  vi.spyOn(users, 'list').mockReturnValue(slow.promise)
  vi.spyOn(bots, 'list').mockResolvedValue({ items: [{ id: 'b1', name: '数据助手' }] } as never)
  wrapper = mount(AssigneePicker, { props: { modelValue: null }, global: { plugins: [ElementPlus, i18n] }, attachTo: document.body }) as VueWrapper
  await wrapper.get('input[type="radio"][value="bot"]').setValue(true); await flushPromises()
  slow.resolve({ items: [{ id: 'u1', display_name: '李雷' }] }); await flushPromises()
  expect(wrapper.findAllComponents({ name: 'ElOption' }).map(o => o.props('value'))).toEqual(['b1'])
})

it('任务页：上一件任务迟到的内容不盖掉现在这件', async () => {
  const slow = deferred()
  vi.spyOn(workTasks, 'get').mockImplementation(async code => (code === 'T-7' ? slow.promise : detail(9)))
  await open('/work-tasks/T-7')
  await router.push('/work-tasks/T-9'); await flushPromises()
  slow.resolve(detail(7)); await flushPromises()
  expect(wrapper.get('h1').text()).toContain('任务 9')
})

it('任务页：上一件任务迟到的评论结果不盖掉现在这件，正在写的留着，取消也落在现在这件上', async () => {
  const slow = deferred()
  vi.spyOn(workTasks, 'get').mockImplementation(async code => detail(Number(code.slice(2))))
  vi.spyOn(workTasks, 'comment').mockReturnValue(slow.promise)
  const cancel = vi.spyOn(workTasks, 'cancel').mockImplementation(async code => detail(Number(code.slice(2))))
  await open('/work-tasks/T-7')
  const box = () => wrapper.get<HTMLTextAreaElement>('textarea[data-test="comment-input"]')
  await box().setValue('给 T-7 的话')
  await press('comment-submit')
  await router.push('/work-tasks/T-9'); await flushPromises()
  await box().setValue('给 T-9 的话')
  slow.resolve(detail(7)); await flushPromises()
  expect(wrapper.get('h1').text()).toContain('任务 9')
  expect(box().element.value).toBe('给 T-9 的话')
  await press('cancel-task')
  await wrapper.get('[data-test="note-box"] textarea').setValue('不做了')
  await press('note-submit')
  expect(cancel).toHaveBeenCalledWith('T-9', '不做了')
})

it('任务页：评论已经发出去的，换到别的任务后不再留在输入框里', async () => {
  const slow = deferred()
  vi.spyOn(workTasks, 'get').mockImplementation(async code => detail(Number(code.slice(2))))
  vi.spyOn(workTasks, 'comment').mockReturnValue(slow.promise)
  await open('/work-tasks/T-7')
  await wrapper.get('textarea[data-test="comment-input"]').setValue('补一句')
  await press('comment-submit')
  await router.push('/work-tasks/T-9'); await flushPromises()
  slow.resolve(detail(7)); await flushPromises()
  expect(wrapper.get<HTMLTextAreaElement>('textarea[data-test="comment-input"]').element.value).toBe('')
})

it('任务页：自动记下的记录结束后不给「重开」，普通任务照给', async () => {
  vi.spyOn(workTasks, 'get').mockImplementation(async code => detail(Number(code.slice(2)), { status: 'done', mirror: code === 'T-7' }))
  await open('/work-tasks/T-7')
  expect(wrapper.find('[data-test="reopen"]').exists()).toBe(false)
  await router.push('/work-tasks/T-9'); await flushPromises()
  expect(wrapper.find('[data-test="reopen"]').exists()).toBe(true)
})

it('任务列表：翻过 200 行再返回，行数不变少，内容是最新的', async () => {
  const all = Array.from({ length: 230 }, (_, i) => row(1230 - i))
  recalled.state = { rows: all, counts: {}, needsMe: 0, more: false, query: '', stats: null }
  const fresh = all.map(r => ({ ...r, title: `最新 ${r.id}` }))
  vi.spyOn(workTasks, 'list').mockImplementation(async (params = {}) =>
    list(fresh.filter(r => !params.before_id || r.id < params.before_id).slice(0, params.limit)))
  await open('/work-tasks?view=all')
  const shown = wrapper.findAll('.tasks-table .el-table__row')
  expect(shown).toHaveLength(230)
  expect(shown[229].text()).toContain('最新 1001')
})

it('任务列表：取不到时只说加载失败，不说没有要处理的事', async () => {
  vi.spyOn(workTasks, 'list').mockRejectedValue(new Error('服务暂时不可用'))
  await open('/work-tasks')
  expect(wrapper.text()).toContain('服务暂时不可用')
  expect(wrapper.text()).not.toContain(i18n.global.t('workTasks.nothingForMe'))
})
