import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus, { ElMessage, ElMessageBox } from 'element-plus'
import { createPinia, setActivePinia } from 'pinia'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

vi.mock('@/api/admin', () => ({
  runtime: { instances: vi.fn(), leases: vi.fn(), queue: vi.fn(), tasks: vi.fn(), outbox: vi.fn(), retryOutbox: vi.fn(), cancelTask: vi.fn(), drain: vi.fn() },
}))

import { runtime } from '@/api/admin'
import { i18n } from '@/i18n'
import { useAuthStore } from '@/stores/auth'
import RuntimeView from '@/views/RuntimeView.vue'

const t = i18n.global.t
const HEARTBEAT = '2026-09-11T00:00:00Z'
const instance = (id: string, extra: object = {}) => ({ id, service: 'worker', version: '1.0.0', started_at: HEARTBEAT, heartbeat_at: HEARTBEAT, alive: true, capacity: 30, running: 1, drain_requested_at: null, stopped_at: null, ...extra })
const lease = (key: string, state: string) => ({ bot_id: `id-${key}`, bot_key: key, bot_name: `演示 ${key}`, platform: 'feishu', holder_instance: 'gateway-1', generation: 3, connection_state: state, acquired_at: HEARTBEAT, heartbeat_at: HEARTBEAT, drain_requested_by: null, released_at: null })
const task = (id: number, claimedBy: string) => ({ id, bot_id: 'b1', bot_key: 'demo-bot', bot_name: '演示员工', kind: 'chat', lane: 'normal', priority: 0, session_key: 's1', status: 'running', claimed_by: claimedBy, run_after: HEARTBEAT, claimed_at: HEARTBEAT, started_at: HEARTBEAT, heartbeat_at: HEARTBEAT, cancel_requested_at: null, cancel_reason: null, attempts: 1 })
const queue = (running: number) => ({ queued: { normal: 2, fast: 0 }, claimed: 0, running, outbox_pending: 0, outbox_failed: 0, streams_active: 1 })

function open(role = 'platform_admin') {
  useAuthStore().user = { id: 'me', login_name: 'x', display_name: 'X', role, locale: 'zh', email: null, avatar_url: null, source: 'sync', team_id: null }
  const wrapper = mount(RuntimeView, { global: { plugins: [ElementPlus, i18n] } })
  const click = async (test: string) => { await wrapper.get(`[data-test="${test}"]`).trigger('click'); await flushPromises() }
  const row = (text: string) => wrapper.findAll('.el-table__body tr').find(r => r.text().includes(text))!
  const running = () => wrapper.get('[data-test="card-running"]').text()
  /** 整页是否盖着加载遮罩；收起时先隐藏、过一会儿才移除元素。 */
  const covered = () => wrapper.findAll<HTMLElement>('.el-loading-mask').some(mask => mask.element.style.display !== 'none')
  return { wrapper, click, row, running, covered }
}
/** 页面弹出的消息，按先后记成 [类型, 文字]。 */
let toasts: [string, unknown][]

beforeEach(() => {
  setActivePinia(createPinia())
  vi.resetAllMocks()
  toasts = []
  for (const type of ['success', 'info', 'warning', 'error'] as const) {
    vi.spyOn(ElMessage, type).mockImplementation((text) => { toasts.push([type, text]); return { close: () => {} } })
  }
  vi.mocked(runtime.queue).mockResolvedValue(queue(1))
  vi.mocked(runtime.instances).mockResolvedValue([instance('worker-1')])
  vi.mocked(runtime.leases).mockResolvedValue([lease('sales', 'subscribed')] as never)
  vi.mocked(runtime.tasks).mockResolvedValue([task(5, 'worker-1'), task(6, 'worker-2')] as never)
  vi.mocked(runtime.outbox).mockResolvedValue([])
})
afterEach(() => { vi.useRealTimers(); vi.restoreAllMocks() })

describe('automatic refresh', () => {
  beforeEach(() => { vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval'] }) })
  const tenSeconds = async () => { vi.advanceTimersByTime(10_000); await flushPromises() }

  it('fetches again every ten seconds without covering the page', async () => {
    let arrive: (value: unknown) => void = () => {}
    const waiting = () => new Promise((resolve) => { arrive = resolve }) as never
    vi.mocked(runtime.queue).mockImplementationOnce(waiting)
    const { wrapper, running, covered } = open()
    await flushPromises()
    expect(covered()).toBe(true)
    arrive(queue(1)); await flushPromises()
    expect(covered()).toBe(false)
    expect(running()).toContain('1')
    vi.mocked(runtime.queue).mockImplementationOnce(waiting)
    await tenSeconds()
    expect(runtime.queue).toHaveBeenCalledTimes(2)
    expect(covered()).toBe(false)
    // 上一次还没回来时不再叠一次请求，否则平台越慢请求越多。
    await tenSeconds()
    expect(runtime.queue).toHaveBeenCalledTimes(2)
    arrive(queue(8)); await flushPromises()
    expect(running()).toContain('8')
    await tenSeconds()
    expect(runtime.queue).toHaveBeenCalledTimes(3)
    wrapper.unmount()
  })

  it('brings every table up to date, not only the counters', async () => {
    const { wrapper, row } = open()
    await flushPromises()
    expect(wrapper.find('[data-test="retry-7"]').exists()).toBe(false)
    vi.mocked(runtime.instances).mockResolvedValue([instance('worker-1', { alive: false })])
    vi.mocked(runtime.leases).mockResolvedValue([lease('sales', 'kicked')] as never)
    vi.mocked(runtime.tasks).mockResolvedValue([task(9, 'worker-3')] as never)
    vi.mocked(runtime.outbox).mockResolvedValue([{ id: 7, bot_id: 'b1', bot_key: 'demo-bot', bot_name: '演示员工', kind: 'text', attempts: 5, last_error: '发送超时' }] as never)
    await tenSeconds()
    expect(row('worker-1').text()).toContain(t('runtime.stopped'))
    expect(row('演示 sales').text()).toContain('已被顶替')
    expect(wrapper.find('[data-test="cancel-9"]').exists()).toBe(true)
    expect(wrapper.find('[data-test="cancel-5"]').exists()).toBe(false)
    expect(row('发送超时').find('[data-test="retry-7"]').exists()).toBe(true)
    wrapper.unmount()
  })

  it('keeps the last data and explains the failure on the page instead of popping up every time', async () => {
    const { wrapper, running } = open()
    await flushPromises()
    vi.mocked(runtime.queue).mockRejectedValueOnce(new Error('网络中断')).mockRejectedValueOnce(new Error('网络中断'))
    await tenSeconds()
    await tenSeconds()
    expect(toasts).toEqual([])
    expect(wrapper.get('.cm-state .el-alert').text()).toContain('网络中断')
    expect(running()).toContain('1')
    for (const kept of ['drain-worker-1', 'drain-bot-sales', 'cancel-5', 'cancel-6']) expect(wrapper.find(`[data-test="${kept}"]`).exists(), kept).toBe(true)
    vi.mocked(runtime.queue).mockResolvedValue(queue(4))
    await tenSeconds()
    expect(wrapper.find('.cm-state .el-alert').exists()).toBe(false)
    expect(running()).toContain('4')
    wrapper.unmount()
  })

  it('tells the person who pressed refresh that it failed', async () => {
    const { wrapper, click } = open()
    await flushPromises()
    vi.mocked(runtime.queue).mockRejectedValueOnce(new Error('网络中断'))
    await click('refresh')
    expect(toasts).toEqual([['error', '网络中断']])
    await wrapper.get('.cm-state .el-alert button').trigger('click'); await flushPromises()
    expect(runtime.queue).toHaveBeenCalledTimes(3)
    expect(wrapper.find('.cm-state .el-alert').exists()).toBe(false)
    wrapper.unmount()
  })

  it('stops asking once the page is left', async () => {
    const { wrapper } = open()
    await flushPromises()
    await tenSeconds()
    expect(runtime.queue).toHaveBeenCalledTimes(2)
    wrapper.unmount()
    await tenSeconds()
    await tenSeconds()
    expect(runtime.queue).toHaveBeenCalledTimes(2)
  })
})

describe('states that need attention', () => {
  const tag = (row: { get: (s: string) => { text: () => string; classes: () => string[] } }) => {
    const found = row.get('.el-tag')
    return [found.text(), found.classes().find(c => /^el-tag--(success|info|warning|danger)$/.test(c))?.slice(8)]
  }

  it('tells a serving process from a lost, draining or stopped one', async () => {
    vi.mocked(runtime.instances).mockResolvedValue([
      instance('worker-serving'),
      instance('worker-lost', { alive: false }),
      instance('worker-draining', { drain_requested_at: HEARTBEAT }),
      // 刚正常退出的进程最后一次心跳还很新，不能因此显示成存活。
      instance('worker-exited', { drain_requested_at: HEARTBEAT, stopped_at: HEARTBEAT }),
    ])
    const { wrapper, row } = open()
    await flushPromises()
    expect(tag(row('worker-serving'))).toEqual([t('runtime.alive'), 'success'])
    expect(tag(row('worker-lost'))).toEqual([t('runtime.stopped'), 'warning'])
    expect(tag(row('worker-draining'))).toEqual([t('runtime.draining'), 'warning'])
    expect(tag(row('worker-exited'))).toEqual([t('runtime.stopped'), 'info'])
    expect(wrapper.find('[data-test="drain-worker-lost"]').exists()).toBe(true)
    expect(wrapper.find('[data-test="drain-worker-exited"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it.each([
    ['subscribed', '已订阅', 'success'], ['connecting', '连接中', 'warning'], ['disconnected', '未连接', 'info'],
    ['kicked', '已被顶替', 'danger'], ['auth_failed', '认证失败', 'danger'],
  ])('marks a %s employee connection', async (state, label, type) => {
    vi.mocked(runtime.leases).mockResolvedValue([lease('demo', state)] as never)
    const { wrapper, row } = open()
    await flushPromises()
    expect(tag(row('演示 demo'))).toEqual([label, type])
    wrapper.unmount()
  })
})

describe('operations that interrupt work', () => {
  const answer = (...answers: ('yes' | 'no')[]) => {
    const spy = vi.spyOn(ElMessageBox, 'confirm')
    for (const a of answers) { if (a === 'yes') spy.mockResolvedValueOnce('confirm' as never); else spy.mockRejectedValueOnce('cancel') }
    return spy
  }

  it.each([
    ['a process', 'drain-worker-1', { instance_id: 'worker-1' }],
    ['one employee connection', 'drain-bot-sales', { bot_key: 'sales' }],
  ])('drains %s only after it is confirmed', async (_name, button, body) => {
    const confirm = answer('no', 'yes')
    const { wrapper, click } = open()
    await flushPromises()
    await click(button)
    expect(confirm.mock.calls[0]![0]).toBe(t('runtime.drainConfirm'))
    expect(runtime.drain).not.toHaveBeenCalled()
    expect(runtime.instances).toHaveBeenCalledTimes(1)
    vi.mocked(runtime.instances).mockResolvedValue([instance('worker-1', { drain_requested_at: HEARTBEAT })])
    await click(button)
    expect(vi.mocked(runtime.drain).mock.calls).toEqual([[body]])
    expect(toasts).toEqual([['success', t('runtime.done')]])
    expect(wrapper.text()).toContain(t('runtime.draining'))
    wrapper.unmount()
  })

  it('cancels exactly the chosen task and only after it is confirmed', async () => {
    const confirm = answer('no', 'yes')
    const { wrapper, click, row } = open()
    await flushPromises()
    await click('cancel-5')
    expect(confirm.mock.calls[0]![0]).toBe(t('runtime.cancelConfirm'))
    expect(runtime.cancelTask).not.toHaveBeenCalled()
    vi.mocked(runtime.tasks).mockResolvedValue([task(6, 'worker-2')] as never)
    await click('cancel-5')
    expect(vi.mocked(runtime.cancelTask).mock.calls).toEqual([[5]])
    expect(toasts).toEqual([['success', t('runtime.done')]])
    expect(wrapper.find('[data-test="cancel-5"]').exists()).toBe(false)
    expect(row('worker-2').exists()).toBe(true)
    wrapper.unmount()
  })

  it('reports a refused operation instead of claiming it was submitted', async () => {
    answer('yes', 'yes')
    vi.mocked(runtime.drain).mockRejectedValueOnce(new Error('实例不存在'))
    vi.mocked(runtime.cancelTask).mockRejectedValueOnce(new Error('任务已结束'))
    const { wrapper, click } = open()
    await flushPromises()
    await click('drain-worker-1')
    await click('cancel-5')
    expect(toasts).toEqual([['error', '实例不存在'], ['error', '任务已结束']])
    wrapper.unmount()
  })
})
