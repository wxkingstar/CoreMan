import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { createPinia, setActivePinia } from 'pinia'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
vi.mock('@/api/admin', () => ({ runtime: { queue: vi.fn(), tasks: vi.fn() } }))
vi.mock('@/api/runtimeNodes', () => ({ runtimeNodes: { list: vi.fn() } }))
vi.mock('@/api/workspace', () => ({ workspaceFleet: { usage: vi.fn() } }))
vi.mock('@/api/onboarding', () => ({ onboarding: { status: vi.fn() } }))
vi.mock('@/api/statistics', async () => ({ ...await vi.importActual('@/api/statistics'), statistics: { get: vi.fn() } }))
import { runtime } from '@/api/admin'
import { onboarding } from '@/api/onboarding'
import { runtimeNodes } from '@/api/runtimeNodes'
import { statistics } from '@/api/statistics'
import { workspaceFleet } from '@/api/workspace'
import { i18n } from '@/i18n'
import { useAuthStore } from '@/stores/auth'
import HomeView from '@/views/HomeView.vue'

const usage = (cost: number | null) => ({
  start: '2026-09-01', end: '2026-09-13', timezone: 'Asia/Shanghai', daily: [],
  total: { cost_usd: cost, cost_usd_measured: 26, messages: 27, input_tokens: 900, output_tokens: 100 },
})
const node = (name: string, extra = {}) => ({
  id: name, name, online: true, is_active: true, draining: false, active_calls: 0, max_concurrent: 4, capabilities: {}, backends: [], ...extra,
})
const tasks = (count: number) => Array.from({ length: count }, (_, i) => ({
  id: i + 1, bot_id: `b${i + 1}`, bot_name: `Demo ${i + 1}`, kind: 'chat', status: 'running', claimed_at: null,
  started_at: new Date(Date.UTC(2026, 8, 13, 0, i)).toISOString(),
}))

let wrapper: VueWrapper
async function render(role: string) {
  useAuthStore().user = { id: 'u', role, display_name: 'User' } as never
  wrapper = mount(HomeView, { global: { plugins: [ElementPlus, i18n], stubs: { RouterLink: { props: ['to'], template: '<a :href="to"><slot /></a>' }, HomeFilms: true } } })
  await flushPromises()
}

beforeEach(() => {
  setActivePinia(createPinia()); vi.resetAllMocks()
  vi.mocked(runtimeNodes.list).mockResolvedValue([])
  vi.mocked(statistics.get).mockResolvedValue(usage(null) as never)
  vi.mocked(runtime.queue).mockResolvedValue({ queued: { normal: 2, fast: 1 }, claimed: 0, running: 1, outbox_pending: 0, outbox_failed: 0, streams_active: 0 })
  vi.mocked(runtime.tasks).mockResolvedValue(tasks(1) as never)
  vi.mocked(workspaceFleet.usage).mockResolvedValue({ items: [], limits: {} } as never)
  vi.mocked(onboarding.status).mockResolvedValue({ completed_at: '2026-09-01T00:00:00Z' } as never)
})
afterEach(() => wrapper.unmount())

// 组长和 AI 委员会要看得到自己团队是不是卡住了；工作目录占用只有平台管理员能读，不能去请求。
it.each(['team_lead', 'ai_committee'])('shows running tasks and the queue to %s, without workspace usage', async (role) => {
  await render(role)
  expect(runtime.tasks).toHaveBeenCalledWith({ status: 'active', limit: 200 })
  expect(wrapper.get('[data-test="home-active-tasks"]').text()).toContain('Demo 1')
  expect(wrapper.get('[data-test="kpi-running"]').text()).toContain('排队 3')
  expect(workspaceFleet.usage).not.toHaveBeenCalled()
  expect(wrapper.find('[data-test="home-workspace-space"]').exists()).toBe(false)
})

it.each([
  [1234.5, '$1,235'],
  [0, '$0'],
  [null, i18n.global.t('statistics.unknown')],
])('shows a cost of %s as %s', async (cost, text) => {
  vi.mocked(statistics.get).mockResolvedValue(usage(cost) as never)
  await render('member')

  expect(wrapper.get('[data-test="kpi-cost"] strong').text()).toBe(text)
})

describe('labels an administrator judges by', () => {
  it('lists the 8 longest running tasks and says how many more there are', async () => {
    vi.mocked(runtime.tasks).mockResolvedValue(tasks(10).reverse() as never)
    await render('platform_admin')
    const panel = wrapper.get('[data-test="home-active-tasks"]')
    expect(panel.findAll('.bot').map(el => el.text())).toEqual(tasks(8).map(task => task.bot_name))
    expect(panel.get('.more-row').text()).toBe('另有 2 个，去运行状态页查看')
    expect(panel.get('.more-row a').attributes('href')).toBe('/runtime')
  })

  it('does not promise more tasks when all of them are listed', async () => {
    vi.mocked(runtime.tasks).mockResolvedValue(tasks(8) as never)
    await render('platform_admin')
    expect(wrapper.findAll('[data-test="home-active-tasks"] .task-row')).toHaveLength(8)
    expect(wrapper.find('[data-test="home-active-tasks"] .more-row').exists()).toBe(false)
  })

  it('marks nodes that are offline or draining', async () => {
    vi.mocked(runtimeNodes.list).mockResolvedValue([
      node('ok'), node('leaving', { draining: true }), node('gone', { online: false }), node('gone-too', { online: false, draining: true }),
    ] as never)
    await render('member')
    const labels = wrapper.findAll('[data-test="home-node-load"] .node-row')
      .map(row => [row.get('strong').text(), ...row.findAll('.el-tag').map(tag => tag.text())])
    expect(labels).toEqual([['ok'], ['leaving', '排空中'], ['gone', '离线'], ['gone-too', '离线']])
  })

  it('puts every workspace warning next to the employee it is about', async () => {
    const item = (bot: string, warnings: string[]) => ({
      bot_id: bot, bot_key: bot, bot_name: bot, relay_name: 'n1 / claude', measured_at: '2026-09-13T00:00:00Z', warnings, usage: { bytes: 1024 },
    })
    vi.mocked(workspaceFleet.usage).mockResolvedValue({
      items: [item('full', ['over_direct', 'over_relay']), item('close', ['near_relay', 'stale_worktrees', 'partial']), item('fine', [])], limits: {},
    } as never)
    await render('platform_admin')
    const rows = wrapper.findAll('[data-test="home-workspace-space"] .space-row')
    expect(rows.map(row => row.findAll('.el-tag').map(tag => tag.text()))).toEqual([
      ['超直连上限', '超中转上限'], ['接近上限', '有闲置 worktree', '没量完'], [],
    ])
    // 超了上限换不了运行时，和只是提醒的要一眼分得开。
    expect(rows[0].findAll('.el-tag--danger')).toHaveLength(2)
    expect(rows[1].findAll('.el-tag--danger')).toHaveLength(0)
  })

  // 只有管理员管席位：别的人看到「待上报」也做不了什么，不给他们显示。
  it.each([
    ['ai_committee', '邮箱待上报'], ['platform_admin', '邮箱待上报'], ['member', '没读到'],
  ])('tells %s about a signed-in seat that has not reported its account: %s', async (role, label) => {
    const backend = { id: 'r1', model_provider: 'claude', is_active: true, unavailable_reason: null, account: '', health_status: 'healthy' }
    const seat = { id: 'a', label: '备用', active: true, login: 'ready', account: '' }
    vi.mocked(runtimeNodes.list).mockResolvedValue([node('n1', { backends: [backend], capabilities: { claude: { installed: true, login: 'ready', seats: [seat] } } })] as never)
    await render(role)
    const row = wrapper.get('[data-test="home-runtime-quota"] .quota-row:not(.head)')
    expect(row.get('.account').text()).toBe('n1 · 备用')
    expect(row.get('.el-tag').text()).toBe(label)
    // 已经登录能用，账号数里要算上它。
    expect(wrapper.get('[data-test="kpi-tight"] small').text()).toBe(i18n.global.t('home.tightHint', { n: 1, exhausted: 0 }))
  })
})
