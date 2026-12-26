import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus, { ElMessage, ElMessageBox } from 'element-plus'
import { createPinia, setActivePinia } from 'pinia'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

vi.mock('@/api/admin', () => ({
  platformApps: { list: vi.fn(), runs: vi.fn(), sync: vi.fn(), remove: vi.fn(), update: vi.fn(), test: vi.fn(), create: vi.fn(), get: vi.fn() },
  syncRuns: { get: vi.fn() },
}))

import { platformApps, syncRuns } from '@/api/admin'
import { i18n } from '@/i18n'
import PlatformAppsView from '@/views/PlatformAppsView.vue'

const app = (id: string, name: string) => ({ id, platform: 'wecom', name, capabilities: ['contact_sync'], corp_id: 'ww1', app_id: '1000002', secret: 'su••••ue', callback_token: null, callback_aes_key: null, extra: {}, enabled: true, version: 3, created_at: '', updated_at: '' })
const run = (status: string, error: string | null = null) => ({ id: 9, status, started_at: '2026-01-02T00:00:00Z', finished_at: status === 'running' ? null : '2026-01-02T00:01:00Z', stats: {}, error, triggered_by: null }) as never

interface Settle { resolve: (value: unknown) => void; reject: (error: Error) => void }

/** 页面弹出的消息，按先后记成 [类型, 文字]。 */
let toasts: [string, unknown][]
const nextPoll = async () => { await vi.advanceTimersByTimeAsync(2000); await flushPromises() }

async function open() {
  const wrapper = mount(PlatformAppsView, { global: { plugins: [ElementPlus, i18n] } })
  await flushPromises()
  const button = () => wrapper.get('[data-test="sync-p1"]')
  return {
    wrapper,
    start: async () => { await button().trigger('click'); await flushPromises() },
    spinning: () => button().classes('is-loading'),
    lastSync: () => wrapper.findAll('.el-table__body tr').find(r => r.text().includes('通讯录'))!.text(),
  }
}

describe('directory sync started from the platform app list', () => {
  beforeEach(() => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
    setActivePinia(createPinia())
    vi.resetAllMocks()
    toasts = []
    for (const type of ['success', 'info', 'warning', 'error'] as const) {
      vi.spyOn(ElMessage, type).mockImplementation((text) => { toasts.push([type, text]); return { close: () => {} } })
    }
    vi.mocked(platformApps.list).mockResolvedValue({ items: [app('p1', '通讯录')], total: 1, page: 1, per_page: 50 } as never)
    vi.mocked(platformApps.runs).mockResolvedValue([])
    vi.mocked(platformApps.sync).mockResolvedValue({ run_id: 9 })
  })
  afterEach(() => { vi.useRealTimers(); vi.restoreAllMocks() })

  it.each([
    ['success', null, 'success', '同步完成', '成功'],
    ['failed', '通讯录权限不足', 'error', '同步失败: 通讯录权限不足', '失败'],
    ['failed', null, 'error', '同步失败', '失败'],
    ['aborted', null, 'error', '同步已中止', '已中止'],
  ])('announces a run that ended as %s (%s) and lets the admin sync again', async (status, error, type, text, label) => {
    const { wrapper, start, spinning, lastSync } = await open()
    expect(lastSync()).toContain('从未同步')
    vi.mocked(syncRuns.get).mockResolvedValueOnce(run('running')).mockResolvedValueOnce(run(status, error))
    await start()
    expect(toasts).toEqual([['info', '同步已开始']])
    await nextPoll()
    // 还在跑：继续转圈，不提前下结论。
    expect(spinning()).toBe(true)
    expect(toasts).toHaveLength(1)
    await nextPoll()
    expect(vi.mocked(syncRuns.get).mock.calls).toEqual([[9], [9]])
    expect(toasts.slice(1)).toEqual([[type, text]])
    expect(lastSync()).toContain(label)
    expect(lastSync()).not.toContain('从未同步')
    expect(spinning()).toBe(false)
    await nextPoll()
    expect(syncRuns.get).toHaveBeenCalledTimes(2)
    await start()
    expect(platformApps.sync).toHaveBeenCalledTimes(2)
    wrapper.unmount()
  })

  it('reports that the result could not be read and frees the button', async () => {
    const { wrapper, start, spinning, lastSync } = await open()
    vi.mocked(syncRuns.get).mockRejectedValueOnce(new Error('网络中断'))
    await start()
    await nextPoll()
    expect(toasts.slice(1)).toEqual([['error', '网络中断']])
    expect(lastSync()).toContain('从未同步')
    expect(spinning()).toBe(false)
    await start()
    expect(platformApps.sync).toHaveBeenCalledTimes(2)
    wrapper.unmount()
  })

  it('reports that the sync could not be started and frees the button', async () => {
    const { wrapper, start, spinning } = await open()
    vi.mocked(platformApps.sync).mockRejectedValueOnce(new Error('已有同步在进行'))
    await start()
    expect(toasts).toEqual([['error', '已有同步在进行']])
    expect(spinning()).toBe(false)
    await nextPoll()
    expect(syncRuns.get).not.toHaveBeenCalled()
    await start()
    expect(toasts[1]).toEqual(['info', '同步已开始'])
    wrapper.unmount()
  })

  // 人已经离开，或应用已经删掉：迟到的失败不该再弹出来。
  it('stays silent when a late failure arrives after leaving the page', async () => {
    let fail: (e: Error) => void = () => {}
    const pending = () => new Promise((_, reject) => { fail = reject }) as never
    vi.mocked(platformApps.sync).mockImplementationOnce(pending)
    const starting = await open()
    await starting.start()
    starting.wrapper.unmount()
    fail(new Error('网络中断')); await flushPromises()
    vi.mocked(syncRuns.get).mockImplementationOnce(pending)
    const polling = await open()
    await polling.start()
    await nextPoll()
    expect(syncRuns.get).toHaveBeenCalledTimes(1)
    polling.wrapper.unmount()
    fail(new Error('网络中断')); await flushPromises()
    expect(toasts).toEqual([['info', '同步已开始']])
  })

  it.each([
    ['fails', (settle: Settle) => settle.resolve(run('failed', '应用不存在'))],
    ['cannot be read', (settle: Settle) => settle.reject(new Error('记录不存在'))],
  ])('drops the run of an app deleted while its result was being read and then %s', async (_case, end) => {
    vi.spyOn(ElMessageBox, 'confirm').mockResolvedValue('confirm' as never)
    let settle!: Settle
    vi.mocked(syncRuns.get).mockImplementationOnce(() => new Promise((resolve, reject) => { settle = { resolve, reject } }) as never)
    const { wrapper, start } = await open()
    await start()
    await nextPoll()
    vi.mocked(platformApps.list).mockResolvedValue({ items: [], total: 0, page: 1, per_page: 50 })
    await wrapper.get('[data-test="delete-p1"]').trigger('click'); await flushPromises()
    end(settle); await flushPromises()
    await nextPoll()
    expect(toasts).toEqual([['info', '同步已开始'], ['success', '删除成功']])
    expect(syncRuns.get).toHaveBeenCalledTimes(1)
    wrapper.unmount()
  })
})
