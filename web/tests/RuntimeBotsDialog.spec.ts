import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { createMemoryHistory, createRouter } from 'vue-router'
import { describe, expect, it, vi } from 'vitest'

const { usage } = vi.hoisted(() => ({
  usage: (name: string, input: number | null, cost: number | null = null) => ({
    bot_id: `id-${name}`, bot_key: name, name, avatar_url: null, kind: 'standard', enabled: true, model: 'claude-sonnet',
    relay_id: 'r1', runtime_name: 'runtime-02', model_provider: 'claude', messages: input == null ? 0 : 3,
    input_tokens: input, output_tokens: input == null ? null : 10, cache_read_tokens: null, cache_creation_tokens: null,
    cost_usd: cost, tokens_measured: input == null ? 0 : 3, cost_measured: cost == null ? 0 : 3,
  }),
}))

vi.mock('@/api/runtimeNodes', () => ({
  runtimeBotUsage: vi.fn().mockResolvedValue({ days: 7, since: '2026-12-04T00:00:00Z', items: [usage('idle', null), usage('busy', 1500, 1.25)] }),
}))
import { runtimeBotUsage } from '@/api/runtimeNodes'
import { i18n } from '@/i18n'
import RuntimeBotsDialog from '@/components/RuntimeBotsDialog.vue'

const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/bots/:id', name: 'bot-detail', component: { template: '<div />' } }] })

describe('RuntimeBotsDialog', () => {
  it('lists bound bots sorted by token usage and reloads when the window changes', async () => {
    mount(RuntimeBotsDialog, { props: { visible: true, relayIds: ['r1'], title: 'runtime-02 · Claude' }, global: { plugins: [ElementPlus, i18n, router] }, attachTo: document.body })
    await flushPromises()
    expect(runtimeBotUsage).toHaveBeenCalledWith(['r1'], 7)
    const dialog = document.querySelector('[data-test="runtime-bots-dialog"]')!
    const names = Array.from(dialog.querySelectorAll('.el-table__body .bot-cell a')).map(a => a.textContent?.trim())
    expect(names).toEqual(['busy', 'idle'])
    expect(dialog.textContent).toContain('$1')
    expect(dialog.textContent).not.toContain('$1.25')
    const bars = Array.from(dialog.querySelectorAll<HTMLElement>('.el-table__body [data-test="runtime-bots-bar"]')).map(b => b.style.width)
    expect(bars).toEqual(['100%', '0%'])
    ;(dialog.querySelectorAll('.el-radio-button__original-radio')[2] as HTMLInputElement).click()
    await flushPromises()
    expect(runtimeBotUsage).toHaveBeenLastCalledWith(['r1'], 30)
  })
})
