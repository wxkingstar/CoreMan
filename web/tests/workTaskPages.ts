import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import { AxiosError, type AxiosResponse } from 'axios'
import ElementPlus, { ElMessage, ElMessageBox } from 'element-plus'
import { createPinia, setActivePinia } from 'pinia'
import { createRouter, createWebHistory, type Router, type RouterHistory } from 'vue-router'
import { http } from '@/api/client'
import type { WorkTask, WorkTaskDetail, WorkTaskEvent, WorkTaskOverview } from '@/api/workTasks'
import { installPageMemory } from '@/composables/usePageMemory'
import { i18n } from '@/i18n'
import { useAuthStore } from '@/stores/auth'
import WorkTaskDetailView from '@/views/WorkTaskDetailView.vue'
import WorkTasksView from '@/views/WorkTasksView.vue'

const T0 = '2026-11-02T00:00:00Z'
export const t = i18n.global.t

/** 登录的人固定是李雷（u1）。 */
export const me = { type: 'human', id: 'u1', name: '李雷' } as const
export const other = { type: 'human', id: 'u2', name: '韩梅梅' } as const
export const bot = { type: 'bot', id: 'b1', name: '数据助手' } as const

export function taskRow(id: number, over: Partial<WorkTask> = {}): WorkTask & { id: number } {
  return {
    id, code: `T-${id}`, title: `第 ${id} 件事`, summary: '', status: 'in_progress', source: 'web', mirror: false,
    platform: null, chat_id: null, requester_name: me.name, requester: me, principal: me, assignee: bot,
    reviewer: null, dispatcher: null, review_required: false, priority: 'normal', due_at: null,
    start_mode: 'manual', claimed_at: T0, needs_drive: false, now: '', ask: null, can_manage: true,
    related_codes: [], artifacts: [], created_at: T0, updated_at: T0, closed_at: null, ...over,
  }
}

export const overview = (over: Partial<WorkTaskOverview> = {}): WorkTaskOverview => ({
  state: 'running', stalled: null, steps_done: 0, steps_total: 0, asks: [], doing: [], plan: [], done: [],
  aftercare: [], decisions: [], latest: null, ...over,
})

export function taskDetail(id: number, over: Partial<WorkTaskDetail> = {}): WorkTaskDetail {
  return {
    ...taskRow(id), watching: false, watchers: [], parent: null, children: [], overview: overview(), linked: {}, events: [],
    agent: { brief: '', digest: '', report: '', waiting_on: null, tier: null, tier_reason: null, runs: [], decision: null }, ...over,
  }
}

export const historyLine = (id: number, text: string, over: Partial<WorkTaskEvent> = {}): WorkTaskEvent => ({
  id, kind: 'progress', actor_type: 'bot', actor_name: bot.name, human_text: text, agent_detail: {},
  created_at: T0, milestone: true, ...over,
})

export interface SentRequest { method: string; url: string; params: Record<string, unknown>; body: unknown }
type Reply = Refused | ((request: SentRequest) => unknown) | object | null

/** 后端拒绝：状态码和给用户看的原因。 */
export class Refused {
  constructor(public status: number, public message: string) {}
}

const API = '/api/admin/work-tasks'
/** 只换掉 axios 的网络层，路径、参数和错误转换走真实代码。路由写成 `GET /T-7`，前面的公共路径省掉。 */
export function taskServer(routes: Record<string, Reply>) {
  const sent: SentRequest[] = []
  const known: Record<string, Reply> = {
    'GET /api/admin/users': { items: [{ id: 'u9', display_name: '赵六', login_name: 'zhaoliu' }], total: 1, page: 1, per_page: 20 },
    'GET /api/admin/bots': { items: [{ id: bot.id, name: bot.name }], total: 1, page: 1, per_page: 50 },
    ...routes,
  }
  http.defaults.adapter = async (config) => {
    const request: SentRequest = {
      method: (config.method ?? 'get').toUpperCase(),
      url: (config.url ?? '').replace(API, ''),
      params: JSON.parse(JSON.stringify(config.params ?? {})),
      body: typeof config.data === 'string' ? JSON.parse(config.data) : config.data,
    }
    sent.push(request)
    const key = `${request.method} ${request.url}`
    // 附件、待确认的写操作各有自己的测试，这里一律没有。
    const aside = /\/(writes|attachments)$/.test(request.url) ? [] : new Refused(404, `没有登记 ${key}`)
    const route = key in known ? known[key] : aside
    const reply: unknown = typeof route === 'function' ? await (route as (request: SentRequest) => unknown)(request) : route
    const refused = reply instanceof Refused
    const response = {
      status: refused ? reply.status : 200, statusText: '', headers: {}, config,
      data: refused ? { code: reply.status, message: reply.message } : { code: 0, data: JSON.parse(JSON.stringify(reply)) },
    } as AxiosResponse
    if (refused) throw new AxiosError(reply.message, undefined, config, undefined, response)
    return response
  }
  return {
    sent,
    on: (route: string, reply: Reply) => { known[route] = reply },
    /** 发往某个地址的请求，写法和路由一样。 */
    to: (route: string) => sent.filter(request => `${request.method} ${request.url}` === route),
    writes: () => sent.filter(request => request.method !== 'GET'),
  }
}

/** 由用例决定什么时候返回的应答。 */
export function deferred<T>() {
  let resolve!: (value: T) => void
  const promise = new Promise<T>((done) => { resolve = done })
  return { promise, resolve }
}

let opened: { wrapper: VueWrapper; history: RouterHistory } | null = null

/** 打开列表页或任务页。用真实的浏览器历史：返回哪一页、恢复什么都看历史条目里记的内容。 */
export async function openPage(path: string): Promise<{ wrapper: VueWrapper; router: Router }> {
  setActivePinia(createPinia())
  useAuthStore().user = { id: me.id, display_name: me.name } as never
  sessionStorage.clear()
  window.scrollTo = () => {}
  // 像新开一个标签页那样从这个地址开始，不带上一条用例留下的历史状态。
  window.history.replaceState(null, '', path)
  const history = createWebHistory()
  const router = createRouter({
    history,
    routes: [
      { path: '/dashboard', name: 'dashboard', component: { template: '<p>看板</p>' } },
      { path: '/work-tasks', name: 'work-tasks', component: WorkTasksView },
      { path: '/work-tasks/:code', name: 'work-task', component: WorkTaskDetailView },
    ],
  })
  installPageMemory(router)
  await router.push(path)
  const wrapper = mount({ template: '<router-view />' }, {
    global: { plugins: [ElementPlus, i18n, router] }, attachTo: document.body,
  })
  opened = { wrapper, history }
  await flushPromises()
  return { wrapper, router }
}

export function closePage(): void {
  opened?.wrapper.unmount()
  opened?.history.destroy()
  opened = null
  ElMessage.closeAll()
  ElMessageBox.close()
  document.body.innerHTML = ''
}

/** 按 data-test 找页面上的一处；点它并等页面更新完。 */
export const button = (page: VueWrapper, name: string) => page.find(`[data-test="${name}"]`)
export async function press(page: VueWrapper, name: string): Promise<void> {
  await button(page, name).trigger('click')
  await flushPromises()
}

/** 页面顶上弹出的提示。 */
export const notices = (): string[] =>
  [...document.querySelectorAll('.el-message')].map(el => el.textContent ?? '')

/** 等浏览器历史真的退回去、页面换完（jsdom 的后退是异步的）。 */
export async function until(ready: () => boolean): Promise<void> {
  for (let i = 0; i < 600 && !ready(); i++) await new Promise(resolve => setTimeout(resolve, 5))
  if (!ready()) throw new Error('等的状态一直没有出现')
  await flushPromises()
}

/** 在下拉框里选一项。 */
export async function choose(select: ReturnType<VueWrapper['find']>, label: string): Promise<void> {
  await select.find('.el-select__wrapper').trigger('click')
  await flushPromises()
  const option = [...document.querySelectorAll<HTMLElement>('.el-select-dropdown__item')].find(el => el.textContent?.includes(label))
  if (!option) throw new Error(`下拉框里没有「${label}」`)
  option.click()
  await flushPromises()
}
