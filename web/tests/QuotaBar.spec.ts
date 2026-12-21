import { mount } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { nextTick } from 'vue'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { i18n } from '@/i18n'
import QuotaBar from '@/components/QuotaBar.vue'
import RuntimeProviderPanel from '@/components/RuntimeProviderPanel.vue'
import { quotaElapsed } from '@/utils/runtimeTelemetry'

const global = { plugins: [ElementPlus, i18n] }
const now = Date.parse('2026-12-18T00:00:00Z')
const afterHours = (hours: number) => new Date(now + hours * 3600000).toISOString()

beforeEach(() => {
  vi.useFakeTimers()
  vi.setSystemTime(now)
})
afterEach(() => { vi.useRealTimers() })

it('uses the individual reset time for each period and ignores invalid windows', () => {
  expect(quotaElapsed('7d', afterHours(168), now)).toBe(0)
  expect(quotaElapsed('7d', afterHours(84), now)).toBe(50)
  expect(quotaElapsed('5h', afterHours(2), now)).toBe(60)
  for (const reset of [null, 'invalid', afterHours(0), afterHours(-1), afterHours(6)]) {
    expect(quotaElapsed('5h', reset, now)).toBeNull()
  }
})

it('shows the weekly time marker separately from usage and explains both on hover', async () => {
  const wrapper = mount(QuotaBar, {
    props: { label: '7d', hideLabel: true, pct: 85, resetsAt: afterHours(84) }, global, attachTo: document.body,
  })
  try {
    await nextTick()
    expect(wrapper.get('.quota-marker').attributes('style')).toContain('left: 50%')
    expect(wrapper.get('.fill').attributes('style')).toContain('width: 85%')
    expect(wrapper.text()).not.toContain('第 4 天')
    await wrapper.get('.reading').trigger('mouseenter')
    await vi.advanceTimersByTimeAsync(550)
    const tip = document.body.querySelector('.compact-quota-popper')
    expect(tip?.textContent).toContain('第 4 天 / 共 7 天 · 时间已过 50%')
    expect(tip?.textContent).toContain('85%')
    expect(tip?.textContent).toContain('3 天 12 小时')
    expect(tip?.querySelector<HTMLElement>('.quota-marker')?.style.left).toBe('50%')
  } finally { wrapper.unmount() }
})

it('moves the compact marker with time and removes it when the period ends', async () => {
  const wrapper = mount(QuotaBar, {
    props: { label: '5h', compact: true, pct: 0, resetsAt: afterHours(1) }, global,
  })
  try {
    await nextTick()
    expect(wrapper.attributes('aria-label')).toContain('第 5 小时 / 共 5 小时 · 时间已过 80%')
    await vi.advanceTimersByTimeAsync(30 * 60000)
    expect(wrapper.get('.quota-marker').attributes('style')).toContain('left: 90%')
    await vi.advanceTimersByTimeAsync(30 * 60000)
    expect(wrapper.find('.quota-marker').exists()).toBe(false)
    expect(wrapper.attributes('aria-label')).toContain('已重置')
    expect(wrapper.text()).toBe('5h0%')
  } finally { wrapper.unmount() }
})

it('averages elapsed percentages only for accounts with usage and a valid reset', async () => {
  const node = (id: string, pct: number | null, reset: string | null) => ({
    id, name: id, is_active: true, online: true,
    capabilities: { claude: { installed: true, login: 'ready', account: id } },
    backends: [{ id, model_provider: 'claude', rate_limit_probed_at: new Date(now).toISOString(),
      rate_limit_5h_used_pct: pct, rate_limit_5h_resets_at: reset }],
  })
  const nodes = [node('a', 10, afterHours(4)), node('b', 40, afterHours(1)), node('c', 70, null), node('d', null, afterHours(3))]
  const wrapper = mount(RuntimeProviderPanel, { props: { nodes: nodes as never }, global })
  try {
    await nextTick()
    const bars = wrapper.get('[data-test="provider-card-claude"]').findAll('.mini-bar')
    expect(bars[0].text()).toContain('40%')
    expect(bars[0].attributes('aria-label')).toContain('平均时间进度 50%（2/3 个账号）')
    expect(bars[0].get('.quota-marker').attributes('style')).toContain('left: 50%')
    expect(bars[1].find('.quota-marker').exists()).toBe(false)
  } finally { wrapper.unmount() }
})
