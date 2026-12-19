import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { createPinia, setActivePinia } from 'pinia'
import { beforeEach, expect, it, vi } from 'vitest'
import { i18n } from '@/i18n'
import HomeView from '@/views/HomeView.vue'
import { useAuthStore } from '@/stores/auth'
import { useSeatFeedback } from '@/stores/seatFeedback'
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
    node('n2', true, 1, 20, [backend('full', 'claude', 100, 70)]),
    node('n3', false, 0, 4, [backend('gone', 'claude', 5, 5)]),
  ] as never)
  vi.mocked(statistics.get).mockResolvedValue(usage as never)
  const wrapper = mount(HomeView, { global: { plugins: [ElementPlus, i18n], stubs } })
  await flushPromises()
  // 离线节点的并发不计入。
  expect(wrapper.get('[data-test="kpi-running"] strong').text()).toBe('4')
  const slots = wrapper.findAll('[data-test="home-node-load"] .slots')
  expect(slots.map(row => row.findAll('i').length)).toEqual([4, 20, 0])
  expect(slots.map(row => row.findAll('.occupied').length)).toEqual([3, 1, 0])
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

it('only shows providers that can serve on the current seat, even when a spare is signed in', async () => {
  const ready = { installed: true, login: 'ready' }
  const active = { id: 'a', active: true, account: 'current', login: 'ready' }
  const spare = { ...active, id: 'b', active: false, account: 'spare' }
  const relay = backend('ok', 'claude', 10, 20)
  const runtime = (name: string, cap = {}, extra = {}) => ({
    ...node(name, true, 0, 4, [{ ...relay, ...extra }]),
    capabilities: { claude: { ...ready, ...cap } },
  })
  vi.mocked(runtimeNodes.list).mockResolvedValue([
    runtime('valid', { seats: [active, spare] }),
    runtime('legacy'),
    runtime('expired', { seats: [{ ...active, account: 'expired-user', token_expires_at: 1 }, spare] }),
    runtime('paused', { seats: [{ ...active, paused: true }, spare] }),
    runtime('signed-out', { login: 'required' }),
    runtime('unknown', { login: 'unknown' }),
    runtime('rejected', {}, { health_status: 'auth_fail' }),
    runtime('rejected-model', {}, { model_health: { check_kind: 'model', status: 'auth_fail', observed_at: new Date().toISOString() } }),
    runtime('disabled', {}, { is_active: false }),
    runtime('blocked', {}, { unavailable_reason: 'root_pending' }),
    runtime('exhausted', { seats: [{ ...active, quota: { exhausted_until: new Date(Date.now() + 60000).toISOString() } }] }),
    { ...runtime('offline'), online: false },
    { ...runtime('draining'), draining: true },
    { ...runtime('missing'), backends: [] },
  ] as never)
  vi.mocked(statistics.get).mockResolvedValue(usage as never)
  const wrapper = mount(HomeView, { global: { plugins: [ElementPlus, i18n], stubs } })
  await flushPromises()
  const names = wrapper.findAll('.node-name').filter(row => row.find('img').exists())
  expect(names.map(row => row.get('strong').text())).toEqual(['valid', 'legacy'])
  expect(names[0].get('img').attributes('src')).toBe('/providers/claude.svg')
  const quota = wrapper.get('[data-test="home-runtime-quota"]')
  expect(quota.text()).not.toContain('expired-user')
  expect(quota.text()).toContain('spare')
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

it('shows pending seats separately and replaces them with the reported account without reloading the dashboard', async () => {
  vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'setInterval', 'clearInterval'] })
  useAuthStore().user!.role = 'ai_committee'
  const pending = { id: 'b', label: '备份', login: 'unknown', active: false, account: '' }
  const runtime = (seats: unknown[]) => ({
    ...node('n1', true, 0, 4, [backend('ag', 'antigravity', null, null)]),
    capabilities: { antigravity: { installed: true, seats } },
  })
  vi.mocked(runtimeNodes.list).mockResolvedValueOnce([
    runtime([pending, { ...pending, id: 'a', login: 'required', label: '未授权' }, { ...pending, id: 'c', paused: true, label: '已暂停' }]),
    { ...runtime([{ ...pending, label: '私有席位' }]), visibility: 'private' },
  ] as never).mockResolvedValue([runtime([{ ...pending, login: 'ready', account: 'new@example.com', quota: null }])] as never)
  const wrapper = mount(HomeView, { global: { plugins: [ElementPlus, i18n], stubs } })
  try {
    await flushPromises()
    const group = wrapper.findAll('.account-group')[2]
    expect(group.text()).toContain('备份')
    expect(group.text()).toContain('待上报')
    expect(group.text()).toContain('待登录')
    expect(group.text()).not.toContain('已暂停')
    expect(group.text()).not.toContain('私有席位')
    expect(wrapper.get('[data-test="kpi-tight"] small').text()).toContain('共 0 个账号')
    await vi.advanceTimersByTimeAsync(10000)
    expect(group.findAll('.account').map(el => el.text())).toEqual(['new@example.com'])
    expect(group.text()).not.toContain('待上报')
    expect(group.text()).toContain('暂无额度数据')
    expect(statistics.get).toHaveBeenCalledTimes(1)
    expect(wrapper.get('[data-test="kpi-tight"] small').text()).toContain('共 1 个账号')
    await vi.advanceTimersByTimeAsync(10000)
    expect(runtimeNodes.list).toHaveBeenCalledTimes(2)
  } finally {
    wrapper.unmount()
    vi.useRealTimers()
  }
})

it('bridges a missing seat after authorization only for the current manager and node', async () => {
  useAuthStore().user!.role = 'ai_committee'
  const feedback = useSeatFeedback()
  const seat = { id: 'a', label: '刚授权', account: 'pending@example.com' }
  feedback.remember('n1', 'antigravity', seat, true)
  feedback.remember('n1', 'antigravity', { ...seat, id: 'b', account: 'removed@example.com' }, true)
  feedback.forget('n1', 'antigravity', 'b')
  vi.mocked(runtimeNodes.list).mockResolvedValue([
    node('n1', true, 0, 4, [backend('a', 'antigravity', 10, 20)]),
    node('n2', true, 0, 4, [backend('b', 'antigravity', 10, 20)]),
  ] as never)
  const wrapper = mount(HomeView, { global: { plugins: [ElementPlus, i18n], stubs } })
  await flushPromises()
  const group = wrapper.findAll('.account-group')[2]
  expect(group.text()).toContain('pending@example.com · n1')
  expect(group.text()).not.toContain('pending@example.com · n2')
  expect(group.text()).not.toContain('removed@example.com')
  expect(wrapper.get('[data-test="kpi-tight"] small').text()).toContain('共 2 个账号')
  useAuthStore().user = { ...useAuthStore().user!, id: 'another' }
  await flushPromises()
  expect(group.text()).not.toContain('pending@example.com')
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
  expect(wrapper.findAll('[data-test="home-node-load"] .el-progress')).toHaveLength(1)
  expect(wrapper.get('[data-test="home-node-load"] .el-progress').attributes('aria-valuenow')).toBe('25')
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
