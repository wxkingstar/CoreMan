import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { createPinia, setActivePinia } from 'pinia'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { http } from '@/api/client'
import { i18n } from '@/i18n'
import { router } from '@/router'

// 用真实路由、真实请求层，只替换网络那一头。
const ME = { id: 'u1', login_name: 'demo', display_name: '甲', role: 'member', locale: 'zh', email: null, avatar_url: null, source: 'sync', team_id: null }
let wrapper: VueWrapper

beforeEach(async () => {
  vi.stubGlobal('scrollTo', vi.fn())
  const pinia = createPinia()
  setActivePinia(pinia)
  sessionStorage.clear()
  http.defaults.adapter = async (config) => {
    const reply = (data: unknown) => ({ status: 200, data: { data }, statusText: '', headers: {}, config })
    if (config.url!.endsWith('/auth/me')) return reply(ME)
    if (config.url!.endsWith('/auth/logout')) return reply(null)
    return reply({ items: [], counts: {}, needs_me: 0, total: 0 })
  }
  await router.push('/work-tasks')
  wrapper = mount({ template: '<RouterView />' }, { global: { plugins: [ElementPlus, i18n, router, pinia] }, attachTo: document.body })
  await flushPromises()
})
afterEach(() => { vi.unstubAllGlobals(); wrapper.unmount(); document.body.innerHTML = '' })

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
