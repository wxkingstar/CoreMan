import { flushPromises, mount, RouterLinkStub, type VueWrapper } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { createPinia, setActivePinia } from 'pinia'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type { Component } from 'vue'

vi.mock('@/api/admin', () => ({
  users: { list: vi.fn(), patch: vi.fn() },
  teams: { list: vi.fn() },
  departments: { tree: vi.fn() },
  platformApps: { list: vi.fn(), runs: vi.fn() },
  syncRuns: { get: vi.fn() },
  auditLogs: { list: vi.fn() },
  chatLogs: { list: vi.fn(), get: vi.fn(), stats: vi.fn() },
  bots: { list: vi.fn() },
}))
vi.mock('@/api/autoSwitch', () => ({ autoSwitch: { list: vi.fn(), gates: vi.fn(), pending: vi.fn() } }))

import { auditLogs, bots, chatLogs, platformApps, teams, users } from '@/api/admin'
import { autoSwitch } from '@/api/autoSwitch'
import { i18n } from '@/i18n'
import { useAuthStore } from '@/stores/auth'
import AuditLogsView from '@/views/AuditLogsView.vue'
import AutoSwitchEventsView from '@/views/AutoSwitchEventsView.vue'
import ChatLogsView from '@/views/ChatLogsView.vue'
import PlatformAppsView from '@/views/PlatformAppsView.vue'
import UsersView from '@/views/UsersView.vue'
import { clearSelect, pickOption } from './elementSelect'

let wrapper: VueWrapper

const formItem = (label: string) => wrapper.findAllComponents({ name: 'ElFormItem' }).find((i) => i.props('label') === i18n.global.t(label))!
const type = (label: string, value: string) => formItem(label).get('input').setValue(value)
const pick = (label: string, value: string) => pickOption(formItem(label).getComponent({ name: 'ElSelect' }), value)

async function press(label: string) {
  await wrapper.findAll('.el-form button').find((b) => b.text() === i18n.global.t(label))!.trigger('click')
  await flushPromises()
}

async function goToPage(page: number) {
  await wrapper.findAll('.el-pager .number').find((n) => n.text() === String(page))!.trigger('click')
  await flushPromises()
}

const setPageSize = (size: number) => pickOption(wrapper.getComponent({ name: 'ElPagination' }).getComponent({ name: 'ElSelect' }), size)
const currentPage = () => wrapper.get('.el-pager .is-active').text()

async function open(view: Component) {
  wrapper = mount(view, { global: { plugins: [ElementPlus, i18n], stubs: { RouterLink: RouterLinkStub } }, attachTo: document.body })
  await flushPromises()
}

const empty = { items: [], total: 0, page: 1, per_page: 50 } as never

beforeEach(() => {
  setActivePinia(createPinia())
  useAuthStore().user = { id: 'me', login_name: 'ops', display_name: 'Ops', role: 'platform_admin', locale: 'zh', email: null, avatar_url: null, source: 'sync', team_id: null }
  for (const api of [users, platformApps, auditLogs, chatLogs, autoSwitch]) {
    vi.mocked(api.list).mockReset().mockResolvedValue({ items: [], total: 120, page: 1, per_page: 50 } as never)
  }
  vi.mocked(teams.list).mockResolvedValue([{ id: 't1', slug: 'a', name_zh: '甲', name_ja: null, name_en: null, sort_order: 0, enabled: true, is_default: false, member_count: 0, rules: [] }])
  vi.mocked(bots.list).mockResolvedValue(empty)
  vi.mocked(autoSwitch.gates).mockRejectedValue(new Error('unused'))
  vi.mocked(autoSwitch.pending).mockResolvedValue({ items: [] })
})
afterEach(() => wrapper.unmount())

const noUserFilter = { keyword: '', team_id: null, role: null, status: null, unassigned: false }
// blank 是没有筛选时随请求带上的内容：用户页和平台应用页原样带空值，其余三页去掉空值。
const PAGES: { name: string; view: Component; api: { list: unknown }; blank: object; filter: object; choose: () => Promise<unknown> }[] = [
  { name: 'users', view: UsersView, api: users, blank: noUserFilter, filter: { ...noUserFilter, keyword: 'demo' }, choose: () => type('users.keyword', 'demo') },
  { name: 'platform apps', view: PlatformAppsView, api: platformApps, blank: { platform: null }, filter: { platform: 'feishu' }, choose: () => pick('apps.platform', 'feishu') },
  { name: 'audit logs', view: AuditLogsView, api: auditLogs, blank: {}, filter: { actor: 'demo' }, choose: () => type('audit.actor', 'demo') },
  { name: 'chat logs', view: ChatLogsView, api: chatLogs, blank: { all_time: false }, filter: { all_time: false, user: 'demo' }, choose: () => type('chatLogs.user', 'demo') },
  { name: 'auto switch events', view: AutoSwitchEventsView, api: autoSwitch, blank: {}, filter: { outcome: 'failed' }, choose: () => pick('autoSwitch.outcome', 'failed') },
]

describe.each(PAGES)('$name list', ({ view, api, blank, filter, choose }) => {
  const last = () => vi.mocked(api.list as () => unknown).mock.lastCall as unknown[]
  beforeEach(() => open(view))

  it('loads the page that was clicked', async () => {
    expect(last()).toEqual([{ page: 1, per_page: 50, ...blank }])
    await goToPage(2)
    expect(last()).toEqual([{ page: 2, per_page: 50, ...blank }])
    expect(currentPage()).toBe('2')
  })

  // 停在后面几页时搜索：结果可能只有一页，不回第 1 页就会看到空列表。
  it('goes back to the first page when searching', async () => {
    await goToPage(2)
    await choose()
    await press('common.search')
    expect(last()).toEqual([{ page: 1, per_page: 50, ...filter }])
    expect(currentPage()).toBe('1')
  })

  it('goes back to the first page when the page size changes', async () => {
    await goToPage(2)
    await setPageSize(100)
    expect(last()).toEqual([{ page: 1, per_page: 100, ...blank }])
    expect(currentPage()).toBe('1')
    // 120 条按每页 100 条只剩两页。
    expect(wrapper.findAll('.el-pager .number').map((n) => n.text())).toEqual(['1', '2'])
  })

  it('clears the filters and the page on reset', async () => {
    await choose()
    await press('common.search')
    await goToPage(2)
    expect(last()).toEqual([{ page: 2, per_page: 50, ...filter }])
    await press('common.reset')
    expect(last()).toEqual([{ page: 1, per_page: 50, ...blank }])
  })
})

// 最近一次同步是逐个应用另取的，翻页后也要取。
it('shows the latest sync of the apps on the next page', async () => {
  vi.mocked(platformApps.list).mockImplementation(async (q) => ({
    items: [{ id: `p${q!.page}`, name: `demo-app-${q!.page}`, platform: 'wecom', capabilities: ['contact_sync'], enabled: true, version: 1 }],
    total: 120, page: q!.page, per_page: 50,
  }) as never)
  vi.mocked(platformApps.runs).mockImplementation(async (id) => [{ id: 1, status: id === 'p2' ? 'failed' : 'success', started_at: '2026-09-01T00:00:00Z', finished_at: null }] as never)
  await open(PlatformAppsView)
  await goToPage(2)
  const table = wrapper.get('.el-table').text()
  expect(table).toContain('demo-app-2')
  expect(table).toContain(i18n.global.t('apps.runStatus.failed'))
})

describe('users list filters', () => {
  beforeEach(() => open(UsersView))
  const last = () => vi.mocked(users.list).mock.lastCall![0]

  it('filters by team, role, status and unassigned, and drops a cleared filter', async () => {
    await pick('users.team', 't1')
    await pick('users.role', 'team_lead')
    await pick('users.status', 'disabled')
    await press('common.search')
    expect(last()).toEqual({ page: 1, per_page: 50, ...noUserFilter, team_id: 't1', role: 'team_lead', status: 'disabled' })
    await clearSelect(formItem('users.team').getComponent({ name: 'ElSelect' }))
    await formItem('users.unassigned').getComponent({ name: 'ElSwitch' }).trigger('click')
    await press('common.search')
    expect(last()).toEqual({ page: 1, per_page: 50, ...noUserFilter, role: 'team_lead', status: 'disabled', unassigned: true })
  })

  it('searches when Enter is pressed in the keyword box', async () => {
    await type('users.keyword', 'demo')
    await formItem('users.keyword').get('input').trigger('keyup.enter')
    await flushPromises()
    expect(last()).toEqual({ page: 1, per_page: 50, ...noUserFilter, keyword: 'demo' })
  })
})
