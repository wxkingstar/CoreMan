import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { afterEach, expect, it, vi } from 'vitest'
vi.mock('@/stores/auth', () => ({ useAuthStore: () => ({ user: { role: 'member' } }) }))
vi.mock('@/api/statistics', async () => {
  const actual = await vi.importActual('@/api/statistics')
  return { ...actual, statistics: { get: vi.fn(), prices: vi.fn() } }
})
import { statistics } from '@/api/statistics'
import StatisticsView from '@/views/StatisticsView.vue'
import { i18n } from '@/i18n'

afterEach(() => vi.unstubAllGlobals())

it('labels missing costs as unmeasured and hides price management from members', async () => {
  let resize: ResizeObserverCallback | undefined
  const disconnect = vi.fn()
  vi.stubGlobal('ResizeObserver', class {
    constructor(private callback: ResizeObserverCallback) {}
    observe(target: Element) { if (target.classList.contains('chart')) resize = this.callback }
    disconnect = disconnect
  })
  vi.mocked(statistics.get).mockResolvedValue({ start: '2026-09-01', end: '2026-09-02', timezone: 'Asia/Shanghai', total: { messages: 2, users: 1, bots: 1, cost_usd: null, cost_usd_measured: 0, input_tokens: 10, input_tokens_measured: 1 }, daily: [{ day: '2026-09-01', messages: 2, users: 1, bots: 1, input_tokens: 1200000, output_tokens: 300000, cache_read_tokens: null, cache_creation_tokens: 0 }, { day: '2026-09-02', messages: 1, users: 1, bots: 1 }], by_bot: [{ id: 'b1', name: 'bot-row', tokens: 987654, messages: 9 }], by_user: [{ id: 'u1', name: 'Alice', avatar_url: 'https://example.com/a.png', tokens: 123456, messages: 2, bots: 1, cost_usd: null, cost_usd_measured: 0 }] } as never)
  const wrapper = mount(StatisticsView, { global: { plugins: [ElementPlus, i18n] }, attachTo: document.body })
  await flushPromises()
  expect(wrapper.text()).toContain('未计量')
  expect(wrapper.text()).toContain('已计量 0 / 2 条')
  expect(wrapper.text()).not.toContain('$0')
  expect(statistics.prices).not.toHaveBeenCalled()
  // 用户排行排在第一个并默认展开，显示圆形头像和 Token 合计。
  expect(wrapper.findAll('.el-tabs__item').map(tab => tab.text())).toEqual(['用户排行', 'AI 员工排行'])
  expect(wrapper.get('.el-tab-pane:not([style*="display: none"])').text()).toContain('Alice')
  expect(wrapper.get('.user-cell .el-avatar--circle img').attributes('src')).toBe('https://example.com/a.png')
  expect(wrapper.text()).toContain('123,456')
  await wrapper.findAll('.el-tabs__item')[1].trigger('click')
  const bots = wrapper.get('.el-tab-pane:not([style*="display: none"])')
  expect(bots.text()).toContain('Token 合计')
  expect(bots.get('.tokens').text()).toBe('987,654')
  expect(wrapper.get('svg[role=img]').attributes('aria-label')).toBe('每日使用趋势')
  // 趋势图默认按每日 Token 合计（四类相加，未计量按 0），纵轴用紧凑数字。
  expect(wrapper.get('.trend-panel .el-radio-button.is-active').text()).toBe('Token 合计')
  expect(wrapper.findAll('svg[role=img] rect title').map(node => node.text())).toEqual(['2026-09-01: 1,500,000', '2026-09-02: 0'])
  expect(wrapper.findAll('svg[role=img] .axis-label').map(node => node.text())).toContain('200万')
  resize?.([{ contentRect: { width: 1100 } } as ResizeObserverEntry], {} as ResizeObserver)
  await flushPromises()
  expect(wrapper.get('svg[role=img]').attributes('viewBox')).toBe('0 0 1100 260')
  wrapper.unmount()
  expect(disconnect).toHaveBeenCalled()
})

it('loads today in the selected timezone and draws hourly bars for a single day', async () => {
  vi.stubGlobal('ResizeObserver', class { observe() {} disconnect() {} })
  const base = { timezone: 'Asia/Shanghai', total: { messages: 0, users: 0, bots: 0, cost_usd: null, cost_usd_measured: 0 }, daily: [], by_bot: [], by_user: [] }
  vi.mocked(statistics.get).mockReset()
  vi.mocked(statistics.get).mockResolvedValueOnce({ ...base, start: '2026-09-01', end: '2026-09-02' } as never)
  const wrapper = mount(StatisticsView, { global: { plugins: [ElementPlus, i18n] }, attachTo: document.body })
  await flushPromises()
  const today = new Intl.DateTimeFormat('en-CA', { timeZone: 'Asia/Shanghai', year: 'numeric', month: '2-digit', day: '2-digit' }).format(new Date())
  vi.mocked(statistics.get).mockResolvedValueOnce({ ...base, start: today, end: today, hourly: [{ hour: 9, messages: 3, users: 1, bots: 1, input_tokens: 100, output_tokens: 20, cache_read_tokens: null, cache_creation_tokens: 0 }] } as never)
  await wrapper.get('.statistics-filters button[aria-label="今日使用情况"]').trigger('click')
  await flushPromises()
  expect(vi.mocked(statistics.get).mock.lastCall?.[0]).toMatchObject({ start: today, end: today })
  expect(wrapper.get('.trend-heading h3').text()).toBe('每小时使用趋势')
  const titles = wrapper.findAll('svg[role=img] rect title').map(node => node.text())
  expect(titles).toHaveLength(24)
  expect(titles[9]).toBe(`${today} 09:00: 120`)
  // 昨日：所选时区的前一天，同样按小时画。
  const yesterday = new Date(Date.parse(today) - 86400000).toISOString().slice(0, 10)
  vi.mocked(statistics.get).mockResolvedValueOnce({ ...base, start: yesterday, end: yesterday, hourly: [] } as never)
  await wrapper.get('.statistics-filters button[aria-label="昨日使用情况"]').trigger('click')
  await flushPromises()
  expect(vi.mocked(statistics.get).mock.lastCall?.[0]).toMatchObject({ start: yesterday, end: yesterday })
  expect(wrapper.findAll('svg[role=img] rect title')).toHaveLength(24)
  wrapper.unmount()
})
