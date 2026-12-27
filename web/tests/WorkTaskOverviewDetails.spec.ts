import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import ElementPlus, { ElMessage } from 'element-plus'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { createMemoryHistory, createRouter } from 'vue-router'
import type { WorkTaskDetail, WorkTaskOverview as Overview, WorkTaskStep } from '@/api/workTasks'
import WorkTaskOverview from '@/components/workTasks/WorkTaskOverview.vue'
import { i18n } from '@/i18n'
import { formatClock } from '@/utils/format'

const NOW = Date.parse('2026-11-10T08:00:00Z')
const MINUTE = 60_000, HOUR = 60 * MINUTE, DAY = 24 * HOUR
const ago = (ms: number) => new Date(NOW - ms).toISOString()

const view: Overview = {
  state: 'running', stalled: null, steps_done: 0, steps_total: 0,
  asks: [], doing: [], plan: [], done: [], aftercare: [], decisions: [], latest: null,
}
const detail = (over: Partial<WorkTaskDetail> = {}, overview: Partial<Overview> = {}) => ({
  code: 'T-7', title: '查退货率', summary: '算出上周退货率', status: 'in_progress', claimed_at: null, needs_drive: false,
  now: '数据助手处理中', mirror: false, can_manage: true, artifacts: [], linked: {}, children: [],
  agent: { brief: '', digest: '', report: '', waiting_on: null, runs: [], decision: null },
  ...over, overview: { ...view, ...overview },
}) as unknown as WorkTaskDetail
const step = (over: Partial<WorkTaskStep>): WorkTaskStep => ({
  code: 'T-8', title: '拉明细', status: 'done', kind: 'done', question: false, assignee: null,
  since: ago(DAY), closed_at: null, note: '', note_at: null, phase: '', stalled: null, ...over,
})

let wrapper: VueWrapper
function render(data: WorkTaskDetail) {
  const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/work-tasks/:code?', name: 'work-task', component: { template: '<div />' } }] })
  wrapper = mount(WorkTaskOverview, {
    props: { detail: data }, global: { plugins: [ElementPlus, i18n, router], stubs: { WorkTaskAttachments: true } },
  })
}

beforeEach(() => { vi.useFakeTimers({ now: NOW, toFake: ['Date', 'setInterval', 'clearInterval'] }) })
afterEach(() => { wrapper.unmount(); vi.useRealTimers(); vi.restoreAllMocks(); vi.unstubAllGlobals() })

describe('delivered links', () => {
  const artifacts = [
    { title: '退货率报告', url: 'https://example.com/docs/report' },
    { title: '明细表', url: 'https://example.com/sheets/detail' },
  ]

  // 有的任务只交了文件、没写结论：产出那一块也得在，否则验收的人找不到要看的东西。
  // 还在做的时候先交了一部分，也要马上看得到。
  it.each([
    ['review', '算出上周退货率'], ['review', ''], ['in_progress', '算出上周退货率'], ['in_progress', ''],
  ] as const)('lists every delivered file of a %s task with the summary "%s"', (status, summary) => {
    render(detail({ status, summary, artifacts }))
    const links = wrapper.get('[data-test="overview-goal"]').findAll('a')
    expect(links.map(link => [link.text(), link.attributes('href')])).toEqual(artifacts.map(item => [item.title, item.url]))
    for (const link of links) {
      // 新窗口打开，看完还在任务页；对方页面拿不到这个窗口。
      expect(link.attributes('target')).toBe('_blank')
      expect(link.attributes('rel')).toContain('noopener')
    }
  })

  it('has no delivered line while nothing was delivered', () => {
    render(detail())
    expect(wrapper.get('[data-test="overview-goal"]').text()).not.toContain('产出')
  })
})

describe('how long it has been', () => {
  it.each([
    [30_000, '已 不到 1 分钟'],
    [MINUTE, '已 1 分钟'],
    [59 * MINUTE, '已 59 分钟'],
    [HOUR, '已 1 小时'],
    [90 * MINUTE, '已 1 小时 30 分钟'],
    [47 * HOUR + 59 * MINUTE, '已 47 小时 59 分钟'],
    [48 * HOUR, '已 2 天'],
    [3 * DAY + 5 * HOUR, '已 3 天'],
  ])('says how long a task started %i ms ago has been running', (ms, text) => {
    render(detail({ claimed_at: ago(ms) }))
    const line = wrapper.get('[data-test="work-task-now"] .sub').text()
    expect(line).toContain('开始')
    expect(line.split('，')[1]).toBe(text)
  })

  it('says when a running task started', () => {
    const claimed_at = ago(90 * MINUTE)
    render(detail({ claimed_at }))
    expect(wrapper.get('[data-test="work-task-now"] .sub').text()).toBe(`${formatClock(claimed_at, NOW)} 开始，已 1 小时 30 分钟`)
  })

  it('keeps counting while the page stays open', async () => {
    render(detail({ claimed_at: ago(59 * MINUTE) }))
    await vi.advanceTimersByTimeAsync(MINUTE)
    expect(wrapper.get('[data-test="work-task-now"]').text()).toContain('已 1 小时')
  })

  it('does not count a task that is no longer being worked on', () => {
    render(detail({ status: 'waiting', claimed_at: ago(HOUR) }))
    expect(wrapper.get('[data-test="work-task-now"]').text()).toBe('数据助手处理中')
  })

  it.each([
    ['queued', '已经排队 3 天，还没开始'],
    ['idle', '上一轮已经结束 3 天，没有接着做'],
    ['lost', '已经 3 天没有动静'],
  ] as const)('says the whole task is not moving: %s', (kind, text) => {
    // 从停下来那一刻算，不是从开工那一刻算。
    render(detail({ claimed_at: ago(5 * DAY) }, { stalled: { kind, since: ago(3 * DAY) } }))
    expect(wrapper.get('[data-test="overview-stalled"]').text()).toContain(text)
  })

  it('raises no such notice while the task is moving', () => {
    render(detail({ claimed_at: ago(3 * DAY) }))
    expect(wrapper.find('[data-test="overview-stalled"]').exists()).toBe(false)
  })

  it('marks a cancelled step as cancelled instead of showing how long it took', () => {
    const closed_at = ago(DAY - 2 * HOUR)
    render(detail({}, { done: [step({ closed_at }), step({ code: 'T-9', status: 'cancelled', kind: 'cancelled', closed_at })] }))
    const sides = wrapper.findAll('[data-test="overview-done"] [data-test="overview-step"]').map(row => row.get('.c-side').text())
    expect(sides).toEqual(['用时 2 小时', '已取消'])
  })
})

describe('copying the start command', () => {
  async function copy(writeText: () => Promise<void>) {
    const written = vi.fn(writeText)
    vi.stubGlobal('navigator', { ...navigator, clipboard: { writeText: written } })
    const notices = {
      success: vi.spyOn(ElMessage, 'success').mockReturnValue({ close: () => {} }),
      info: vi.spyOn(ElMessage, 'info').mockReturnValue({ close: () => {} }),
    }
    render(detail({ status: 'todo', needs_drive: true }, { state: 'todo' }))
    await wrapper.get('[data-test="copy-drive"]').trigger('click'); await flushPromises()
    return { written, ...notices }
  }

  it('puts the command with the task code on the clipboard', async () => {
    const { written, success, info } = await copy(() => Promise.resolve())
    expect(written.mock.calls).toEqual([['做 T-7']])
    expect(success).toHaveBeenCalledWith('已复制，到飞书里发给它')
    expect(info).not.toHaveBeenCalled()
  })

  // 浏览器不让写剪贴板时把指令显示出来，人照着打也能开工。
  it('shows the command when the clipboard is not available', async () => {
    const { success, info } = await copy(() => Promise.reject(new Error('denied')))
    expect(info).toHaveBeenCalledWith('做 T-7')
    expect(success).not.toHaveBeenCalled()
  })
})
