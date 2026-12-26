import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { createPinia, setActivePinia } from 'pinia'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import type { Component } from 'vue'

// 员工比一页还多一个：最早建的「老员工」在第二页，任何下拉都要能选到它。
const { list, get } = vi.hoisted(() => {
  const all = Array.from({ length: 201 }, (_, i) => ({ id: `b${i}`, bot_key: `bot_${i}`, name: i === 200 ? '老员工' : `员工${i}`, platform: 'feishu' }))
  return {
    list: vi.fn(async ({ page = 1, per_page = 50, keyword = '' }: { page?: number; per_page?: number; keyword?: string }) => {
      const found = all.filter(b => b.name.includes(keyword))
      return { items: found.slice((page - 1) * per_page, page * per_page), total: found.length, page, per_page }
    }),
    get: vi.fn(async (id: string) => all.find(b => b.id === id)),
  }
})

vi.mock('@/api/admin', () => ({
  bots: { list, get },
  relays: { list: vi.fn(async () => ({ items: [], total: 0 })) },
  users: { list: vi.fn(async () => ({ items: [], total: 0 })) },
  announcements: { list: vi.fn(async () => []) },
  chatLogs: { list: vi.fn(async () => ({ items: [], total: 0 })) },
  settings: { get: vi.fn(async () => ({ work_task_notifier_bot_id: 'b200' })), update: vi.fn(async (body: object) => ({ work_task_notifier_bot_id: '', ...body })) },
}))
vi.mock('@/api/autoSwitch', () => ({ autoSwitch: { list: vi.fn(async () => ({ items: [], total: 0 })), gates: vi.fn(async () => ({})), pending: vi.fn(async () => ({ items: [] })) } }))
vi.mock('@/api/infrastructure', async importOriginal => ({
  ...await importOriginal<object>(),
  credentials: { list: vi.fn(async () => ({ items: [], total: 0, scopes: [] })), silentWriteOptions: vi.fn(async () => []) },
}))
vi.mock('@/components/AlertSettings.vue', () => ({ default: { template: '<div />' } }))
vi.mock('@/components/NotificationSettings.vue', () => ({ default: { template: '<div />' } }))
vi.mock('@/components/AssistantPlatformSettings.vue', () => ({ default: { template: '<div />' } }))

import { settings } from '@/api/admin'
import { i18n } from '@/i18n'
import { useAuthStore } from '@/stores/auth'
import AnnouncementsView from '@/views/AnnouncementsView.vue'
import AutoSwitchEventsView from '@/views/AutoSwitchEventsView.vue'
import ChatLogsView from '@/views/ChatLogsView.vue'
import CredentialsView from '@/views/CredentialsView.vue'
import SettingsView from '@/views/SettingsView.vue'

let wrapper: VueWrapper
beforeEach(() => {
  vi.clearAllMocks()
  setActivePinia(createPinia())
  useAuthStore().user = { id: 'me', role: 'platform_admin' } as never
})
afterEach(() => { wrapper.unmount(); document.body.innerHTML = '' })

async function open(view: Component) {
  wrapper = mount(view, { global: { plugins: [ElementPlus, i18n], stubs: { RouterLink: true } }, attachTo: document.body })
  await flushPromises()
}
const choices = () => [...document.querySelectorAll('.el-select-dropdown__item')].map(el => el.textContent?.trim() ?? '')
const button = (text: string) => [...document.querySelectorAll('button')].find(b => b.textContent?.trim() === text)!

it('对话记录：按员工筛选能选到第二页的员工', async () => {
  await open(ChatLogsView)
  expect(choices()).toContain('老员工')
})

it('自动切换记录：按员工筛选能选到第二页的员工', async () => {
  await open(AutoSwitchEventsView)
  expect(choices()).toContain('老员工')
})

it('公告：能发给第二页的员工', async () => {
  await open(AnnouncementsView)
  button(i18n.global.t('announcements.create')).click(); await flushPromises()
  ;(wrapper.vm as unknown as { form: { scope: string } }).form.scope = 'bot'; await flushPromises()
  expect(choices()).toContain('老员工 (bot_200)')
})

it('接口凭证：能授权给第二页的员工', async () => {
  await open(CredentialsView)
  button(i18n.global.t('common.create')).click(); await flushPromises()
  // 选了「任务」接口组才出现授权员工的下拉。
  ;[...document.querySelectorAll<HTMLElement>('.el-select-dropdown__item')].find(el => el.textContent?.trim() === i18n.global.t('infra.scopeNames.tasks'))!.click()
  await flushPromises()
  expect(choices()).toContain('老员工 (bot_200)')
})

const notifier = () => wrapper.get('[data-test="work-task-notifier"]')
it('设置：打开页面就显示已选通知员工的名字', async () => {
  await open(SettingsView)
  expect(notifier().text()).toContain('老员工')
  expect(notifier().text()).not.toContain('b200')
  // 展开下拉只列前 50 个，不含已选的这个，名字也不能变回编号。
  await notifier().get('.el-select__wrapper').trigger('click'); await flushPromises()
  expect(list).toHaveBeenLastCalledWith(expect.objectContaining({ platform: 'feishu', keyword: '' }))
  expect(choices()).toContain('员工0')
  expect(notifier().text()).toContain('老员工')
})

it('设置：换一个通知员工后提交它的编号', async () => {
  await open(SettingsView)
  await notifier().get('.el-select__wrapper').trigger('click'); await flushPromises()
  ;[...document.querySelectorAll<HTMLElement>('.el-select-dropdown__item')].find(el => el.textContent?.trim() === '员工3')!.click()
  await flushPromises()
  expect(notifier().text()).toContain('员工3')
  await wrapper.get('[data-test="save-runtime"]').trigger('click'); await flushPromises()
  expect(settings.update).toHaveBeenCalledWith(expect.objectContaining({ work_task_notifier_bot_id: 'b3' }))
})
