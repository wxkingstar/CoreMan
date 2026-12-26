import { AxiosError } from 'axios'
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { createPinia, setActivePinia } from 'pinia'
import type { Component } from 'vue'
import { createMemoryHistory, createRouter } from 'vue-router'
import { http } from '@/api/client'
import { i18n } from '@/i18n'
import { useAuthStore } from '@/stores/auth'

/** 一条发出去的请求：地址已经带上真正的查询串，和浏览器里发出的一样。 */
export interface Sent { method: string; path: string; query: Record<string, string>; body: unknown }
/** 应答：给数据就按成功返回，给 `Refusal` 按出错返回。 */
export type Reply = (sent: Sent) => unknown
export class Refusal { constructor(readonly body: { status: number; code: number; message: string; errors?: unknown }) {} }

/** 没有专门给应答的接口：既能当列表也能当分页结果，页面照常渲染成空的。 */
const blank = () => Object.assign([], { items: [], total: 0, page: 1, per_page: 50, chats: [], counts: {}, needs_me: 0 })

const original = http.defaults.adapter
/** 到目前为止发出的全部请求，谁检查谁清空。 */
export const sentSoFar: Sent[] = []
const opened: VueWrapper[] = []

/** 换掉最底下的传输层：拦截器、参数序列化、错误换算都照常执行。 */
export function serve(replies: Record<string, unknown | Reply> = {}): Sent[] {
  const log: Sent[] = []
  http.defaults.adapter = async (config) => {
    const url = new URL(http.getUri(config), 'http://localhost')
    const body = typeof config.data === 'string' ? JSON.parse(config.data) : config.data
    const sent = { method: (config.method ?? 'get').toUpperCase(), path: url.pathname, query: Object.fromEntries([...url.searchParams].sort()), body }
    log.push(sent)
    sentSoFar.push(sent)
    const reply = replies[`${sent.method} ${sent.path}`] ?? replies[sent.path]
    const data = typeof reply === 'function' ? (reply as Reply)(sent) : reply === undefined ? blank() : reply
    if (data instanceof Refusal) {
      const { status, ...rest } = data.body
      const response = { data: rest, status, statusText: '', headers: {}, config, request: {} }
      throw new AxiosError(`Request failed with status code ${status}`, AxiosError.ERR_BAD_REQUEST, config, {}, response as never)
    }
    const response = { data: { code: 0, data }, status: 200, statusText: '', headers: {}, config, request: {} }
    return response as never
  }
  return log
}

/** 以平台管理员身份在 `at` 这个地址打开一个页面（或组件）。 */
export async function open(component: Component, at = '/page', props: Record<string, unknown> = {}, onError?: () => void) {
  const pinia = createPinia()
  setActivePinia(pinia)
  useAuthStore().user = { id: 'me', login_name: 'admin', display_name: 'Admin', role: 'platform_admin', locale: 'zh', email: null, avatar_url: null, source: 'sync', team_id: null }
  const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/:any(.*)*', name: 'any', component: { template: '<div />' } }] })
  await router.push(at)
  const wrapper = mount(component, { props, attachTo: document.body, global: { plugins: [ElementPlus, i18n, pinia, router], stubs: { teleport: false, transition: true }, ...(onError ? { config: { errorHandler: onError } } : {}) } })
  opened.push(wrapper)
  await flushPromises()
  return wrapper
}

export function closeAll(): void {
  for (const wrapper of opened.splice(0)) wrapper.unmount()
  document.body.innerHTML = ''
  sessionStorage.clear()
  http.defaults.adapter = original
}
