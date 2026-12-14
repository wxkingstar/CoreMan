import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus, { ElMessageBox } from 'element-plus'
import { createMemoryHistory, createRouter } from 'vue-router'
import { describe, expect, it, vi } from 'vitest'

const { item, plan } = vi.hoisted(() => {
  const side = (relay: string, runtime: string, provider: string, model: string) => ({ relay_id: relay, runtime, provider, model })
  const item = (name: string, changed: boolean, extra: Record<string, unknown> = {}) => ({
    bot_id: `id-${name}`, bot_key: name, name, avatar_url: null, model_pinned: false, weekly_tokens: 1_500_000, messages: 9,
    changed, movable: true, reason: changed ? 'over' : 'fits', lossy: changed,
    from: side('r1', 'node-1 / claude', 'claude', 'claude-sonnet'),
    to: changed ? side('r2', 'node-2 / codex', 'codex', 'codex/gpt-5') : side('r1', 'node-1 / claude', 'claude', 'claude-sonnet'),
    ...extra,
  })
  const plan = {
    computed_at: '2026-12-12T00:00:00Z', target_pct: 90, fill_pct: 70, priority: ['claude', 'antigravity', 'codex', 'minimax', 'opencode'], assistants: 1,
    pools: [{
      provider: 'claude', account: 'a@example.com', runtimes: [{ relay_id: 'r1', name: 'node-1 / claude' }], state: 'ok',
      used_7d: 60, resets_7d: '2026-12-15T00:00:00Z', used_5h: 10, resets_5h: null, capacity_tokens: 1500, capacity_source: 'measured',
      window_tokens: 900, projected_before: 94.3, projected_after: 71.4, week_before: 100, week_after: 60, peak_before: 120, peak_after: 60, share_5h: 0.1, share_5h_source: 'history', bots_before: 3, bots_after: 2,
    }],
    items: [
      item('moved', true), item('pinned', true, { model_pinned: true, lossy: false }),
      item('upgrade', true, { reason: 'priority' }), item('kept', false),
    ],
  }
  return { item, plan }
})

vi.mock('@/api/runtimeNodes', () => ({
  runtimeRebalance: {
    plan: vi.fn().mockResolvedValue(plan),
    apply: vi.fn().mockResolvedValue({ items: [{ bot_id: 'id-moved', status: 'queued', reason: null, task_id: 7 }], counts: { queued: 1 } }),
  },
}))
import { runtimeRebalance } from '@/api/runtimeNodes'
import { i18n } from '@/i18n'
import RuntimeRebalanceDialog from '@/components/RuntimeRebalanceDialog.vue'

const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/bots/:id', name: 'bot-detail', component: { template: '<div />' } }] })

describe('RuntimeRebalanceDialog', () => {
  it('previews the changes, lets some be unchecked, and saves only the checked ones', async () => {
    expect(item('x', false).changed).toBe(false)
    vi.spyOn(ElMessageBox, 'confirm').mockResolvedValue('confirm' as never)
    const wrapper = mount(RuntimeRebalanceDialog, { props: { visible: true }, global: { plugins: [ElementPlus, i18n, router] }, attachTo: document.body })
    await flushPromises()
    expect(runtimeRebalance.plan).toHaveBeenCalledTimes(1)
    const dialog = document.querySelector('[data-test="runtime-rebalance-dialog"]')!
    // 默认只列要换的；都勾上，只是为了换到更优先的 AI 的那位除外。
    const body = dialog.querySelector('[data-test="rebalance-items"] .el-table__body')!
    const names = Array.from(body.querySelectorAll('a')).map(a => a.textContent?.trim())
    expect(names).toEqual(['moved', 'pinned', 'upgrade'])
    expect(body.querySelectorAll('[data-test="rebalance-target"] img')[0].getAttribute('src')).toBe('/providers/openai.svg')
    const save = dialog.querySelector<HTMLButtonElement>('[data-test="rebalance-save"]')!
    expect(save.textContent).toContain('2')
    // 账号的预计用量条：方案后 71%。
    expect(dialog.querySelector<HTMLElement>('[data-test="rebalance-after-bar"]')!.style.width).toBe('71.4%')
    // 整周负载：方案前 100%，方案后 60%。
    expect(dialog.querySelector('[data-test="rebalance-week"]')!.textContent?.replace(/\s+/g, '')).toBe('100%60%')
    expect(dialog.querySelector('[data-test="rebalance-peak"]')!.textContent?.replace(/\s+/g, '')).toBe('120%60%')

    // 去掉第二位再保存：只排第一位。
    const boxes = body.querySelectorAll<HTMLInputElement>('.el-checkbox__original')
    boxes[1].click()
    await flushPromises()
    expect(save.textContent).toContain('1')
    save.click()
    await flushPromises()
    expect(runtimeRebalance.apply).toHaveBeenCalledWith([{ bot_id: 'id-moved', from_relay_id: 'r1', to_relay_id: 'r2', model: 'codex/gpt-5' }])
    expect(wrapper.emitted('changed')).toHaveLength(1)
    expect(wrapper.emitted('update:visible')).toEqual([[false]])
  })
})
