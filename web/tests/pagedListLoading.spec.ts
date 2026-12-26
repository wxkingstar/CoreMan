import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { createPinia } from 'pinia'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { createMemoryHistory, createRouter, type Router } from 'vue-router'

vi.mock('@/api/admin', () => ({ auditLogs: { list: vi.fn() } }))

import { auditLogs } from '@/api/admin'
import { ApiError } from '@/api/client'
import type { AuditLogOut, Page } from '@/api/types'
import { usePaged } from '@/composables/usePaged'
import { i18n } from '@/i18n'
import AuditLogsView from '@/views/AuditLogsView.vue'

const REASON = '审计日志暂时读不到'
const row = (action: string): AuditLogOut => ({
  id: 1, actor_id: null, actor_login: 'demo', action, target_type: 'bot', target_id: 'b1', diff: null, ip: null, created_at: '2026-09-10T00:00:00Z',
})
const answer = (action: string, page = 1): Page<AuditLogOut> => ({ items: [row(action)], total: 120, page, per_page: 50 })

const messages = () => Array.from(document.querySelectorAll('.el-message')).map(el => el.textContent?.trim())

// 六个列表页共用这一段加载逻辑，这里用审计日志页看它在页面上的样子。
describe('a paged list page', () => {
  let wrapper: VueWrapper
  let router: Router

  async function open(path: string) {
    router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/audit', component: AuditLogsView }] })
    await router.push(path)
    wrapper = mount({ template: '<router-view />' }, { global: { plugins: [ElementPlus, i18n, createPinia(), router] }, attachTo: document.body })
    await flushPromises()
  }
  const requestedPages = () => vi.mocked(auditLogs.list).mock.calls.map(([query]) => query.page)
  const pagerTotal = () => wrapper.findComponent({ name: 'ElPagination' }).props('total')

  beforeEach(() => {
    sessionStorage.clear()
    vi.mocked(auditLogs.list).mockReset()
  })
  afterEach(() => {
    wrapper.unmount()
    document.body.innerHTML = ''
  })

  it('shows why loading failed instead of the previous rows, and recovers on retry', async () => {
    vi.mocked(auditLogs.list).mockResolvedValueOnce(answer('bot.update'))
    await open('/audit')
    expect(wrapper.text()).toContain('bot.update')
    expect(pagerTotal()).toBe(120)

    vi.mocked(auditLogs.list).mockRejectedValueOnce(new ApiError(503, 503, REASON))
    await wrapper.get('[data-test="search"]').trigger('click')
    await flushPromises()
    // 留着上一次的行会让人以为这就是查询结果；只清空又会让人以为没有记录。总数留着，分页条才不会跳回第 1 页。
    expect(wrapper.text()).not.toContain('bot.update')
    expect(pagerTotal()).toBe(120)
    expect(wrapper.get('.cm-state .el-alert').text()).toContain(REASON)
    expect(messages()).toContain(REASON)
    await vi.waitFor(() => expect(wrapper.find('.el-loading-mask').exists()).toBe(false))

    vi.mocked(auditLogs.list).mockResolvedValueOnce(answer('bot.create'))
    await wrapper.get('.cm-state .el-alert button').trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('bot.create')
    expect(wrapper.find('.cm-state .el-alert').exists()).toBe(false)
  })

  // 在带页码的列表上再点一次左侧菜单、以及之后按后退，都只改地址：表格要跟着换。
  it('reloads when the address moves to another page or filter', async () => {
    vi.mocked(auditLogs.list).mockImplementation(async (query) => answer(`${query.action ?? 'page'}.${query.page}`, Number(query.page)))
    await open('/audit?page=2')
    expect(wrapper.text()).toContain('page.2')

    await router.push('/audit')
    await flushPromises()
    expect(wrapper.text()).toContain('page.1')
    expect(wrapper.text()).not.toContain('page.2')

    router.back()
    await vi.waitFor(() => expect(wrapper.text()).toContain('page.2'))
    expect(requestedPages()).toEqual([2, 1, 2])

    await router.push('/audit?action=bot')
    await flushPromises()
    expect(wrapper.text()).toContain('bot.1')
  })
})

describe('an outdated request that fails', () => {
  it('leaves the newer result alone and says nothing', async () => {
    document.body.innerHTML = ''
    let failOld!: (reason: Error) => void
    const fetcher = vi.fn()
      .mockImplementationOnce(() => new Promise((_resolve, reject) => { failOld = reject }))
      .mockResolvedValueOnce({ items: ['new'], total: 1, page: 1, per_page: 50 })
    const list = usePaged<string>(fetcher, {})
    const old = list.load()
    await list.load()
    failOld(new ApiError(503, 503, REASON))
    await old
    expect(list.items.value).toEqual(['new'])
    expect(list.total.value).toBe(1)
    expect(list.error.value).toBe('')
    expect(list.loading.value).toBe(false)
    expect(messages()).toEqual([])
  })

  it('does not end the loading state of the newer request', async () => {
    let failOld!: (reason: Error) => void
    let finishNew!: (value: Page<string>) => void
    const fetcher = vi.fn()
      .mockImplementationOnce(() => new Promise((_resolve, reject) => { failOld = reject }))
      .mockImplementationOnce(() => new Promise((resolve) => { finishNew = resolve }))
    const list = usePaged<string>(fetcher, {})
    const old = list.load()
    const latest = list.load()
    failOld(new ApiError(503, 503, REASON))
    await old
    expect(list.loading.value).toBe(true)
    finishNew({ items: ['new'], total: 1, page: 1, per_page: 50 })
    await latest
    expect(list.loading.value).toBe(false)
  })
})
