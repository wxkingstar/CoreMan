import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus, { ElMessage } from 'element-plus'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

vi.mock('@/api/cron', () => ({ cron: { list: vi.fn(), run: vi.fn() } }))
vi.mock('@/api/admin', () => ({ bots: { list: vi.fn().mockResolvedValue({ items: [], total: 0 }) }, users: { get: vi.fn() } }))

import { cron, type CronOut } from '@/api/cron'
import { i18n } from '@/i18n'
import CronView from '@/views/CronView.vue'

const t = i18n.global.t
const once = {
  id: 'once', bot_id: 'b1', name: '上线提醒', schedule_kind: 'once', run_at: '2036-05-01T01:00:00Z', consumed_at: null,
  cron_expression: '', timezone: 'Asia/Shanghai', prompt: 'remind', enabled: true, version: 4, can_edit: true,
  next_run_at: '2036-05-01T01:00:00Z', force_run_at: null, running_task_id: null, last_status: null,
} as unknown as CronOut
const daily = { ...once, id: 'daily', name: '日报', schedule_kind: 'recurring', run_at: null, cron_expression: '0 9 * * *' } as unknown as CronOut

// 关掉的确认框要等收起动画结束才离开页面，所以取最后打开的那个。
const box = () => [...document.querySelectorAll<HTMLElement>('.el-message-box')].pop()
async function answer(choice: 'confirm' | 'cancel') {
  box()!.querySelector<HTMLButtonElement>(`.el-message-box__btns button${choice === 'confirm' ? '.el-button--primary' : ':not(.el-button--primary)'}`)!.click()
  await flushPromises()
}
const render = () => mount(CronView, { global: { plugins: [ElementPlus, i18n] }, attachTo: document.body })

describe('running a scheduled task ahead of time', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    vi.mocked(cron.list).mockResolvedValue({ items: [once, daily], total: 2 } as never)
    vi.mocked(cron.run).mockResolvedValue(once)
    vi.spyOn(ElMessage, 'success').mockReturnValue({ close: () => {} })
    vi.spyOn(ElMessage, 'error').mockReturnValue({ close: () => {} })
  })
  afterEach(() => { vi.restoreAllMocks(); document.body.innerHTML = '' })

  // 一次性任务提前执行会用掉这次计划，原定时间不再执行：必须先说明，取消就什么都不做。
  it('warns that a one-time task will be used up and runs it only after confirmation', async () => {
    const wrapper = render(); await flushPromises()
    await wrapper.get('[data-test="run-once"]').trigger('click'); await flushPromises()
    expect(box()?.textContent).toContain(t('cronOnce.runWarning'))
    expect(cron.run).not.toHaveBeenCalled()
    await answer('cancel')
    expect(cron.run).not.toHaveBeenCalled()
    expect(ElMessage.success).not.toHaveBeenCalled()
    expect(ElMessage.error).not.toHaveBeenCalled()

    // 取消后按钮要能再点。
    await wrapper.get('[data-test="run-once"]').trigger('click'); await flushPromises()
    await answer('confirm')
    expect(cron.run).toHaveBeenCalledTimes(1)
    expect(cron.run).toHaveBeenCalledWith(expect.objectContaining({ id: 'once', version: 4 }))
    expect(ElMessage.success).toHaveBeenCalledWith(t('cron.queued'))
    expect(cron.list).toHaveBeenCalledTimes(2)
    wrapper.unmount()
  })

  it('runs a recurring task straight away, since its schedule is not affected', async () => {
    const wrapper = render(); await flushPromises()
    await wrapper.get('[data-test="run-daily"]').trigger('click'); await flushPromises()
    expect(box()).toBeUndefined()
    expect(cron.run).toHaveBeenCalledWith(expect.objectContaining({ id: 'daily' }))
    wrapper.unmount()
  })
})
