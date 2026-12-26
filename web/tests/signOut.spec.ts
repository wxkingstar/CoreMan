import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import { AxiosError, type InternalAxiosRequestConfig } from 'axios'
import ElementPlus, { ElMessage } from 'element-plus'
import { createPinia, setActivePinia } from 'pinia'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { http } from '@/api/client'
import { i18n } from '@/i18n'
import { router } from '@/router'

// 用真实路由、真实请求层，只替换网络那一头。
const ME = { id: 'u1', login_name: 'demo', display_name: '甲', role: 'member', locale: 'zh', email: null, avatar_url: null, source: 'sync', team_id: null }
let signOut: (config: InternalAxiosRequestConfig) => object
let wrapper: VueWrapper

beforeEach(async () => {
  vi.stubGlobal('scrollTo', vi.fn())
  const pinia = createPinia()
  setActivePinia(pinia)
  sessionStorage.clear()
  signOut = () => ({ data: { data: null }, status: 200 })
  http.defaults.adapter = async (config) => {
    const reply = (data: unknown) => ({ status: 200, data: { data }, statusText: '', headers: {}, config })
    if (config.url!.endsWith('/auth/me')) return reply(ME)
    if (config.url!.endsWith('/auth/logout')) return { ...reply(null), ...signOut(config) }
    return reply({ items: [], counts: {}, needs_me: 0, total: 0 })
  }
  await router.push('/work-tasks')
  wrapper = mount({ template: '<RouterView />' }, { global: { plugins: [ElementPlus, i18n, router, pinia] }, attachTo: document.body })
  await flushPromises()
})
afterEach(() => { vi.unstubAllGlobals(); wrapper.unmount(); ElMessage.closeAll(); document.body.innerHTML = '' })

const clickSignOut = async () => {
  document.querySelector<HTMLElement>(`[aria-label="${i18n.global.t('layout.logout')}"]`)!.click()
  await flushPromises()
}

it('退出登录后，标签页里不留上一个人的页面记录', async () => {
  // 离开任务列表时会记下它的内容，返回时用。
  await router.push('/release-notes')
  await flushPromises()
  sessionStorage.setItem('coreman.pageMemory', JSON.stringify({ '/work-tasks@1': { state: { rows: [{ title: '甲的任务' }] }, origin: null, at: 1 } }))
  await clickSignOut()
  await vi.waitFor(() => expect(router.currentRoute.value.fullPath).toBe('/login?logout=1'))
  expect(sessionStorage.getItem('coreman.pageMemory')).toBeNull()
})

it('就在任务列表上退出，离开时记下的内容也不留', async () => {
  await clickSignOut()
  await vi.waitFor(() => expect(router.currentRoute.value.name).toBe('login'))
  expect(sessionStorage.getItem('coreman.pageMemory')).toBeNull()
})

it('退出请求没成功：说明原因，仍是登录状态，可以再点', async () => {
  signOut = (config) => { throw new AxiosError('Network Error', AxiosError.ERR_NETWORK, config) }
  await clickSignOut()
  expect(document.querySelector('.el-message')?.textContent).toContain('退出登录没有成功')
  expect(router.currentRoute.value.path).toBe('/work-tasks')
  expect(document.querySelector('.user-name')?.textContent).toContain('甲')
  signOut = () => ({ status: 200 })
  await clickSignOut()
  await vi.waitFor(() => expect(router.currentRoute.value.fullPath).toBe('/login?logout=1'))
})

it('点退出时登录已过期：照样算退出，不会被自动登录回去', async () => {
  signOut = (config) => { throw new AxiosError('401', AxiosError.ERR_BAD_REQUEST, config, null, { status: 401, data: { code: 401, message: '未登录' }, statusText: '', headers: {}, config }) }
  const seen: string[] = []
  const stop = router.afterEach((to) => { seen.push(to.fullPath) })
  await clickSignOut()
  await vi.waitFor(() => expect(router.currentRoute.value.name).toBe('login'))
  await flushPromises()
  stop()
  expect(seen).toEqual(['/login?logout=1'])
})
