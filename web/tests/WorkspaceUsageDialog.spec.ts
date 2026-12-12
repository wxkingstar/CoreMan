import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus, { ElMessageBox } from 'element-plus'
import { beforeEach, describe, expect, it, vi } from 'vitest'

const { copy } = vi.hoisted(() => {
  const copy = (id: string, stage: string, extra: Record<string, unknown> = {}) => ({
    id, bot_id: 'b1', bot_key: 'demo-bot', bot_name: 'Demo', relay_server_id: 'r1', relay_name: 'node-1 / claude', working_dir: `/home/ai/${id}`,
    stage, source: stage === 'found' ? 'node' : 'switch', left_at: stage === 'found' ? null : '2026-12-01T00:00:00Z', size_bytes: 5 * 1024 ** 3,
    next_step: stage === 'found' ? null : 'slim', next_at: stage === 'found' ? null : '2026-12-08T00:00:00Z', error_code: null, ...extra,
  })
  return { copy }
})
vi.mock('@/api/workspace', () => ({
  workspaceFleet: {
    usage: vi.fn().mockResolvedValue({
      limits: { relay: { files: 50000, bytes: 4 * 1024 ** 3 }, direct: { files: 200000, bytes: 32 * 1024 ** 3 } },
      items: [{
        bot_id: 'b1', bot_key: 'demo-bot', bot_name: 'Demo', relay_name: 'node-1 / claude', working_dir: '/home/ai/a', measured_at: '2026-12-12T00:00:00Z', warnings: ['over_relay'],
        usage: { bytes: 6 * 1024 ** 3, files: 81000, transfer_files: 62000, transfer_bytes: 5 * 1024 ** 3, partial: false, disk: {}, parts: { worktrees: 3 * 1024 ** 3 }, worktrees: { count: 0, stale: 0, stale_bytes: 0, items: [] } },
      }],
    }),
    copies: vi.fn().mockResolvedValue({ enabled: true, slim_after_days: 7, remove_after_days: 30, items: [copy('found', 'found'), copy('old', 'full')] }),
    confirm: vi.fn().mockResolvedValue({ id: 'found', stage: 'full', left_at: '2026-12-12T00:00:00Z' }),
    drop: vi.fn().mockResolvedValue({ id: 'old' }),
  },
}))
import { workspaceFleet } from '@/api/workspace'
import { i18n } from '@/i18n'
import WorkspaceUsageDialog from '@/components/WorkspaceUsageDialog.vue'

describe('WorkspaceUsageDialog', () => {
  beforeEach(() => { vi.clearAllMocks() })
  it('lists every working directory with its warnings and the copies left behind', async () => {
    const wrapper = mount(WorkspaceUsageDialog, { props: { visible: true }, global: { plugins: [ElementPlus, i18n] }, attachTo: document.body })
    await flushPromises()
    const usage = document.querySelector('[data-test="fleet-usage"]')!
    expect(usage.textContent).toContain('Demo')
    expect(usage.textContent).toContain('6.0 GB')
    expect(usage.querySelectorAll('.el-tag--danger')).toHaveLength(1)
    const copies = document.querySelector('[data-test="workspace-copies"]')!
    expect(copies.textContent).toContain('/home/ai/found')
    // 只有节点报上来、还没确认的那条带确认按钮。
    expect(copies.querySelectorAll('[data-test="copy-confirm"]')).toHaveLength(1)
    expect(copies.querySelectorAll('[data-test="copy-drop"]')).toHaveLength(2)
    wrapper.unmount()
  })
  it('confirms a copy the node reported only after the administrator agrees', async () => {
    const ask = vi.spyOn(ElMessageBox, 'confirm').mockRejectedValueOnce('cancel').mockResolvedValue('confirm' as never)
    const wrapper = mount(WorkspaceUsageDialog, { props: { visible: true }, global: { plugins: [ElementPlus, i18n] }, attachTo: document.body })
    await flushPromises()
    const button = () => document.querySelector<HTMLButtonElement>('[data-test="copy-confirm"]')!
    button().click()
    await flushPromises()
    expect(workspaceFleet.confirm).not.toHaveBeenCalled()
    button().click()
    await flushPromises()
    expect(ask.mock.calls[1][0]).toContain('/home/ai/found')
    expect(workspaceFleet.confirm).toHaveBeenCalledWith('found')
    expect(workspaceFleet.copies).toHaveBeenCalledTimes(2)
    wrapper.unmount()
  })
  it('withdraws a registration', async () => {
    vi.spyOn(ElMessageBox, 'confirm').mockResolvedValue('confirm' as never)
    const wrapper = mount(WorkspaceUsageDialog, { props: { visible: true }, global: { plugins: [ElementPlus, i18n] }, attachTo: document.body })
    await flushPromises()
    document.querySelectorAll<HTMLButtonElement>('[data-test="copy-drop"]')[1].click()
    await flushPromises()
    expect(workspaceFleet.drop).toHaveBeenCalledWith('old')
    wrapper.unmount()
  })
})
