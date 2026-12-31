import { mount } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { createPinia, setActivePinia } from 'pinia'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { createMemoryHistory, createRouter } from 'vue-router'

vi.mock('@/api/client', () => ({ api: { me: vi.fn(), bootstrapLogin: vi.fn(), logout: vi.fn() }, ApiError: class extends Error {} }))

vi.mock('@/api/admin', () => ({ auth: { providers: vi.fn().mockResolvedValue({ wecom: false, feishu: false, deployment: 'standard' }) } }))

vi.mock('@/api/workTasks', () => ({ workTasks: { list: vi.fn().mockResolvedValue({ items: [], counts: {}, needs_me: 0 }) } }))

vi.mock('@/api/knowledge', () => ({ knowledgeBrowse: { overview: vi.fn().mockResolvedValue({ open: false }) } }))

import { flushPromises } from '@vue/test-utils'
import { auth as authApi } from '@/api/admin'
import { knowledgeBrowse } from '@/api/knowledge'
import { workTasks } from '@/api/workTasks'
import { i18n } from '@/i18n'
import AdminLayout, { MENU } from '@/layouts/AdminLayout.vue'
import { useAuthStore } from '@/stores/auth'

function mountAs(role: string) {
  const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/', component: AdminLayout, children: [] }] })
  useAuthStore().user = { id: 'me', login_name: 'x', display_name: 'X', role, locale: 'zh', email: null, avatar_url: null, source: 'sync', team_id: null }
  return mount(AdminLayout, { global: { plugins: [ElementPlus, i18n, router] } })
}

describe('AdminLayout menu', () => {
  beforeEach(() => setActivePinia(createPinia()))

  it('shows role-gated items only to allowed roles', () => {
    const member = mountAs('member').text()
    expect(member).toContain(i18n.global.t('menu.bots'))
    expect(member).toContain(i18n.global.t('menu.relays'))
    expect(member).not.toContain(i18n.global.t('menu.settings'))
    expect(member).not.toContain(i18n.global.t('menu.audit'))
    const admin = mountAs('platform_admin').text()
    expect(admin).toContain(i18n.global.t('menu.settings'))
    expect(admin).toContain(i18n.global.t('menu.audit'))
    expect(MENU.find((m) => m.key === 'audit')?.roles).toEqual(['ai_committee', 'platform_admin'])
  })

  // 公告曾挂在「即将开放」里（灰掉、不可点）；现在必须是真菜单，且只对 ai_committee / platform_admin 可见。
  it('opens the announcements entry to managers only', () => {
    const label = i18n.global.t('menu.announcements')
    for (const role of ['ai_committee', 'platform_admin']) {
      const items = mountAs(role).findAll('.el-menu-item').filter((el) => el.text() === label)
      // 只有一项：说明「即将开放」里那份占位已经去掉了，没有重复渲染。
      expect(items).toHaveLength(1)
      expect(items[0].classes()).not.toContain('is-disabled')
    }
    expect(mountAs('member').text()).not.toContain(label)
    expect(mountAs('team_lead').text()).not.toContain(label)
    const entry = MENU.find((m) => m.key === 'announcements')
    expect(entry?.path).toBe('/announcements')
    expect(entry?.roles).toEqual(['ai_committee', 'platform_admin'])
  })

  // 自动切换记录紧跟在运行时管理后面，只给能读记录的两种角色。
  it('lists the automatic switching log after runtime management for managers only', () => {
    const label = i18n.global.t('menu.autoSwitch')
    for (const role of ['ai_committee', 'platform_admin']) {
      const labels = mountAs(role).findAll('.el-menu-item').map((el) => el.text())
      const runtimes = labels.indexOf(i18n.global.t('menu.relays'))
      expect(runtimes).toBeGreaterThanOrEqual(0)
      expect(labels[runtimes + 1]).toBe(label)
    }
    expect(mountAs('member').text()).not.toContain(label)
    expect(mountAs('team_lead').text()).not.toContain(label)
    const entry = MENU.find((m) => m.key === 'autoSwitch')
    expect(entry?.path).toBe('/auto-switch')
    expect(entry?.roles).toEqual(['ai_committee', 'platform_admin'])
  })

  it('shows the knowledge base to members only after it is opened to them', async () => {
    const label = i18n.global.t('menu.knowledge')
    const closed = mountAs('member'); await flushPromises()
    expect(closed.text()).not.toContain(label)
    vi.mocked(knowledgeBrowse.overview).mockResolvedValueOnce({ open: true })
    const opened = mountAs('member'); await flushPromises()
    expect(opened.text()).toContain(label)
    vi.mocked(knowledgeBrowse.overview).mockClear()
    expect(mountAs('platform_admin').text()).toContain(label)
    expect(knowledgeBrowse.overview).not.toHaveBeenCalled()
  })

  it('lists My WeCom next to My Feishu for every signed-in user', () => {
    const labels = mountAs('member').findAll('.el-menu-item').map((el) => el.text())
    const feishu = labels.indexOf(i18n.global.t('menu.myFeishu'))
    expect(feishu).toBeGreaterThanOrEqual(0)
    expect(labels[feishu + 1]).toBe(i18n.global.t('menu.myWecom'))
    const entry = MENU.find((m) => m.key === 'myWecom')
    expect(entry?.path).toBe('/my-wecom')
    expect(entry?.roles).toBeUndefined()
  })
  it('lists My assistant right before My Feishu for every signed-in user', () => {
    for (const role of ['member', 'team_lead', 'platform_admin']) {
      const labels = mountAs(role).findAll('.el-menu-item').map((el) => el.text())
      const feishu = labels.indexOf(i18n.global.t('menu.myFeishu'))
      expect(feishu).toBeGreaterThan(0)
      expect(labels[feishu - 1]).toBe(i18n.global.t('menu.myAssistant'))
    }
  })

  it('shows assistants, knowledge, credentials and settings to the AI committee and platform administrators', () => {
    const keys = ['menu.assistants', 'menu.knowledge', 'menu.credentials', 'menu.settings']
    const labels = (role: string) => mountAs(role).findAll('.el-menu-item').map((el) => el.text())
    for (const role of ['platform_admin', 'ai_committee']) for (const k of keys) expect(labels(role)).toContain(i18n.global.t(k))
    for (const role of ['member', 'team_lead']) for (const k of keys) expect(labels(role)).not.toContain(i18n.global.t(k))
    expect(labels('ai_committee')).not.toContain(i18n.global.t('menu.apps'))
  })

  it('shows the quickstart notice only for the quickstart deployment', async () => {
    vi.mocked(authApi.providers).mockResolvedValueOnce({ wecom: false, feishu: false, deployment: 'quickstart' })
    const quick = mountAs('platform_admin')
    await flushPromises()
    expect(quick.find('[data-test="quickstart-notice"]').exists()).toBe(true)
    const standard = mountAs('platform_admin')
    await flushPromises()
    expect(standard.find('[data-test="quickstart-notice"]').exists()).toBe(false)
  })

  it('tells only platform admins that a public http address turns the task tools off', async () => {
    const notice = '[data-test="public-http-notice"]'
    const answer = { wecom: false, feishu: false, deployment: 'standard' as const }
    vi.mocked(authApi.providers).mockResolvedValueOnce({ ...answer, public_http: true })
    const admin = mountAs('platform_admin')
    await flushPromises()
    expect(admin.find(notice).text()).toContain('PUBLIC_BASE_URL')
    vi.mocked(authApi.providers).mockResolvedValueOnce({ ...answer, public_http: true })
    const member = mountAs('member')
    await flushPromises()
    expect(member.find(notice).exists()).toBe(false)
    vi.mocked(authApi.providers).mockResolvedValueOnce({ ...answer, public_http: false })
    const safe = mountAs('platform_admin')
    await flushPromises()
    expect(safe.find(notice).exists()).toBe(false)
  })

  it('ignores a failed providers request', async () => {
    vi.mocked(authApi.providers).mockRejectedValueOnce(new Error('down'))
    const wrapper = mountAs('platform_admin')
    await flushPromises()
    expect(wrapper.find('[data-test="quickstart-notice"]').exists()).toBe(false)
  })
})

// 侧栏「任务」上的数字：和任务列表页「待我处理」是同一个数。
describe('AdminLayout needs-me badge', () => {
  const answer = (needsMe: number) => ({ items: [], counts: {}, needs_me: needsMe })
  const BADGE = '[data-test="menu-needs-me"]'

  beforeEach(() => {
    setActivePinia(createPinia())
    vi.mocked(workTasks.list).mockReset().mockResolvedValue(answer(0))
  })

  async function mountAt(path: string) {
    const page = { template: '<div />' }
    const router = createRouter({
      history: createMemoryHistory(),
      routes: [{ path: '/', component: page }, { path: '/bots', component: page }, { path: '/bots/:id', component: page }],
    })
    useAuthStore().user = { id: 'me', login_name: 'x', display_name: 'X', role: 'member', locale: 'zh', email: null, avatar_url: null, source: 'sync', team_id: null }
    await router.push(path)
    await router.isReady()
    const wrapper = mount(AdminLayout, { global: { plugins: [ElementPlus, i18n, router] } })
    await flushPromises()
    return { wrapper, router }
  }

  it('shows how many tasks wait for me on the Tasks entry', async () => {
    vi.mocked(workTasks.list).mockResolvedValue(answer(3))
    const { wrapper } = await mountAt('/')
    expect(wrapper.get(BADGE).text()).toBe('3')
    // 挂在「任务」这一项上，不是别的菜单。
    const entry = wrapper.findAll('.el-menu-item').find((el) => el.find(BADGE).exists())
    expect(entry?.text()).toBe(i18n.global.t('menu.workTasks') + '3')
    // 只要这个数：取一行，不拉整页列表。
    expect(workTasks.list).toHaveBeenCalledWith({ limit: 1 })
  })

  it('shows no badge when nothing waits for me', async () => {
    const { wrapper } = await mountAt('/')
    expect(workTasks.list).toHaveBeenCalledTimes(1)
    expect(wrapper.find(BADGE).exists()).toBe(false)
  })

  it('shows neither a badge nor an error when the count cannot be fetched', async () => {
    vi.mocked(workTasks.list).mockRejectedValue(new Error('down'))
    const { wrapper } = await mountAt('/')
    expect(workTasks.list).toHaveBeenCalledTimes(1)
    expect(wrapper.find(BADGE).exists()).toBe(false)
    expect(document.querySelector('.el-message')).toBeNull()
  })

  it('refreshes the count after moving to another page', async () => {
    vi.mocked(workTasks.list).mockResolvedValueOnce(answer(3)).mockResolvedValueOnce(answer(5))
    const { wrapper, router } = await mountAt('/')
    expect(wrapper.get(BADGE).text()).toBe('3')
    await router.push('/bots')
    await flushPromises()
    expect(workTasks.list).toHaveBeenCalledTimes(2)
    expect(wrapper.get(BADGE).text()).toBe('5')
    // 换页后取不到：收起角标，不留着上一次的数。
    vi.mocked(workTasks.list).mockRejectedValueOnce(new Error('down'))
    await router.push('/bots/b1')
    await flushPromises()
    expect(workTasks.list).toHaveBeenCalledTimes(3)
    expect(wrapper.find(BADGE).exists()).toBe(false)
    expect(document.querySelector('.el-message')).toBeNull()
  })

  // 页面里切页签、换筛选只改地址里的参数，不算换页：不为这个再取一次。
  it('does not refetch when only the query changes', async () => {
    const { router } = await mountAt('/bots/b1')
    await router.replace('/bots/b1?tab=access')
    await flushPromises()
    expect(workTasks.list).toHaveBeenCalledTimes(1)
  })
})
