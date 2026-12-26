import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus, { ElMessage } from 'element-plus'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

vi.mock('@/api/admin', () => ({
  relays: { list: vi.fn(), models: vi.fn() },
  bots: { get: vi.fn(), switchRelay: vi.fn(), startSwitch: vi.fn(), switchJob: vi.fn(), cancelSwitch: vi.fn() },
}))
vi.mock('@/api/workspace', () => ({ workspace: { preview: vi.fn() } }))

import { bots, relays } from '@/api/admin'
import { ApiError } from '@/api/client'
import type { BotOut, RelayOut, SwitchJobOut } from '@/api/types'
import { workspace, type SwitchPreview } from '@/api/workspace'
import { i18n } from '@/i18n'
import { VERSION_CONFLICT_CODE } from '@/utils/errors'
import SwitchRelayDialog from '@/views/SwitchRelayDialog.vue'

const t = i18n.global.t
const bot = { id: 'b1', version: 5, relay_server_id: 'r1', model: 'claude/a', backend: 'claude', bot_key: 'demo-bot', working_dir: '/home/ai/demo-bot' } as unknown as BotOut
const relay = (id: string) => ({
  id, name: `node-${id}`, runtime_node_id: id, runtime_name: `node-${id}`, model_provider: 'claude', unavailable_reason: null, runtime_online: true,
  workspace_root: '/home/ai', team_name: null, rate_limit_5h_used_pct: null, rate_limit_7d_used_pct: null,
}) as unknown as RelayOut
const target = (over: Partial<SwitchPreview> = {}): SwitchPreview => ({ directory: '/home/ai/demo-bot', exists: true, empty: false, owned: true, marked: true, source_online: true, shared: false, memory_snapshot_at: null, ...over })
const job = (over: Partial<SwitchJobOut> = {}): SwitchJobOut => ({ task_id: 9, status: 'running', phase: null, result: null, error: null, ...over })
const succeeded = job({ status: 'succeeded', result: { ok: true, old_relay_id: 'r1', new_relay_id: 'r2', old_model: 'claude/a', new_model: 'claude/a' }, bot: { ...bot, relay_server_id: 'r2' } })

const el = <T extends HTMLElement = HTMLElement>(name: string) => document.querySelector<T>(`[data-test="${name}"]`)
const click = async (name: string) => { el(name)!.click(); await flushPromises() }
const pick = async (id: string) => { document.querySelector<HTMLElement>(`[data-test="pick-${id}"] input`)!.click(); await flushPromises() }
const submittable = () => !el('switch-confirm')!.hasAttribute('disabled')
/** 下拉框的选项挂在页面末尾，按文字点选。 */
const options = () => [...document.querySelectorAll<HTMLElement>('.el-select-dropdown__item')]
const choose = async (text: string) => { options().find((o) => o.textContent?.trim() === text)!.click(); await flushPromises() }
const consent = () => [...document.querySelectorAll<HTMLElement>('.switch-form .el-checkbox')].find((box) => box.textContent?.includes(t('workspaceFiles.consent')))

async function render() {
  const wrapper = mount(SwitchRelayDialog, { props: { bot, visible: true }, global: { plugins: [ElementPlus, i18n] }, attachTo: document.body })
  await flushPromises()
  return wrapper
}

describe('switching an employee to another runtime or model', () => {
  beforeEach(() => {
    // 轮询间隔用假时钟推进；flushPromises 依赖的 setImmediate 等保持真实。
    vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval', 'setTimeout', 'clearTimeout', 'Date'] })
    vi.resetAllMocks()
    vi.mocked(relays.list).mockResolvedValue({ items: [relay('r1'), relay('r2'), relay('r3')], total: 3, page: 1, per_page: 200 })
    vi.mocked(relays.models).mockResolvedValue({ provider: 'claude', mode: 'inherit', models: ['claude/a', 'claude/b'], default: 'claude/a' } as never)
    vi.mocked(workspace.preview).mockResolvedValue(target())
    vi.mocked(bots.startSwitch).mockResolvedValue({ task_id: 9 })
    vi.mocked(bots.cancelSwitch).mockResolvedValue({ task_id: 9 })
    for (const kind of ['success', 'info', 'warning', 'error'] as const) vi.spyOn(ElMessage, kind).mockReturnValue({ close: () => {} })
  })
  afterEach(() => { vi.useRealTimers(); vi.restoreAllMocks(); document.body.innerHTML = '' })

  describe('changing only the model', () => {
    it('saves the chosen model on the spot, against the version that was opened', async () => {
      const result = { old_relay_id: 'r1', new_relay_id: 'r1', old_model: 'claude/a', new_model: 'claude/b', bot: { ...bot, model: 'claude/b', version: 6 } }
      vi.mocked(bots.switchRelay).mockResolvedValue(result)
      const wrapper = await render()
      expect(submittable()).toBe(false)
      await choose('claude/b')
      await click('switch-confirm')
      expect(bots.switchRelay).toHaveBeenCalledWith('b1', { relay_server_id: 'r1', model: 'claude/b' }, 5)
      expect(wrapper.emitted('switched')).toEqual([[result]])
      expect(wrapper.emitted('update:visible')).toEqual([[false]])
      expect(ElMessage.success).toHaveBeenCalledWith(t('bots.switch.done'))
      // 同一台机器、同一个目录：不排后台搬迁作业。
      expect(bots.startSwitch).not.toHaveBeenCalled()
      wrapper.unmount()
    })

    // 别人刚改过这个员工：先提示，再点一次才用新版本号保存，不能一直带旧的。
    it('asks to try again after someone else changed the employee, then saves against the new version', async () => {
      vi.mocked(bots.switchRelay).mockRejectedValueOnce(new ApiError(409, VERSION_CONFLICT_CODE, '已被其他操作修改')).mockResolvedValue({ bot } as never)
      vi.mocked(bots.get).mockResolvedValue({ ...bot, version: 8 } as never)
      const wrapper = await render()
      await choose('claude/b')
      await click('switch-confirm')
      expect(ElMessage.warning).toHaveBeenCalledWith(t('common.conflictReloaded'))
      expect(ElMessage.success).not.toHaveBeenCalled()
      expect(wrapper.emitted('update:visible')).toBeUndefined()
      await click('switch-confirm')
      expect(vi.mocked(bots.switchRelay).mock.calls.map(([, body, version]) => [body.model, version])).toEqual([['claude/b', 5], ['claude/b', 8]])
      expect(wrapper.emitted('update:visible')).toEqual([[false]])
      wrapper.unmount()
    })

    it('shows why it was refused and stays open for another try', async () => {
      vi.mocked(bots.switchRelay).mockRejectedValue(new Error('该运行时不支持这个模型'))
      const wrapper = await render()
      await choose('claude/b')
      await click('switch-confirm')
      expect(ElMessage.error).toHaveBeenCalledWith('该运行时不支持这个模型')
      expect(ElMessage.success).not.toHaveBeenCalled()
      expect(wrapper.emitted('switched')).toBeUndefined()
      expect(wrapper.emitted('update:visible')).toBeUndefined()
      expect(submittable()).toBe(true)
      wrapper.unmount()
    })
  })

  describe('cancelling a running switch', () => {
    it('asks the server to cancel that job and reports it as not switched', async () => {
      vi.mocked(bots.switchJob).mockResolvedValue(job({ phase: '搬运文件' }))
      const wrapper = await render()
      await pick('r2')
      expect(el('switch-cancel-job')).toBeNull()
      await click('switch-confirm')
      expect(bots.startSwitch).toHaveBeenCalledTimes(1)
      expect(el('switch-cancel-job')).not.toBeNull()
      await click('switch-cancel-job')
      expect(bots.cancelSwitch).toHaveBeenCalledWith('b1', 9)
      expect(ElMessage.info).toHaveBeenCalledWith(t('bots.switch.cancelRequested'))

      // 取消是请求：作业真正停下之前继续等，停下后说明没有切换，对话框恢复可用。
      await vi.advanceTimersByTimeAsync(1000)
      expect(el('switch-steps')!.textContent).toContain('搬运文件')
      vi.mocked(bots.switchJob).mockResolvedValue(job({ status: 'cancelled', error: '已取消，仍在原来的运行时' }))
      await vi.advanceTimersByTimeAsync(1000)
      expect(ElMessage.error).toHaveBeenCalledWith('已取消，仍在原来的运行时')
      expect(ElMessage.success).not.toHaveBeenCalled()
      expect(wrapper.emitted('switched')).toBeUndefined()
      expect(wrapper.emitted('update:visible')).toBeUndefined()
      expect(el('switch-cancel-job')).toBeNull()
      expect(submittable()).toBe(true)
      wrapper.unmount()
    })

    it('says so when it is too late to cancel, and still reports the finished switch', async () => {
      vi.mocked(bots.cancelSwitch).mockRejectedValue(new Error('切换已经完成，不能取消'))
      vi.mocked(bots.switchJob).mockResolvedValue(succeeded)
      const wrapper = await render()
      await pick('r2')
      await click('switch-confirm')
      await click('switch-cancel-job')
      expect(ElMessage.error).toHaveBeenCalledWith('切换已经完成，不能取消')
      expect(ElMessage.info).not.toHaveBeenCalled()
      await vi.advanceTimersByTimeAsync(1000)
      expect(wrapper.emitted('switched')).toHaveLength(1)
      wrapper.unmount()
    })
  })

  // 源机器离线时拿不到当前文件：不能选「复制」，还要本人同意用平台存的记忆快照。
  describe('while the current runtime is offline', () => {
    const snapshot = '2026-11-01T00:00:00Z'

    it('needs both consent to the stored memory and an existing directory', async () => {
      vi.mocked(workspace.preview).mockResolvedValue(target({ source_online: false, memory_snapshot_at: snapshot }))
      const wrapper = await render()
      await pick('r2')
      const form = document.querySelector('.switch-form')!
      expect(form.textContent).toContain(t('workspaceFiles.offline'))
      expect(form.textContent).toContain(`${t('workspaceFiles.snapshot')}: ${snapshot}`)
      expect(submittable()).toBe(false)
      consent()!.click(); await flushPromises()
      // 同意了，但还是「复制当前文件」：照样不行。
      expect(submittable()).toBe(false)
      await choose(t('workspaceFiles.existing'))
      expect(submittable()).toBe(true)
      consent()!.click(); await flushPromises()
      expect(submittable()).toBe(false)
      consent()!.click(); await flushPromises()
      await click('switch-confirm')
      expect(bots.startSwitch).toHaveBeenCalledWith('b1', { relay_server_id: 'r2', model: 'claude/a', workspace_mode: 'existing', target_directory: '/home/ai/demo-bot', allow_stored_memory: true }, 5)
      wrapper.unmount()
    })

    it('cannot be agreed to when no memory snapshot was ever stored', async () => {
      vi.mocked(workspace.preview).mockResolvedValue(target({ source_online: false }))
      const wrapper = await render()
      await pick('r2')
      await choose(t('workspaceFiles.existing'))
      expect(consent()!.querySelector('input')!.disabled).toBe(true)
      expect(document.querySelector('.switch-form')!.textContent).toContain(`${t('workspaceFiles.snapshot')}: —`)
      expect(submittable()).toBe(false)
      wrapper.unmount()
    })

    it('blocks again when a later check finds no snapshot', async () => {
      vi.mocked(workspace.preview).mockResolvedValueOnce(target({ source_online: false, memory_snapshot_at: snapshot })).mockResolvedValue(target({ source_online: false }))
      const wrapper = await render()
      await pick('r2')
      await choose(t('workspaceFiles.existing'))
      consent()!.click(); await flushPromises()
      expect(submittable()).toBe(true)
      await wrapper.findAllComponents({ name: 'ElInput' }).find((input) => (input.element.querySelector('input') as HTMLInputElement | null)?.value === '/home/ai/demo-bot')!.get('input').setValue('/home/ai/other')
      await vi.advanceTimersByTimeAsync(600)
      expect(workspace.preview).toHaveBeenLastCalledWith('b1', 'r2', '/home/ai/other', expect.any(AbortSignal))
      expect(submittable()).toBe(false)
      wrapper.unmount()
    })

    it('asks for consent again after picking another runtime', async () => {
      vi.mocked(workspace.preview).mockResolvedValue(target({ source_online: false, memory_snapshot_at: snapshot }))
      const wrapper = await render()
      await pick('r2')
      await choose(t('workspaceFiles.existing'))
      consent()!.click(); await flushPromises()
      expect(submittable()).toBe(true)
      await pick('r3')
      expect(consent()!.querySelector('input')!.checked).toBe(false)
      expect(submittable()).toBe(false)
      wrapper.unmount()
    })

    it('says nothing about it when the runtime is online', async () => {
      const wrapper = await render()
      await pick('r2')
      expect(document.querySelector('.switch-form')!.textContent).not.toContain(t('workspaceFiles.offline'))
      expect(consent()).toBeUndefined()
      expect(submittable()).toBe(true)
      await click('switch-confirm')
      expect(bots.startSwitch).toHaveBeenCalledWith('b1', expect.objectContaining({ allow_stored_memory: false }), 5)
      wrapper.unmount()
    })
  })

  describe('when something goes wrong along the way', () => {
    it('keeps waiting through a failed progress check', async () => {
      vi.mocked(bots.switchJob).mockRejectedValueOnce(new Error('连接中断')).mockResolvedValue(succeeded)
      const wrapper = await render()
      await pick('r2')
      await click('switch-confirm')
      await vi.advanceTimersByTimeAsync(1000)
      expect(bots.switchJob).toHaveBeenCalledTimes(1)
      expect(el('switch-steps')).not.toBeNull()
      expect(ElMessage.error).not.toHaveBeenCalled()
      await vi.advanceTimersByTimeAsync(1000)
      expect(ElMessage.success).toHaveBeenCalledWith(t('bots.switch.done'))
      expect(wrapper.emitted('switched')).toHaveLength(1)
      wrapper.unmount()
    })

    it('stops checking once the page is left; the job carries on by itself', async () => {
      vi.mocked(bots.switchJob).mockResolvedValue(succeeded)
      const wrapper = await render()
      await pick('r2')
      await click('switch-confirm')
      expect(bots.startSwitch).toHaveBeenCalledTimes(1)
      wrapper.unmount()
      await vi.advanceTimersByTimeAsync(5000)
      expect(bots.switchJob).not.toHaveBeenCalled()
      expect(bots.cancelSwitch).not.toHaveBeenCalled()
      expect(ElMessage.success).not.toHaveBeenCalled()
      expect(ElMessage.error).not.toHaveBeenCalled()
    })

    it('offers no model and cannot be submitted when the target’s models fail to load', async () => {
      const wrapper = await render()
      vi.mocked(relays.models).mockRejectedValue(new Error('运行时没有响应'))
      await pick('r2')
      expect(ElMessage.error).toHaveBeenCalledWith('运行时没有响应')
      // 上一台的模型不能留着：选了就会把不支持的模型提交给新的运行时。
      expect(options().map((o) => o.textContent?.trim())).not.toContain('claude/a')
      expect(el('switch-target')!.textContent).toBe('node-r2')
      expect(submittable()).toBe(false)
      wrapper.unmount()
    })
  })
})
