import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
vi.mock('@/stores/auth', () => ({ useAuthStore: () => ({ user: { role: 'member' } }) }))
vi.mock('@/api/statistics', async () => {
  const actual = await vi.importActual('@/api/statistics')
  return { ...actual, statistics: { get: vi.fn(), prices: vi.fn() } }
})
import { statistics } from '@/api/statistics'
import StatisticsView from '@/views/StatisticsView.vue'
import { i18n } from '@/i18n'
import { setDisplayZone } from '@/utils/displayZone'

beforeEach(() => setDisplayZone('Asia/Shanghai'))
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

it('offers 7, 30 and 90 day ranges and follows the time zone chosen in the top bar', async () => {
  vi.stubGlobal('ResizeObserver', class { observe() {} disconnect() {} })
  vi.useFakeTimers({ toFake: ['Date'], now: new Date('2026-09-20T02:00:00Z') })
  try {
    const base = { timezone: '', total: { messages: 0, users: 0, bots: 0, cost_usd: null, cost_usd_measured: 0 }, daily: [], by_bot: [], by_user: [] }
    vi.mocked(statistics.get).mockReset()
    vi.mocked(statistics.get).mockImplementation(async params => ({ ...base, start: params?.start ?? '2026-09-01', end: params?.end ?? '2026-09-02' }) as never)
    const wrapper = mount(StatisticsView, { global: { plugins: [ElementPlus, i18n] }, attachTo: document.body })
    await flushPromises()
    expect(wrapper.find('.statistics-filters .el-select').exists()).toBe(false)
    const click = async (label: string) => { await wrapper.get(`.statistics-filters button[aria-label="${label}"]`).trigger('click'); await flushPromises() }
    const last = () => vi.mocked(statistics.get).mock.lastCall?.[0]
    await click('过去 7 天')
    expect(last()).toEqual({ start: '2026-09-14', end: '2026-09-20', timezone: 'Asia/Shanghai' })
    await click('过去 30 天')
    expect(last()).toEqual({ start: '2026-08-22', end: '2026-09-20', timezone: 'Asia/Shanghai' })
    await click('过去 90 天')
    expect(last()).toEqual({ start: '2026-06-23', end: '2026-09-20', timezone: 'Asia/Shanghai' })
    setDisplayZone('America/New_York')
    await flushPromises()
    expect(last()).toEqual({ start: '2026-06-23', end: '2026-09-20', timezone: 'America/New_York' })
    // 此刻纽约还是 9 月 19 日。
    await click('过去 7 天')
    expect(last()).toEqual({ start: '2026-09-13', end: '2026-09-19', timezone: 'America/New_York' })
    // 加载途中切时区：这次结束后按新时区再取一次。
    let finish: (value: never) => void = () => {}
    vi.mocked(statistics.get).mockImplementationOnce(() => new Promise((resolve) => { finish = resolve }))
    await click('过去 7 天')
    setDisplayZone('Asia/Shanghai')
    await flushPromises()
    finish({ ...base, start: '2026-09-13', end: '2026-09-19' } as never)
    await flushPromises()
    expect(last()).toMatchObject({ timezone: 'Asia/Shanghai' })
    wrapper.unmount()
  } finally { vi.useRealTimers() }
})

it('gives the top three of both rankings gold, silver and bronze medals and plain numbers after that', async () => {
  vi.stubGlobal('ResizeObserver', class { observe() {} disconnect() {} })
  const row = { messages: 1, users: 1, bots: 1, cost_usd: null, cost_usd_measured: 0, tokens: 10 }
  const rows = ['A', 'B', 'C', 'D'].map(name => ({ ...row, id: name, name }))
  vi.mocked(statistics.get).mockReset()
  vi.mocked(statistics.get).mockResolvedValue({ timezone: 'Asia/Shanghai', start: '2026-09-01', end: '2026-09-02', total: row, daily: [], by_user: rows, by_bot: rows.slice(0, 2) } as never)
  const wrapper = mount(StatisticsView, { global: { plugins: [ElementPlus, i18n] }, attachTo: document.body })
  await flushPromises()
  const medals = () => wrapper.get('.el-tab-pane:not([style*="display: none"])').findAll('.rank-medal').map(m => m.classes()[1])
  expect(medals()).toEqual(['gold', 'silver', 'bronze'])
  expect(wrapper.get('.rank-number').text()).toBe('4')
  await wrapper.findAll('.el-tabs__item')[1].trigger('click')
  expect(medals()).toEqual(['gold', 'silver'])
  wrapper.unmount()
})
