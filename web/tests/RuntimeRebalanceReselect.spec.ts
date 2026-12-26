import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import ElementPlus, { ElMessageBox } from 'element-plus'
import { createMemoryHistory, createRouter } from 'vue-router'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { runtimeRebalance, type RebalanceItem, type RebalancePlan } from '@/api/runtimeNodes'
import RuntimeRebalanceDialog from '@/components/RuntimeRebalanceDialog.vue'
import { i18n } from '@/i18n'

const node = (n: number) => ({ relay_id: `r${n}`, runtime: `node-${n} / claude`, provider: 'claude', model: 'claude-sonnet' })
const move = (name: string, to = 2): RebalanceItem => ({
  bot_id: `id-${name}`, bot_key: name, name, avatar_url: null, model_pinned: false, weekly_tokens: 1_000, messages: 3,
  changed: to !== 1, movable: true, reason: to === 1 ? 'fits' : 'over', lossy: false, from: node(1), to: node(to),
})
const plan = (...items: RebalanceItem[]): RebalancePlan => ({
  computed_at: '2026-12-12T00:00:00Z', target_pct: 90, fill_pct: 70, priority: ['claude'], pools: [], items, assistants: 0,
})
const planApi = vi.spyOn(runtimeRebalance, 'plan'), applyApi = vi.spyOn(runtimeRebalance, 'apply')
const saveButton = () => document.querySelector<HTMLButtonElement>('[data-test="rebalance-save"]')!
const click = async (selector: string) => { document.querySelector<HTMLElement>(selector)!.click(); await flushPromises() }
const recompute = () => click('.el-dialog__footer .el-button')
const submitted = () => applyApi.mock.calls[0][0].map(m => [m.bot_id, m.to_relay_id])

let wrapper: VueWrapper
async function open() {
  const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/bots/:id', name: 'bot-detail', component: { template: '<div />' } }] })
  wrapper = mount(RuntimeRebalanceDialog, { props: { visible: true }, global: { plugins: [ElementPlus, i18n, router] }, attachTo: document.body }) as VueWrapper
  await flushPromises()
}
beforeEach(() => {
  planApi.mockReset()
  applyApi.mockReset().mockResolvedValue({ items: [], counts: { queued: 1 } })
  vi.spyOn(ElMessageBox, 'confirm').mockResolvedValue('confirm' as never)
})
afterEach(() => { wrapper.unmount(); document.body.innerHTML = '' })

it('重新计算后不再要换的员工，不计入也不提交', async () => {
  planApi.mockResolvedValueOnce(plan(move('one'), move('two'))).mockResolvedValue(plan(move('one', 1), move('two')))
  await open(); await recompute()
  expect(saveButton().textContent).toContain(i18n.global.t('runtimeRebalance.save', { n: 1 }))
  await click('[data-test="rebalance-save"]')
  expect(submitted()).toEqual([['id-two', 'r2']])
})

it('重新计算后去处变了，按页面上显示的新去处提交', async () => {
  planApi.mockResolvedValueOnce(plan(move('one'))).mockResolvedValue(plan(move('one', 3)))
  await open(); await recompute()
  expect(document.querySelector('[data-test="rebalance-target"]')!.textContent).toContain('node-3')
  await click('[data-test="rebalance-save"]')
  expect(submitted()).toEqual([['id-one', 'r3']])
})

it('重新计算失败后没有方案，保存不可点', async () => {
  planApi.mockResolvedValueOnce(plan(move('one'))).mockRejectedValue(new Error('稍后再试'))
  await open()
  expect(saveButton().disabled).toBe(false)
  await recompute()
  expect(saveButton().disabled).toBe(true)
})
