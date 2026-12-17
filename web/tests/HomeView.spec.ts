import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { createPinia, setActivePinia } from 'pinia'
import { beforeEach, expect, it, vi } from 'vitest'
import { i18n } from '@/i18n'
import HomeView from '@/views/HomeView.vue'
import { useAuthStore } from '@/stores/auth'
import { runtime } from '@/api/admin'
import { runtimeNodes } from '@/api/runtimeNodes'
import { statistics } from '@/api/statistics'
import { onboarding } from '@/api/onboarding'
import { workspaceFleet } from '@/api/workspace'
vi.mock('@/api/admin', () => ({ runtime: { queue: vi.fn(), tasks: vi.fn() } }))
vi.mock('@/api/runtimeNodes', () => ({ runtimeNodes: { list: vi.fn() } }))
vi.mock('@/api/workspace', () => ({ workspaceFleet: { usage: vi.fn() } }))
vi.mock('@/api/onboarding', () => ({ onboarding: { status: vi.fn() } }))
vi.mock('@/api/statistics', async () => ({ ...await vi.importActual('@/api/statistics'), statistics: { get: vi.fn() } }))
const stubs = { RouterLink: { template: '<a><slot /></a>' } }
const usage = { start: '2026-09-01', end: '2026-09-13', timezone: 'Asia/Shanghai', total: { cost_usd: null, cost_usd_measured: 0, messages: 27, input_tokens: 900, output_tokens: 100 }, daily: [{ day: '2026-09-01', messages: 27, input_tokens: 900, output_tokens: 100 }] }
const backend = (id: string, provider: string, pct5h: number | null, pct7d: number | null, extra = {}) => ({
  id, model_provider: provider, is_active: true, unavailable_reason: null, account: `${id}@example.com`, bot_count: 3,
  rate_limit_5h_used_pct: pct5h, rate_limit_5h_resets_at: null, rate_limit_7d_used_pct: pct7d, rate_limit_7d_resets_at: null, rate_limit_probed_at: null, health_status: 'healthy', ...extra,
})
const node = (name: string, online: boolean, calls: number, max: number, backends: unknown[]) => ({
  id: name, name, online, is_active: true, draining: false, active_calls: calls, max_concurrent: max, capabilities: { claude: { installed: true } }, backends,
})
beforeEach(() => { setActivePinia(createPinia()); vi.resetAllMocks(); useAuthStore().user = { id: 'u', role: 'member', display_name: 'User' } as never })

it('shows global runtime health: concurrency, tight quota first, daily tokens', async () => {
  vi.mocked(runtimeNodes.list).mockResolvedValue([
    node('n1', true, 3, 4, [backend('ok', 'claude', 10, 20), backend('hot', 'codex', 85, 40)]),
    node('n2', true, 1, 4, [backend('full', 'claude', 100, 70)]),
    node('n3', false, 0, 4, [backend('gone', 'claude', 5, 5)]),
  ] as never)
  vi.mocked(statistics.get).mockResolvedValue(usage as never)
  const wrapper = mount(HomeView, { global: { plugins: [ElementPlus, i18n], stubs } })
  await flushPromises()
  // 离线节点的并发不计入。
  expect(wrapper.get('[data-test="kpi-running"] strong').text()).toBe('4')
  expect(wrapper.get('[data-test="kpi-nodes"] strong').text()).toBe('2')
  expect(wrapper.get('[data-test="kpi-tight"] strong').text()).toBe('2')
  expect(wrapper.text()).toContain(i18n.global.t('statistics.unknown'))
  const panel = wrapper.get('[data-test="home-runtime-quota"]')
  expect(panel.get('h3').text()).toBe(i18n.global.t('home.quota.title'))
  const groups = panel.findAll('.account-group')
  expect(groups.map(group => group.get('h4').text())).toEqual(['Claude', 'GPT', 'Antigravity', 'OpenCode'])
  // 组内按紧张程度排序，离线节点不列出，空分组保留。
  expect(groups[0].findAll('.account').map(el => el.text())).toEqual(['full@example.com', 'ok@example.com'])
  expect(groups[1].get('.account').text()).toBe('hot@example.com')
  expect(groups[2].text()).toContain(i18n.global.t('home.quota.empty'))
  expect(groups[3].text()).toContain(i18n.global.t('home.quota.empty'))
  expect(wrapper.get('[data-test="home-usage-trend"] .col').attributes('title')).toBe('2026-09-01: 1,000')
  // 普通成员不请求运行状态和工作目录占用。
  expect(runtime.queue).not.toHaveBeenCalled()
  expect(runtime.tasks).not.toHaveBeenCalled()
  expect(workspaceFleet.usage).not.toHaveBeenCalled()
  expect(wrapper.find('[data-test="home-active-tasks"]').exists()).toBe(false)
  expect(wrapper.text()).not.toContain(i18n.global.t('menu.skillApprovals'))
  wrapper.unmount()
})

it('excludes private runtimes before grouping accounts and shows 7 days before 5 hours', async () => {
  vi.mocked(runtimeNodes.list).mockResolvedValue([
    { ...node('private', true, 0, 4, [backend('hidden', 'claude', 100, 90), backend('shared', 'codex', 98, 95)]), visibility: 'private' },
    { ...node('public', true, 0, 4, [backend('shared', 'codex', 12, 34)]), visibility: 'all' },
    { ...node('admins', true, 0, 4, [backend('admin', 'claude', 20, null)]), visibility: 'admins' },
  ] as never)
  vi.mocked(statistics.get).mockResolvedValue(usage as never)
  const wrapper = mount(HomeView, { global: { plugins: [ElementPlus, i18n], stubs } })
  await flushPromises()
  const panel = wrapper.get('[data-test="home-runtime-quota"]')
  expect(panel.findAll('.account').map(el => el.text())).toEqual(['admin@example.com', 'shared@example.com'])
  expect(wrapper.get('[data-test="kpi-tight"] strong').text()).toBe('0')
  expect(wrapper.get('[data-test="kpi-nodes"] strong').text()).toBe('3')
  const gpt = panel.findAll('.account-group')[1]
  expect(gpt.findAll('.head span').slice(0, 2).map(el => el.text())).toEqual(['7天', '5小时'])
  expect(gpt.findAll('.cell-label').map(el => el.text())).toEqual(['7天', '5小时'])
  expect(gpt.findAll('.quota-pct').map(el => el.text())).toEqual(['34%', '12%'])
  wrapper.unmount()
})

it('counts each account once per provider and shows the quota of each usable seat', async () => {
  const seat = { active: false, login: 'ready', account: 'spare@example.com', quota: { rate_limit_5h_used_pct: 0, rate_limit_7d_used_pct: 80 } }
  vi.mocked(runtimeNodes.list).mockResolvedValue([
    node('n1', true, 0, 4, [backend('shared', 'claude', 100, 10), backend('shared', 'codex', 45, 11)]),
    {
      ...node('n2', true, 0, 4, [backend('other', 'claude', 98, 90)]),
      capabilities: { claude: { installed: true, seats: [
        { ...seat, id: 'a', active: true, account: ' SHARED@example.com ', quota: { rate_limit_5h_used_pct: 23, rate_limit_probed_at: '2026-12-10T12:00:00Z' } },
        { ...seat, id: 'b' },
        { ...seat, id: 'c', paused: true, account: 'paused@example.com' },
        { ...seat, id: 'd', login: 'required', account: 'signed-out@example.com' },
      ] } },
    },
    node('n3', true, 0, 4, [backend('go', 'opencode', 4, null), backend('ag', 'antigravity', null, null)]),
    node('n4', true, 0, 4, [backend('go2', 'opencode', 34, null, { account: 'go@example.com' })]),
  ] as never)
  vi.mocked(statistics.get).mockResolvedValue(usage as never)
  const wrapper = mount(HomeView, { global: { plugins: [ElementPlus, i18n], stubs } })
  await flushPromises()
  const groups = wrapper.findAll('.account-group')
  expect(groups[0].findAll('.account').map(el => el.text())).toEqual(['spare@example.com', 'SHARED@example.com'])
  expect(groups[0].findAll('.quota-pct').map(el => el.text())).toEqual(['80%', '0%', '23%'])
  expect(groups[1].get('.account').text()).toBe('shared@example.com')
  expect(groups[2].text()).toContain(i18n.global.t('home.level.unknown'))
  expect(groups[2].find('.quota-pct').exists()).toBe(false)
  expect(groups[3].findAll('.account').map(el => el.text())).toEqual(['go@example.com · n4', 'go@example.com · n3'])
  expect(wrapper.get('[data-test="kpi-tight"] strong').text()).toBe('1')
  expect(wrapper.get('[data-test="kpi-tight"] small').text()).toBe(i18n.global.t('home.tightHint', { n: 6, exhausted: 0 }))
  wrapper.unmount()
})

it('platform admins see running tasks, workspace usage and node disk', async () => {
  useAuthStore().user = { id: 'u', role: 'platform_admin', display_name: 'User' } as never
  vi.mocked(onboarding.status).mockResolvedValue({ completed_at: '2026-12-01T00:00:00+00:00' } as never)
  vi.mocked(runtimeNodes.list).mockResolvedValue([node('n1', true, 1, 4, [backend('ok', 'claude', 10, 20)])] as never)
  vi.mocked(statistics.get).mockResolvedValue(usage as never)
  vi.mocked(runtime.queue).mockResolvedValue({ queued: { normal: 2, fast: 1 }, claimed: 0, running: 1, outbox_pending: 0, outbox_failed: 663, streams_active: 0 })
  vi.mocked(runtime.tasks).mockResolvedValue([{ id: 1, bot_id: 'b1', bot_name: 'Demo Bot', kind: 'chat', status: 'running', started_at: new Date(Date.now() - 45 * 60000).toISOString(), claimed_at: null }] as never)
  vi.mocked(workspaceFleet.usage).mockResolvedValue({ items: [{ bot_id: 'b1', bot_key: 'demo', bot_name: 'Demo Bot', relay_name: 'n1 / claude', working_dir: '/w', measured_at: '2026-12-14T00:00:00Z', warnings: ['stale_worktrees'], usage: { bytes: 2 * 1024 ** 3, disk: { total: 100 * 1024 ** 3, free: 25 * 1024 ** 3 } } }], limits: {} } as never)
  const wrapper = mount(HomeView, { global: { plugins: [ElementPlus, i18n], stubs } })
  await flushPromises()
  expect(runtime.tasks).toHaveBeenCalledWith({ status: 'active', limit: 200 })
  expect(wrapper.get('[data-test="kpi-running"]').text()).toContain(i18n.global.t('home.queued', { n: 3 }))
  expect(wrapper.get('[data-test="home-active-tasks"]').text()).toContain('Demo Bot')
  expect(wrapper.get('[data-test="home-active-tasks"] .elapsed').classes()).toContain('long')
  expect(wrapper.get('[data-test="home-workspace-space"]').text()).toContain('2.0 GB')
  expect(wrapper.get('[data-test="home-node-load"]').text()).toContain('25%')
  // 累计的发送失败数不再当「需要关注」放在首页。
  expect(wrapper.text()).not.toContain('663')
  wrapper.unmount()
})

it('isolates request failures without presenting a failed count as zero', async () => {
  vi.mocked(runtimeNodes.list).mockRejectedValue(new Error('nodes unavailable'))
  vi.mocked(statistics.get).mockRejectedValue(new Error('usage unavailable'))
  const wrapper = mount(HomeView, { global: { plugins: [ElementPlus, i18n], stubs: { RouterLink: true } } })
  await flushPromises()
  expect(wrapper.text()).toContain('nodes unavailable')
  expect(wrapper.text()).toContain('usage unavailable')
  expect(wrapper.get('[data-test="kpi-running"] strong').text()).toBe('—')
  expect(wrapper.text()).not.toContain('$0')
  wrapper.unmount()
})

it.each([
  ['platform_admin', null, true],
  ['platform_admin', '2026-12-01T00:00:00+00:00', false],
  ['member', null, false],
])('onboarding banner for %s with completed_at %s: %s', async (role, completedAt, shown) => {
  useAuthStore().user = { id: 'u', role, display_name: 'User' } as never
  vi.mocked(runtimeNodes.list).mockResolvedValue([] as never)
  vi.mocked(statistics.get).mockRejectedValue(new Error('x'))
  vi.mocked(onboarding.status).mockResolvedValue({ completed_at: completedAt } as never)
  const wrapper = mount(HomeView, { global: { plugins: [ElementPlus, i18n], stubs: { RouterLink: { template: '<a><slot /></a>' } } } })
  await flushPromises()
  expect(wrapper.find('[data-test="onboarding-banner"]').exists()).toBe(shown)
  if (role === 'member') expect(onboarding.status).not.toHaveBeenCalled()
  wrapper.unmount()
})
