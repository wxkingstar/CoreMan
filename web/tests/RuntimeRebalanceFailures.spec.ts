import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import ElementPlus, { ElMessage, ElMessageBox } from 'element-plus'
import { createMemoryHistory, createRouter } from 'vue-router'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { ApiError } from '@/api/client'
import type { RebalanceItem, RebalancePlan } from '@/api/runtimeNodes'

vi.mock('@/api/runtimeNodes', () => ({ runtimeRebalance: { plan: vi.fn(), apply: vi.fn() } }))
import { runtimeRebalance } from '@/api/runtimeNodes'
import { i18n } from '@/i18n'
import RuntimeRebalanceDialog from '@/components/RuntimeRebalanceDialog.vue'

const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/bots/:id', name: 'bot-detail', component: { template: '<div />' } }] })
const planApi = vi.mocked(runtimeRebalance.plan)
const applyApi = vi.mocked(runtimeRebalance.apply)

const here = { relay_id: 'r1', runtime: 'node-1 / claude', provider: 'claude', model: 'claude-sonnet' }
const there = { relay_id: 'r2', runtime: 'node-2 / claude', provider: 'claude', model: 'claude-sonnet' }
const move = (name: string): RebalanceItem => ({
  bot_id: `id-${name}`, bot_key: name, name, avatar_url: null, model_pinned: false, weekly_tokens: 1_000, messages: 3,
  changed: true, movable: true, reason: 'over', lossy: false, from: here, to: there,
})
const planOf = (...items: RebalanceItem[]): RebalancePlan => ({
  computed_at: '2026-12-12T00:00:00Z', target_pct: 90, fill_pct: 70, priority: ['claude'], pools: [], items, assistants: 0,
})
const queued = (name: string) => ({ bot_id: `id-${name}`, status: 'queued' as const, reason: null, task_id: 7 })
const missed = (name: string, status: 'skipped' | 'denied' | 'failed', reason: string) => ({ bot_id: `id-${name}`, status, reason, task_id: null })

const texts = (selector: string) => Array.from(document.querySelectorAll(selector)).map(el => el.textContent?.trim())
const listed = () => texts('[data-test="rebalance-items"] .el-table__body a')
const saveButton = () => document.querySelector<HTMLButtonElement>('[data-test="rebalance-save"]')!
const click = async (selector: string) => {
  document.querySelector<HTMLElement>(selector)!.click()
  await flushPromises()
}

let wrapper: VueWrapper

async function open() {
  wrapper = mount(RuntimeRebalanceDialog, { props: { visible: true }, global: { plugins: [ElementPlus, i18n, router] }, attachTo: document.body })
  await flushPromises()
}

describe('RuntimeRebalanceDialog when something does not go through', () => {
  beforeEach(() => {
    planApi.mockReset()
    applyApi.mockReset()
    // 「确定要排吗」默认同意，只有取消那条用真的；没排上的说明一律用真的弹窗，看用户读到什么。
    vi.spyOn(ElMessageBox, 'confirm').mockResolvedValue('confirm' as never)
  })
  afterEach(() => {
    wrapper.unmount()
    ElMessage.closeAll()
    ElMessageBox.close()
    document.body.innerHTML = ''
    vi.restoreAllMocks()
  })

  it('names who was not queued and why, stays open and recomputes the plan', async () => {
    planApi.mockResolvedValueOnce(planOf(move('one'), move('two'))).mockResolvedValue(planOf(move('two')))
    applyApi.mockResolvedValue({
      items: [queued('one'), missed('two', 'denied', '这位员工固定了模型，不换到另一种 AI')], counts: { queued: 1, denied: 1 },
    })
    await open()
    expect(listed()).toEqual(['one', 'two'])

    await click('[data-test="rebalance-save"]')
    expect(texts('.el-message--success')).toEqual(['已排 1 个切换作业'])
    expect(texts('.el-message-box__message')).toEqual(['1 位员工没排上：\ntwo：这位员工固定了模型，不换到另一种 AI'])

    // 点右上角的叉关掉说明，与点确定一样：外面的列表要刷新，方案要重算。
    await click('.el-message-box__headerbtn')
    expect(texts('.el-message--error')).toEqual([])
    expect(wrapper.emitted('changed')).toHaveLength(1)
    expect(wrapper.emitted('update:visible')).toBeUndefined()
    expect(planApi).toHaveBeenCalledTimes(2)
    expect(listed()).toEqual(['two'])
  })

  it('does not claim success when nobody was queued', async () => {
    planApi.mockResolvedValue(planOf(move('one'), move('two')))
    applyApi.mockResolvedValue({
      items: [missed('one', 'skipped', '员工已不在原来的运行时上，请重新计算'), missed('two', 'failed', '排队失败，请稍后再试')], counts: { skipped: 1, failed: 1 },
    })
    await open()
    await click('[data-test="rebalance-save"]')
    expect(texts('.el-message-box__message')).toEqual(['2 位员工没排上：\none：员工已不在原来的运行时上，请重新计算\ntwo：排队失败，请稍后再试'])
    expect(texts('.el-message--success')).toEqual([])

    await click('.el-message-box__btns .el-button--primary')
    expect(wrapper.emitted('update:visible')).toBeUndefined()
    expect(planApi).toHaveBeenCalledTimes(2)
  })

  it('shows the error when saving fails, keeps the choices and allows another try', async () => {
    planApi.mockResolvedValue(planOf(move('one'), move('two')))
    applyApi.mockRejectedValueOnce(new ApiError(503, 503, '数据库繁忙，稍后再试'))
      .mockResolvedValue({ items: [queued('one'), queued('two')], counts: { queued: 2 } })
    await open()
    await click('[data-test="rebalance-save"]')
    expect(texts('.el-message--error')).toEqual(['数据库繁忙，稍后再试'])
    expect(wrapper.emitted('changed')).toBeUndefined()
    expect(wrapper.emitted('update:visible')).toBeUndefined()
    expect(saveButton().textContent).toContain('2')

    await click('[data-test="rebalance-save"]')
    expect(applyApi).toHaveBeenCalledTimes(2)
    expect(applyApi.mock.calls[1]).toEqual(applyApi.mock.calls[0])
    expect(texts('.el-message--success')).toEqual(['已排 2 个切换作业'])
    expect(wrapper.emitted('update:visible')).toEqual([[false]])
  })

  it('submits nothing when the confirmation is cancelled', async () => {
    vi.mocked(ElMessageBox.confirm).mockRestore()
    planApi.mockResolvedValue(planOf(move('one'), move('two')))
    await open()
    await click('[data-test="rebalance-save"]')
    await click('.el-message-box__btns .el-button:not(.el-button--primary)')
    expect(applyApi).not.toHaveBeenCalled()
    expect(wrapper.emitted('changed')).toBeUndefined()
    expect(wrapper.emitted('update:visible')).toBeUndefined()
    expect(saveButton().textContent).toContain('2')
  })

  it('shows the error when the plan cannot be computed, and recovers on recompute', async () => {
    planApi.mockRejectedValueOnce(new ApiError(503, 503, '数据库繁忙，稍后再试')).mockResolvedValue(planOf(move('one')))
    await open()
    expect(texts('[data-test="runtime-rebalance-dialog"] .el-alert__title')).toEqual(['数据库繁忙，稍后再试'])
    expect(document.querySelector('[data-test="rebalance-items"]')).toBeNull()
    expect(saveButton().disabled).toBe(true)

    await click('.el-dialog__footer .el-button') // 重新计算
    expect(texts('[data-test="runtime-rebalance-dialog"] .el-alert__title')).toEqual([])
    expect(listed()).toEqual(['one'])
    expect(saveButton().disabled).toBe(false)
  })
})
