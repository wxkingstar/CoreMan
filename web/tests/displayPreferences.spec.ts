import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { createPinia, setActivePinia } from 'pinia'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { createMemoryHistory, createRouter } from 'vue-router'

vi.mock('@/api/client', () => ({ api: { me: vi.fn(), bootstrapLogin: vi.fn(), logout: vi.fn() }, ApiError: class extends Error {} }))
vi.mock('@/api/admin', () => ({
  auth: { providers: vi.fn().mockResolvedValue({ wecom: false, feishu: false }) },
  chatLogs: { get: vi.fn() },
}))
vi.mock('@/api/workTasks', () => ({ workTasks: { list: vi.fn().mockResolvedValue({ items: [], counts: {}, needs_me: 0 }) } }))

import { chatLogs } from '@/api/admin'
import ChatLogDetailDrawer from '@/components/chatLogs/ChatLogDetailDrawer.vue'
import QuotaTrack from '@/components/QuotaTrack.vue'
import { i18n } from '@/i18n'
import AdminLayout from '@/layouts/AdminLayout.vue'
import { DISPLAY_ZONES, setDisplayZone } from '@/utils/displayZone'
import { formatClock, formatDateTime } from '@/utils/format'

const KEY = 'coreman.displayZone'

describe('display time zone', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    setDisplayZone('Asia/Shanghai')
  })
  afterEach(() => {
    localStorage.clear()
    vi.resetModules()
  })

  // 重新加载模块就是刷新页面。三个时区都试：不管本机在哪，至少两个和默认值不同。
  it.each(DISPLAY_ZONES)('keeps %s after the page is reloaded', async (zone) => {
    localStorage.setItem(KEY, zone)
    vi.resetModules()
    expect((await import('@/utils/displayZone')).displayZone.value).toBe(zone)
  })

  it('falls back to the default when the saved zone is not one of the choices', async () => {
    localStorage.setItem(KEY, 'Mars/Base')
    vi.resetModules()
    const reloaded = await import('@/utils/displayZone')
    expect(reloaded.displayZone.value).toBe(reloaded.systemDisplayZone())
  })

  it('switches every displayed time from the header', async () => {
    const page = { template: '<div />' }
    const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/', component: page }] })
    await router.push('/')
    const wrapper = mount(AdminLayout, { global: { plugins: [ElementPlus, i18n, router] }, attachTo: document.body })
    await flushPromises()
    expect(formatDateTime('2026-07-01T00:30:00Z')).toBe('2026-07-01 08:30:00')
    const label = i18n.global.t('layout.zones.America/New_York')
    const option = [...document.querySelectorAll<HTMLElement>('.el-select-dropdown__item')].find((el) => el.textContent?.trim() === label)
    option!.click()
    await flushPromises()
    expect(formatDateTime('2026-07-01T00:30:00Z')).toBe('2026-06-30 20:30:00')
    expect(wrapper.text()).toContain(label)
    expect(localStorage.getItem(KEY)).toBe('America/New_York')
    wrapper.unmount()
  })
})

describe('short time', () => {
  // 固定在过去的一天：判断「今天」要用传入的时刻，不能碰巧和运行当天相同。
  const now = Date.parse('2024-12-26T04:00:00Z')

  it.each([
    ['the same day', '2024-12-26T02:05:00Z', '10:05'],
    ['the day before', '2024-12-25T02:05:00Z', '12-25 10:05'],
    ['the same day of another month', '2024-11-26T02:05:00Z', '11-26 10:05'],
    ['the same date of another year', '2023-12-26T02:05:00Z', '12-26 10:05'],
    ['a missing time', null, '—'],
    ['an unreadable time', 'soon', '—'],
  ])('shows %s', (_case, value, shown) => {
    setDisplayZone('Asia/Shanghai')
    expect(formatClock(value, now)).toBe(shown)
  })

  // 是不是同一天按所选时区算：同一时刻在北京是今天，在纽约是昨天。
  it('decides the day in the selected zone', () => {
    const at = '2024-12-26T04:30:00Z'
    const later = Date.parse('2024-12-26T06:00:00Z')
    setDisplayZone('Asia/Shanghai')
    expect(formatClock(at, later)).toBe('12:30')
    setDisplayZone('America/New_York')
    expect(formatClock(at, later)).toBe('12-25 23:30')
  })
})

describe('quota bar color', () => {
  it.each([
    [0, 'rgb(103, 194, 58)'],
    [59.9, 'rgb(103, 194, 58)'],
    [60, 'rgb(230, 162, 60)'],
    [90, 'rgb(230, 162, 60)'],
    [90.1, 'rgb(245, 108, 108)'],
    [100, 'rgb(245, 108, 108)'],
  ])('%s%% used', (pct, color) => {
    const wrapper = mount(QuotaTrack, { props: { pct, elapsed: null } })
    const colors = wrapper.findAll('*').map((el) => (el.element as HTMLElement).style.backgroundColor)
    expect(colors.filter(Boolean)).toEqual([color])
  })
})

describe('files of a chat message', () => {
  it('lists every file of one message', async () => {
    vi.mocked(chatLogs.get).mockResolvedValueOnce({
      id: 9, status: 'success', request_at: '2026-09-11T00:00:00Z', tools_used: [], latency_ms: null,
      file_info: { files: [
        { filename: 'report.pdf', size: 1024, mime: 'application/pdf' },
        { filename: 'photo.png', mime: 'image/png' },
        null,
      ] },
    } as never)
    const wrapper = mount(ChatLogDetailDrawer, { global: { plugins: [ElementPlus, i18n] }, attachTo: document.body })
    await (wrapper.vm as unknown as { open: (id: number) => Promise<void> }).open(9)
    await flushPromises()
    expect(document.querySelector('[data-test="drawer"]')!.textContent)
      .toContain('report.pdf · application/pdf · 1.0 KB；photo.png · image/png · —')
    wrapper.unmount()
  })
})
