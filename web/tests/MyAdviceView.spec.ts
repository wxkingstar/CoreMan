import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
vi.mock('@/api/advice', () => ({ adviceApi: { get: vi.fn(), request: vi.fn() } }))
import { adviceApi, type AdviceState } from '@/api/advice'
import { ApiError } from '@/api/client'
import { i18n } from '@/i18n'
import { MENU } from '@/layouts/AdminLayout.vue'
import MyAdviceView from '@/views/MyAdviceView.vue'

const fresh: AdviceState = { days: 14, min_messages: 10, enough: true, notify: true, status: null, error: null, next_at: null, advice: null }
const done: AdviceState = {
  ...fresh, status: 'done', next_at: '2026-12-24T04:00:00Z',
  advice: {
    report: {
      headline: '目标一次说清', summary: '目标说得清楚', strengths: [{ title: '一次给全资料', detail: '例子' }],
      improvements: [{ title: '合并成一次说', detail: '分了五次', said: ['先挑邮箱', '再加电话'], try_this: '把这批表格一次整理完' }], opportunities: [],
    },
    stats: { days: 14, messages: 42, active_days: 9, bots: [{ name: 'Demo Bot', messages: 42 }], median_seconds: 95, long_runs: 1, long_segment_share: 0, longest_segment: 12, tasks: 2, schedules: 1, daily: [{ day: '2026-12-22', segments: [] }, { day: '2026-12-23', segments: [12, 1, 12] }] },
    finished_at: '2026-12-23T04:00:00Z', since: '2026-12-09T04:00:00Z', until: '2026-12-23T04:00:00Z',
  },
}
const render = async () => {
  const wrapper = mount(MyAdviceView, { global: { plugins: [ElementPlus, i18n] } })
  await flushPromises()
  return wrapper
}

beforeEach(() => { vi.useFakeTimers(); vi.mocked(adviceApi.get).mockReset(); vi.mocked(adviceApi.request).mockReset() })
afterEach(() => { vi.useRealTimers() })

it('generates on request and shows the report once it is ready, without a reload', async () => {
  vi.mocked(adviceApi.get).mockResolvedValueOnce(fresh).mockResolvedValue(done)
  vi.mocked(adviceApi.request).mockResolvedValue({ ...fresh, status: 'pending' })
  const wrapper = await render()
  await wrapper.get('[data-test="generate"]').trigger('click')
  await flushPromises()
  expect(wrapper.get('[data-test="working"]').text()).toBe(i18n.global.t('advice.runningNotify'))
  expect(wrapper.find('[data-test="generate"]').exists()).toBe(false)
  await vi.advanceTimersByTimeAsync(5000)
  await flushPromises()
  expect(wrapper.get('[data-test="report"]').text()).toContain('目标说得清楚')
  expect(wrapper.text()).toContain('把这批表格一次整理完')
  // 间隔期内不能再点；生成完不再轮询。
  expect(wrapper.get('[data-test="generate"]').attributes('disabled')).toBeDefined()
  expect(wrapper.find('[data-test="next-at"]').exists()).toBe(true)
  await vi.advanceTimersByTimeAsync(20000)
  expect(adviceApi.get).toHaveBeenCalledTimes(2)
  wrapper.unmount()
})

it('stops polling when leaving the page', async () => {
  vi.mocked(adviceApi.get).mockResolvedValue({ ...fresh, status: 'running' })
  const wrapper = await render()
  wrapper.unmount()
  await vi.advanceTimersByTimeAsync(20000)
  expect(adviceApi.get).toHaveBeenCalledTimes(1)
})

it('explains why it failed and offers another try', async () => {
  vi.mocked(adviceApi.get).mockResolvedValue({ ...fresh, status: 'failed', error: 'no_runtime' })
  const wrapper = await render()
  expect(wrapper.get('.el-alert').text()).toContain(i18n.global.t('advice.errors.no_runtime'))
  expect(wrapper.get('[data-test="generate"]').text()).toBe(i18n.global.t('advice.retry'))
  wrapper.unmount()
})

it('does not offer a report when there is too little to go on', async () => {
  vi.mocked(adviceApi.get).mockResolvedValue({ ...fresh, enough: false })
  const wrapper = await render()
  expect(wrapper.find('[data-test="not-enough"]').exists()).toBe(true)
  expect(wrapper.get('[data-test="generate"]').attributes('disabled')).toBeDefined()
  wrapper.unmount()
})

it('shows a load error and is open to every member', async () => {
  vi.mocked(adviceApi.get).mockRejectedValue(new ApiError(503, 503, '服务暂时不可用'))
  const wrapper = await render()
  expect(wrapper.get('.el-alert').text()).toContain('服务暂时不可用')
  expect(MENU.find(item => item.path === '/my-advice')).toEqual({ key: 'myAdvice', path: '/my-advice' })
  wrapper.unmount()
})

it('puts the original messages next to the suggested one and marks one longest conversation', async () => {
  vi.mocked(adviceApi.get).mockResolvedValue(done)
  const wrapper = await render()
  expect(wrapper.get('.headline').text()).toBe('目标一次说清')
  expect(wrapper.get('[data-test="said"]').findAll('.bubble').map(item => item.text())).toEqual(['先挑邮箱', '再加电话'])
  const days = wrapper.get('[data-test="rhythm"]').findAll('li')
  expect(days.map(item => item.findAll('.column i').length)).toEqual([0, 3])
  expect(days[1].findAll('.mark').length).toBe(1)
  wrapper.unmount()
})

// 改版前生成的报告没有一句话结论、原话和每日数据。
it('still shows reports written before the redesign', async () => {
  const old = structuredClone(done)
  delete old.advice!.stats.daily
  delete old.advice!.report.headline
  for (const item of old.advice!.report.improvements) delete item.said
  vi.mocked(adviceApi.get).mockResolvedValue(old)
  const wrapper = await render()
  expect(wrapper.get('.headline').text()).toBe('目标说得清楚')
  expect(wrapper.find('[data-test="rhythm"]').exists()).toBe(false)
  expect(wrapper.find('[data-test="said"]').exists()).toBe(false)
  expect(wrapper.text()).toContain('把这批表格一次整理完')
  wrapper.unmount()
})
