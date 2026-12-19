import { mount } from '@vue/test-utils'
import { expect, it, vi } from 'vitest'
import ActiveTasksPanel from '@/components/home/ActiveTasksPanel.vue'
import { i18n } from '@/i18n'
import type { RuntimeTask } from '@/api/types'

const stubs = { RouterLink: { template: '<a :href="to"><slot /></a>', props: ['to'] } }
const NOW = Date.parse('2026-12-20T00:30:00Z')

function task(overrides: Partial<RuntimeTask>): RuntimeTask {
  return {
    id: 1,
    bot_id: 'b1',
    bot_key: 'b1',
    bot_name: 'Acme-投放',
    kind: 'chat',
    lane: 'normal',
    priority: 0,
    session_key: null,
    status: 'running',
    claimed_by: 'node-01',
    run_after: '2026-12-20T00:00:00Z',
    claimed_at: null,
    started_at: new Date(NOW - 5 * 60000).toISOString(),
    heartbeat_at: null,
    cancel_requested_at: null,
    cancel_reason: null,
    attempts: 1,
    ...overrides,
  }
}

it('renders visual states, smart avatar initials, summary breakdown, and duration bars', () => {
  const tasks = [
    task({ id: 1, bot_id: 'b1', bot_name: 'Acme-投放', kind: 'chat', started_at: new Date(NOW - 45 * 60000).toISOString() }),
    task({ id: 2, bot_id: 'b2', bot_name: 'Acme-Sales', kind: 'chat', started_at: new Date(NOW - 5 * 60000).toISOString() }),
    task({ id: 3, bot_id: 'b3', bot_name: 'Acme-Ops', kind: 'background_watch', started_at: new Date(NOW - 2 * 60000).toISOString() }),
    task({ id: 4, bot_id: 'b4', bot_name: 'Demo', kind: 'cron_run', status: 'queued', started_at: null, claimed_by: null }),
    task({ id: 5, bot_id: 'b5', bot_name: 'Acme-Analytics', kind: 'chat', cancel_requested_at: new Date(NOW - 60000).toISOString(), started_at: new Date(NOW - 10 * 60000).toISOString() }),
  ]
  const wrapper = mount(ActiveTasksPanel, { props: { tasks, now: NOW }, global: { plugins: [i18n], stubs } })

  expect(wrapper.get('.count-badge').text()).toBe('5')
  expect(wrapper.get('.live-dot').classes()).toContain('live')
  const summary = wrapper.get('.summary-meta').text()
  expect(summary).toContain('3 运行中')
  expect(summary).toContain('1 后台等待')
  expect(summary).toContain('1 排队')

  const rows = wrapper.findAll('.task-row')
  expect(rows).toHaveLength(5)
  // Sorted oldest first: 45m -> 10m -> 5m -> 2m -> queued
  expect(rows[0].get('.avatar-char').text()).toBe('投')
  expect(rows[0].classes()).toContain('is-long')
  expect(rows[0].get('.elapsed').classes()).toContain('long')
  expect(rows[0].get('.bar i').attributes('style')).toContain('width: 100%')

  expect(rows[1].classes()).toContain('is-canceling')
  expect(rows[1].get('.meta-tag.canceling').text()).toBe('取消中')

  expect(rows[2].get('.avatar-char').text()).toBe('S')
  expect(rows[2].classes()).toContain('is-running')

  expect(rows[3].get('.avatar-char').text()).toBe('O')
  expect(rows[3].classes()).toContain('is-waiting')

  expect(rows[4].get('.avatar-char').text()).toBe('D')
  expect(rows[4].classes()).toContain('is-queued')
  expect(rows[4].get('.elapsed').text()).toBe('排队中')
  wrapper.unmount()
})

it('renders quiet empty state when no tasks are active', () => {
  const wrapper = mount(ActiveTasksPanel, { props: { tasks: [], now: NOW }, global: { plugins: [i18n], stubs } })
  expect(wrapper.get('.live-dot').classes()).toContain('idle')
  expect(wrapper.get('.count-badge').classes()).toContain('empty')
  expect(wrapper.find('.empty-state').exists()).toBe(true)
  expect(wrapper.find('.summary-meta').exists()).toBe(false)
  wrapper.unmount()
})

it('advances elapsed time locally on interval without requiring prop updates', async () => {
  vi.useFakeTimers()
  try {
    const wrapper = mount(ActiveTasksPanel, {
      props: { tasks: [task({ started_at: new Date(NOW - 60000).toISOString() })], now: NOW },
      global: { plugins: [i18n], stubs },
    })
    expect(wrapper.get('.elapsed').text()).toBe('1m')
    await vi.advanceTimersByTimeAsync(60000)
    expect(wrapper.get('.elapsed').text()).toBe('2m')
    wrapper.unmount()
  } finally {
    vi.useRealTimers()
  }
})
