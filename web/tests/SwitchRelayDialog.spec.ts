import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus, { ElMessage } from 'element-plus'
import { describe, expect, it, vi } from 'vitest'

// vi.mock() 的工厂会被提升到模块顶部，直接引用模块级 const 会 ReferenceError；
// vi.hoisted() 先于它执行，返回值可以安全地在工厂里用（同 BotsView.spec）。
const { relayRow } = vi.hoisted(() => ({
  relayRow: (id: string, provider: string, def: string) => ({
    unavailable_reason: null,
    id, name: id, runtime_node_id: 'n1', runtime_name: 'node-1', relay_url: 'http://h:1', model_provider: provider,
    default_model: def, effective_models: [def], team_id: null, team_name: null, is_active: true,
    health_status: 'healthy', health_checked_at: null, health_detail: null,
    rate_limit_5h_used_pct: 10, rate_limit_7d_used_pct: null, version: 1,
  }),
}))

vi.mock('@/api/admin', () => ({
  relays: {
    list: vi.fn().mockResolvedValue({
      items: [relayRow('r1', 'claude', 'vllm/claude-sonnet-4-6'), relayRow('r2', 'codex', 'codex/gpt-5.5')],
      total: 2, page: 1, per_page: 200,
    }),
    models: vi.fn().mockImplementation(async (id: string) => id === 'r2'
      ? { provider: 'codex', mode: 'inherit', models: ['codex/gpt-5.5'], default: 'codex/gpt-5.5' }
      : { provider: 'claude', mode: 'inherit', models: ['vllm/claude-sonnet-4-6'], default: 'vllm/claude-sonnet-4-6' }),
  },
  bots: {
    get: vi.fn().mockResolvedValue({ id: 'b1', version: 7 }),
    switchRelay: vi.fn().mockResolvedValue({
      old_relay_id: 'r1', new_relay_id: 'r2',
      old_model: 'vllm/claude-sonnet-4-6', new_model: 'codex/gpt-5.5',
      bot: { id: 'b1', version: 2 },
    }),
    // 换实例或目录走后台切换作业：先拿 task_id，再轮询到结束。
    startSwitch: vi.fn().mockResolvedValue({ task_id: 9 }),
    switchJob: vi.fn().mockResolvedValue({
      task_id: 9, status: 'succeeded', phase: null, error: null,
      result: { ok: true, old_relay_id: 'r1', new_relay_id: 'r2', old_model: 'vllm/claude-sonnet-4-6', new_model: 'codex/gpt-5.5' },
      bot: { id: 'b1', version: 2 },
    }),
    cancelSwitch: vi.fn().mockResolvedValue({ task_id: 9 }),
  },
}))

vi.mock('@/api/workspace', () => ({ workspace: { preview: vi.fn().mockResolvedValue({ directory: '/home/ai/project', exists: false, empty: true, owned: false, marked: false, source_online: true, shared: false, memory_snapshot_at: null }), get: vi.fn().mockResolvedValue({ state: 'migrating' }) } }))
import { workspace } from '@/api/workspace'
import { bots, relays } from '@/api/admin'
import { ApiError } from '@/api/client'
import { VERSION_CONFLICT_CODE } from '@/utils/errors'
import { i18n } from '@/i18n'
import SwitchRelayDialog from '@/views/SwitchRelayDialog.vue'

// 选中目标时自动检查一次默认目录，用例里再改目录检查时，先给这一次垫一个空目录的结果。
const fresh = { directory: '/home/ai/project', exists: false, empty: true, owned: false, marked: false, source_online: true, shared: false, memory_snapshot_at: null }

describe('SwitchRelayDialog', () => {
  it.each([false, true])('hides assistant nodes and their counts only for ordinary employees (assistant: %s)', async (assistant) => {
    vi.mocked(relays.list).mockResolvedValueOnce({ items: [
      relayRow('r1', 'claude', 'vllm/claude-sonnet-4-6'),
      { ...relayRow('r2', 'claude', 'vllm/claude-sonnet-4-6'), runtime_node_id: 'n2', assistant_pool: true },
      { ...relayRow('r3', 'codex', 'codex/gpt-5.5'), runtime_node_id: 'n2' },
      { ...relayRow('r4', 'codex', 'codex/gpt-5.5'), runtime_node_id: 'n3', assistant_sandbox: true },
    ] } as never)
    const bot = { id: 'b1', version: 1, relay_server_id: assistant ? 'r2' : 'r1', model: 'vllm/claude-sonnet-4-6', auto_switch_locked: assistant }
    const wrapper = mount(SwitchRelayDialog, { props: { bot: bot as never, visible: true }, global: { plugins: [ElementPlus, i18n] }, attachTo: document.body })
    await flushPromises()
    try {
      const shown = ['r1', 'r2', 'r3', 'r4'].filter(id => document.querySelector(`[data-test="pick-${id}"]`))
      expect(shown).toEqual(assistant ? ['r1', 'r2', 'r3', 'r4'] : ['r1'])
      expect(document.querySelector('[data-test="type-claude"]')?.textContent).toContain(assistant ? '2' : '1')
      expect(!!document.querySelector('[data-test="type-codex"]')).toBe(assistant)
    } finally {
      wrapper.unmount()
    }
  })
  it('shows when each quota window resets, but no stale quota for a logged-out backend', async () => {
    const resetsAt = new Date(Date.now() + 45 * 60000 - 5000).toISOString()
    vi.mocked(relays.list).mockResolvedValueOnce({ items: [
      { ...relayRow('r1', 'claude', 'vllm/claude-sonnet-4-6'), rate_limit_5h_resets_at: resetsAt },
      { ...relayRow('r2', 'codex', 'codex/gpt-5.5'), unavailable_reason: 'login_required' },
    ] } as never)
    const wrapper = mount(SwitchRelayDialog, { props: { bot: { id: 'b1', version: 1, relay_server_id: 'r1', model: 'vllm/claude-sonnet-4-6' } as never, visible: true }, global: { plugins: [ElementPlus, i18n] }, attachTo: document.body })
    await flushPromises()
    const bars = document.querySelectorAll('[data-test="quota-bar"]')
    expect(bars).toHaveLength(1)
    expect(bars[0].textContent).toContain('10%')
    expect(bars[0].textContent).toContain('45 分钟后重置')
    wrapper.unmount()
  })
  it('ample-capacity filter keeps runtimes under 70% in both windows plus the current one', async () => {
    vi.mocked(relays.list).mockResolvedValueOnce({ items: [
      { ...relayRow('r1', 'claude', 'vllm/claude-sonnet-4-6'), rate_limit_7d_used_pct: 90 },
      { ...relayRow('r2', 'codex', 'codex/gpt-5.5'), rate_limit_7d_used_pct: 97 },
      { ...relayRow('r3', 'claude', 'vllm/claude-sonnet-4-6'), rate_limit_5h_used_pct: 70 },
      { ...relayRow('r4', 'codex', 'codex/gpt-5.5'), rate_limit_5h_used_pct: null, rate_limit_7d_used_pct: 40 },
    ] } as never)
    const wrapper = mount(SwitchRelayDialog, { props: { bot: { id: 'b1', version: 1, relay_server_id: 'r1', model: 'vllm/claude-sonnet-4-6' } as never, visible: true }, global: { plugins: [ElementPlus, i18n] }, attachTo: document.body })
    await flushPromises()
    expect(document.querySelectorAll('.el-table img[src="/providers/openai.svg"]').length).toBe(2)
    ;(document.querySelector('[data-test="only-ample"] input') as HTMLInputElement).click()
    await flushPromises()
    const shown = ['r1', 'r2', 'r3', 'r4'].filter(id => document.querySelector(`[data-test="pick-${id}"]`))
    expect(shown).toEqual(['r1', 'r4'])
    wrapper.unmount()
  })
  it('type filter lists only the backends present and narrows the table to one', async () => {
    vi.mocked(relays.list).mockResolvedValueOnce({ items: [
      relayRow('r1', 'claude', 'vllm/claude-sonnet-4-6'),
      relayRow('r2', 'codex', 'codex/gpt-5.5'),
      relayRow('r3', 'codex', 'codex/gpt-5.5'),
    ] } as never)
    const wrapper = mount(SwitchRelayDialog, { props: { bot: { id: 'b1', version: 1, relay_server_id: 'r1', model: 'vllm/claude-sonnet-4-6' } as never, visible: true }, global: { plugins: [ElementPlus, i18n] }, attachTo: document.body })
    await flushPromises()
    expect(document.querySelector('[data-test="type-opencode"]')).toBeNull()
    expect(document.querySelector('[data-test="type-codex"]')?.textContent).toContain('2')
    ;(document.querySelector('[data-test="type-codex"] input') as HTMLInputElement).click()
    await flushPromises()
    const shown = ['r1', 'r2', 'r3'].filter(id => document.querySelector(`[data-test="pick-${id}"]`))
    expect(shown).toEqual(['r2', 'r3'])
    wrapper.unmount()
  })
  it('hides a logged-out backend but keeps the current one listed', async () => {
    vi.mocked(relays.list).mockResolvedValueOnce({ items: [
      { ...relayRow('r1', 'claude', 'vllm/claude-sonnet-4-6'), unavailable_reason: 'login_required' },
      { ...relayRow('r2', 'codex', 'codex/gpt-5.5'), unavailable_reason: 'login_required' },
      relayRow('r3', 'claude', 'vllm/claude-sonnet-4-6'),
    ] } as never)
    const wrapper = mount(SwitchRelayDialog, { props: { bot: { id: 'b1', version: 1, relay_server_id: 'r1', model: 'vllm/claude-sonnet-4-6' } as never, visible: true }, global: { plugins: [ElementPlus, i18n] }, attachTo: document.body })
    await flushPromises()
    expect(document.querySelector('[data-test="pick-r1"]')).not.toBeNull()
    expect(document.querySelector('[data-test="pick-r2"]')).toBeNull()
    expect(document.querySelector('[data-test="pick-r3"]')).not.toBeNull()
    wrapper.unmount()
  })
  it('lists only runtimes that can take the employee, plus the current one', async () => {
    vi.mocked(relays.list).mockResolvedValueOnce({ items: [
      { ...relayRow('r1', 'claude', 'vllm/claude-sonnet-4-6'), health_status: 'auth_fail' },
      { ...relayRow('r2', 'codex', 'codex/gpt-5.5'), unavailable_reason: 'not_installed' },
      { ...relayRow('r3', 'codex', 'codex/gpt-5.5'), unavailable_reason: 'unknown' },
      { ...relayRow('r4', 'codex', 'codex/gpt-5.5'), unavailable_reason: 'disabled' },
      { ...relayRow('r5', 'codex', 'codex/gpt-5.5'), health_status: 'auth_fail' },
      { ...relayRow('r6', 'codex', 'codex/gpt-5.5'), runtime_online: false },
      { ...relayRow('r7', 'codex', 'codex/gpt-5.5'), runtime_online: true, health_status: 'down' },
    ] } as never)
    const wrapper = mount(SwitchRelayDialog, { props: { bot: { id: 'b1', version: 1, relay_server_id: 'r1', model: 'vllm/claude-sonnet-4-6' } as never, visible: true }, global: { plugins: [ElementPlus, i18n] }, attachTo: document.body })
    await flushPromises()
    const shown = ['r1', 'r2', 'r3', 'r4', 'r5', 'r6', 'r7'].filter(id => document.querySelector(`[data-test="pick-${id}"]`))
    expect(shown).toEqual(['r1', 'r7'])
    wrapper.unmount()
  })
  // 挂载时会预选当前 relay（「同一台只换模型」的入口），此时直接确认就是空操作：
  // 后端照样写一条 diff 为空的 bot.switch_relay 审计，所以前端要拦住。
  it('refuses to submit while neither relay nor model changed', async () => {
    vi.mocked(bots.startSwitch).mockClear()
    const bot0 = { id: 'b1', version: 1, relay_server_id: 'r1', model: 'vllm/claude-sonnet-4-6', backend: 'claude' }
    const wrapper = mount(SwitchRelayDialog, {
      props: { bot: bot0 as never, visible: true },
      global: { plugins: [ElementPlus, i18n] },
      attachTo: document.body,
    })
    await flushPromises()
    expect(document.querySelector('[data-test="switch-confirm"]')!.hasAttribute('disabled')).toBe(true)
    await (wrapper.vm as unknown as { confirm: () => Promise<void> }).confirm()
    await flushPromises()
    expect(bots.startSwitch).not.toHaveBeenCalled()
    // 换一台就恢复正常。
    // 选中后自动检查目标目录，不用再点按钮。
    await (wrapper.vm as unknown as { pick: (id: string) => Promise<void> }).pick('r2')
    await flushPromises()
    expect(document.querySelector('[data-test="switch-confirm"]')!.hasAttribute('disabled')).toBe(false)
    await (wrapper.vm as unknown as { confirm: () => Promise<void> }).confirm()
    await flushPromises()
    expect(bots.startSwitch).toHaveBeenCalledWith('b1', { relay_server_id: 'r2', model: 'codex/gpt-5.5', workspace_mode: 'copy', target_directory: '/home/ai/project', allow_stored_memory: false }, 1)
    wrapper.unmount()
  })

  it('picks target default model, warns on backend change and submits with version', async () => {
    const bot = { id: 'b1', version: 1, relay_server_id: 'r1', model: 'vllm/claude-sonnet-4-6', backend: 'claude' }
    const wrapper = mount(SwitchRelayDialog, {
      props: { bot: bot as never, visible: true },
      global: { plugins: [ElementPlus, i18n] },
      attachTo: document.body,
    })
    await flushPromises()
    await (wrapper.vm as unknown as { pick: (id: string) => Promise<void> }).pick('r2')
    await flushPromises()
    expect(document.body.textContent).toContain(i18n.global.t('bots.switch.backendChange'))
    // 运行时有四种后端，提醒里写死某两种就会和实际要换的对不上。
    expect(document.querySelector('.backend-change')!.textContent).not.toMatch(/Claude|Codex/)
    await (wrapper.vm as unknown as { checkTarget: () => Promise<void> }).checkTarget()
    await (wrapper.vm as unknown as { confirm: () => Promise<void> }).confirm()
    await flushPromises()
    expect(bots.startSwitch).toHaveBeenCalledWith('b1', { relay_server_id: 'r2', model: 'codex/gpt-5.5', workspace_mode: 'copy', target_directory: '/home/ai/project', allow_stored_memory: false }, 1)
    expect(wrapper.emitted('switched')).toBeTruthy()
    wrapper.unmount()
  })

  // 换机的 409 不全是并发冲突（例如目标工作目录已被占用）：只有版本冲突才提示刷新，并换上最新版本号。
  it('reloads the version after a version conflict and shows other 409s verbatim', async () => {
    const warning = vi.spyOn(ElMessage, 'warning').mockReturnValue({ close: () => {} })
    const error = vi.spyOn(ElMessage, 'error').mockReturnValue({ close: () => {} })
    vi.mocked(bots.startSwitch).mockClear()
    vi.mocked(bots.startSwitch)
      .mockRejectedValueOnce(new ApiError(409, VERSION_CONFLICT_CODE, '机器人已被其他操作修改，请刷新后重试'))
      .mockRejectedValueOnce(new ApiError(409, 409, '该实例工作目录已属于另一个机器人'))
    const bot = { id: 'b1', version: 1, relay_server_id: 'r1', model: 'vllm/claude-sonnet-4-6', backend: 'claude' }
    const wrapper = mount(SwitchRelayDialog, {
      props: { bot: bot as never, visible: true },
      global: { plugins: [ElementPlus, i18n] },
      attachTo: document.body,
    })
    await flushPromises()
    const vm = wrapper.vm as unknown as { pick: (id: string) => Promise<void>; confirm: () => Promise<void> }
    await vm.pick('r2')
    await (wrapper.vm as unknown as { checkTarget: () => Promise<void> }).checkTarget()
    await flushPromises()
    await vm.confirm()
    await flushPromises()
    expect(warning).toHaveBeenCalledWith(i18n.global.t('common.conflictReloaded'))
    expect(bots.get).toHaveBeenCalledWith('b1')
    await vm.confirm()
    await flushPromises()
    expect(error).toHaveBeenCalledWith('该实例工作目录已属于另一个机器人')
    expect(error).not.toHaveBeenCalledWith(i18n.global.t('common.conflict'))
    await vm.confirm()
    await flushPromises()
    expect(vi.mocked(bots.startSwitch).mock.calls.map((c) => c[2])).toEqual([1, 7, 7])
    expect(wrapper.emitted('switched')).toBeTruthy()
    warning.mockRestore()
    error.mockRestore()
    wrapper.unmount()
  })
  it('allows first runtime assignment without a source or stored memory snapshot', async () => {
    vi.mocked(workspace.preview).mockResolvedValueOnce({ directory: '/home/ai/project', exists: false, empty: true, owned: false, marked: false, source_online: false, shared: false, memory_snapshot_at: null })
    vi.mocked(bots.startSwitch).mockClear()
    const wrapper = mount(SwitchRelayDialog, {
      props: { bot: { id: 'b1', version: 1, relay_server_id: null, model: 'vllm/claude-sonnet-4-6', backend: 'claude', working_dir: '/home/ai/project' } as never, visible: true },
      global: { plugins: [ElementPlus, i18n] }, attachTo: document.body,
    })
    await flushPromises()
    const vm = wrapper.vm as unknown as { pick: (id: string) => Promise<void>; checkTarget: () => Promise<void>; confirm: () => Promise<void> }
    await vm.pick('r2')
    await flushPromises()
    expect(document.querySelector('[data-test="switch-confirm"]')!.hasAttribute('disabled')).toBe(false)
    await vm.confirm()
    expect(bots.startSwitch).toHaveBeenCalledWith('b1', expect.objectContaining({ relay_server_id: 'r2', allow_stored_memory: false }), 1)
    wrapper.unmount()
  })

  // 使用已有目录：没有任何员工认领的目录（如另一套机器人系统在用的目录）可以直接接管，被其他员工标记的要拦住。
  it('takes over an unclaimed existing directory but blocks one marked by another employee', async () => {
    const shared = { directory: '/srv/bots/demo', exists: true, empty: false, owned: false, marked: false, source_online: true, shared: false, memory_snapshot_at: null }
    vi.mocked(workspace.preview).mockResolvedValueOnce(fresh).mockResolvedValueOnce(shared).mockResolvedValueOnce({ ...shared, marked: true })
    vi.mocked(bots.startSwitch).mockClear()
    const wrapper = mount(SwitchRelayDialog, {
      props: { bot: { id: 'b1', version: 1, relay_server_id: 'r1', model: 'vllm/claude-sonnet-4-6', backend: 'claude', working_dir: '/home/ai/demo' } as never, visible: true },
      global: { plugins: [ElementPlus, i18n] }, attachTo: document.body,
    })
    await flushPromises()
    const vm = wrapper.vm as unknown as { pick: (id: string) => Promise<void>; checkTarget: () => Promise<void>; confirm: () => Promise<void>; workspaceMode: string; targetDirectory: string }
    await vm.pick('r2')
    vm.workspaceMode = 'existing'
    vm.targetDirectory = '/srv/bots/demo'
    await flushPromises()
    await vm.checkTarget()
    await flushPromises()
    expect(document.querySelector('[data-test="workspace-takeover"]')).not.toBeNull()
    expect(document.querySelector('[data-test="switch-confirm"]')!.hasAttribute('disabled')).toBe(false)
    await vm.confirm()
    expect(bots.startSwitch).toHaveBeenCalledWith('b1', expect.objectContaining({ workspace_mode: 'existing', target_directory: '/srv/bots/demo' }), 1)
    await vm.checkTarget()
    await flushPromises()
    expect(document.querySelector('[data-test="workspace-unclaimable"]')).not.toBeNull()
    expect(document.querySelector('[data-test="workspace-takeover"]')).toBeNull()
    expect(document.querySelector('[data-test="switch-confirm"]')!.hasAttribute('disabled')).toBe(true)
    wrapper.unmount()
  })

  // 复制当前文件：目标已有内容时提示会整体覆盖并允许切换，其他员工的目录仍然拦住。
  it('copies over an occupied target after warning but never over another employee', async () => {
    const occupied = { directory: '/home/ai/demo', exists: true, empty: false, owned: false, marked: false, source_online: true, shared: false, memory_snapshot_at: null }
    vi.mocked(workspace.preview).mockResolvedValueOnce(fresh).mockResolvedValueOnce(occupied).mockResolvedValueOnce({ ...occupied, marked: true })
    vi.mocked(bots.startSwitch).mockClear()
    const wrapper = mount(SwitchRelayDialog, {
      props: { bot: { id: 'b1', version: 1, relay_server_id: 'r1', model: 'vllm/claude-sonnet-4-6', backend: 'claude', working_dir: '/home/ai/demo' } as never, visible: true },
      global: { plugins: [ElementPlus, i18n] }, attachTo: document.body,
    })
    await flushPromises()
    const vm = wrapper.vm as unknown as { pick: (id: string) => Promise<void>; checkTarget: () => Promise<void>; confirm: () => Promise<void>; targetDirectory: string }
    await vm.pick('r2')
    vm.targetDirectory = '/home/ai/demo'
    await flushPromises()
    await vm.checkTarget()
    await flushPromises()
    expect(document.querySelector('[data-test="workspace-replace"]')!.textContent).toContain('.git')
    expect(document.querySelector('[data-test="switch-confirm"]')!.hasAttribute('disabled')).toBe(false)
    await vm.confirm()
    expect(bots.startSwitch).toHaveBeenCalledWith('b1', expect.objectContaining({ workspace_mode: 'copy' }), 1)
    await vm.checkTarget()
    await flushPromises()
    expect(document.querySelector('[data-test="workspace-unclaimable"]')).not.toBeNull()
    expect(document.querySelector('[data-test="workspace-replace"]')).toBeNull()
    expect(document.querySelector('[data-test="switch-confirm"]')!.hasAttribute('disabled')).toBe(true)
    wrapper.unmount()
  })

  // 后台作业被规则挡下（如目标目录属于别人）：显示后端原因，不当成切换成功。
  it('shows the reason when the background switch is refused', async () => {
    const error = vi.spyOn(ElMessage, 'error').mockReturnValue({ close: () => {} })
    vi.mocked(bots.switchJob).mockResolvedValueOnce({ task_id: 9, status: 'succeeded', phase: null, error: null, result: { ok: false, message: '目标目录属于其他员工' } })
    const wrapper = mount(SwitchRelayDialog, {
      props: { bot: { id: 'b1', version: 1, relay_server_id: 'r1', model: 'vllm/claude-sonnet-4-6', backend: 'claude', working_dir: '/home/ai/project' } as never, visible: true },
      global: { plugins: [ElementPlus, i18n] }, attachTo: document.body,
    })
    await flushPromises()
    const vm = wrapper.vm as unknown as { pick: (id: string) => Promise<void>; confirm: () => Promise<void> }
    await vm.pick('r2')
    await flushPromises()
    await vm.confirm()
    expect(error).toHaveBeenCalledWith('目标目录属于其他员工')
    expect(wrapper.emitted('switched')).toBeFalsy()
    error.mockRestore()
    wrapper.unmount()
  })

  // 预检：员工手上有任务在跑时提示会先等它结束；目标实例检查不正常时提前警告。
  it('warns about running tasks and an unhealthy target before switching', async () => {
    vi.mocked(workspace.preview).mockResolvedValueOnce({ ...fresh, active_tasks: { 对话: 1 }, target_health: 'auth_fail', target_health_detail: 'login expired' })
    const wrapper = mount(SwitchRelayDialog, {
      props: { bot: { id: 'b1', version: 1, relay_server_id: 'r1', model: 'vllm/claude-sonnet-4-6', backend: 'claude', working_dir: '/home/ai/project' } as never, visible: true },
      global: { plugins: [ElementPlus, i18n] }, attachTo: document.body,
    })
    await flushPromises()
    await (wrapper.vm as unknown as { pick: (id: string) => Promise<void> }).pick('r2')
    await flushPromises()
    expect(document.querySelector('[data-test="switch-wait-tasks"]')!.textContent).toContain('对话 1')
    expect(document.querySelector('[data-test="switch-target-unhealthy"]')!.textContent).toContain('login expired')
    wrapper.unmount()
  })

  // 默认目录保留当前目录相对项目主目录的路径（目录名不一定等于 bot_key），共享盘上才是同一个目录。
  it('defaults the target directory to the same path under the target root', async () => {
    vi.mocked(relays.list).mockResolvedValueOnce({ items: [
      { ...relayRow('r1', 'claude', 'vllm/claude-sonnet-4-6'), workspace_root: '/srv/ws' },
      { ...relayRow('r2', 'claude', 'vllm/claude-sonnet-4-6'), workspace_root: '/mnt/ws/' },
    ] } as never)
    const wrapper = mount(SwitchRelayDialog, {
      props: { bot: { id: 'b1', version: 1, relay_server_id: 'r1', model: 'vllm/claude-sonnet-4-6', backend: 'claude', bot_key: 'demo', working_dir: '/srv/ws/team/Demo-BI' } as never, visible: true },
      global: { plugins: [ElementPlus, i18n] }, attachTo: document.body,
    })
    await flushPromises()
    const vm = wrapper.vm as unknown as { pick: (id: string) => Promise<void>; targetDirectory: string }
    await vm.pick('r2')
    expect(vm.targetDirectory).toBe('/mnt/ws/team/Demo-BI')
    wrapper.unmount()
  })

  // 共享存储：选中目标就自动检查（没有检查按钮），不提示覆盖、不让选处理方式，直接切换；切换中逐步显示进度。
  it('switches over shared storage without offering to copy and shows each step', async () => {
    const same = { directory: '/home/ai/project', exists: true, empty: false, owned: true, marked: true, source_online: true, shared: true, memory_snapshot_at: null }
    vi.mocked(workspace.preview).mockClear().mockResolvedValueOnce(same)
    vi.mocked(workspace.get).mockResolvedValueOnce({ directory: '/home/ai/project', state: 'migrating', phase: '迁移会话记录（1/3）' })
    vi.mocked(bots.startSwitch).mockClear()
    vi.mocked(bots.switchJob).mockResolvedValueOnce({ task_id: 9, status: 'running', phase: '迁移会话记录（1/3）', result: null, error: null })
    vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval', 'setTimeout', 'clearTimeout', 'Date'] })
    const wrapper = mount(SwitchRelayDialog, {
      props: { bot: { id: 'b1', version: 1, relay_server_id: 'r1', model: 'vllm/claude-sonnet-4-6', backend: 'claude', working_dir: '/home/ai/project' } as never, visible: true },
      global: { plugins: [ElementPlus, i18n] }, attachTo: document.body,
    })
    await flushPromises()
    const vm = wrapper.vm as unknown as { pick: (id: string) => Promise<void>; confirm: () => Promise<void> }
    await vm.pick('r2')
    await flushPromises()
    expect(workspace.preview).toHaveBeenCalledWith('b1', 'r2', '/home/ai/project', expect.any(AbortSignal))
    expect(document.querySelector('[data-test="check-workspace"]')).toBeNull()
    expect(document.querySelector('[data-test="workspace-shared"]')).not.toBeNull()
    expect(document.querySelector('[data-test="workspace-replace"]')).toBeNull()
    expect(document.body.textContent).not.toContain(i18n.global.t('workspaceFiles.mode'))
    expect(document.querySelector('[data-test="switch-confirm"]')!.hasAttribute('disabled')).toBe(false)
    const pending = vm.confirm()
    await vi.advanceTimersByTimeAsync(1000)
    const steps = document.querySelector('[data-test="switch-steps"]')!.textContent
    expect(steps).toContain(i18n.global.t('workspaceFiles.starting'))
    expect(steps).toContain('迁移会话记录（1/3）')
    await vi.advanceTimersByTimeAsync(1000)
    await pending
    expect(wrapper.emitted('switched')).toBeTruthy()
    vi.useRealTimers()
    expect(bots.startSwitch).toHaveBeenCalledWith('b1', expect.objectContaining({ relay_server_id: 'r2', target_directory: '/home/ai/project' }), 1)
    wrapper.unmount()
  })

  // 只改绑定：预览说这次切换立即生效，不再提示「先等进行中的任务结束」。
  it('says a rebind-only switch takes effect immediately and does not wait for running tasks', async () => {
    const rebind = { directory: '/home/ai/project', exists: true, empty: false, owned: true, marked: true, source_online: true, shared: true, rebind: true, memory_snapshot_at: null, active_tasks: { 对话: 1 } }
    vi.mocked(workspace.preview).mockClear().mockResolvedValueOnce(rebind)
    const wrapper = mount(SwitchRelayDialog, {
      props: { bot: { id: 'b1', version: 1, relay_server_id: 'r1', model: 'vllm/claude-sonnet-4-6', backend: 'claude', working_dir: '/home/ai/project' } as never, visible: true },
      global: { plugins: [ElementPlus, i18n] }, attachTo: document.body,
    })
    await flushPromises()
    const vm = wrapper.vm as unknown as { pick: (id: string) => Promise<void> }
    await vm.pick('r2')
    await flushPromises()
    const alert = document.querySelector('[data-test="workspace-rebind"]')
    expect(alert).not.toBeNull()
    expect(alert!.textContent).toContain(i18n.global.t('workspaceFiles.rebind'))
    expect(document.querySelector('[data-test="workspace-shared"]')).toBeNull()
    expect(document.querySelector('[data-test="switch-wait-tasks"]')).toBeNull()
    expect(document.querySelector('[data-test="switch-confirm"]')!.hasAttribute('disabled')).toBe(false)
    wrapper.unmount()
  })

  // 预检：要重新授权的 MCP 技能、依赖目录预计怎么处理，都说成预计。
  it('lists MCP skills to authorize again and predicts what happens to dependency directories', async () => {
    const base = { directory: '/home/ai/project', exists: true, empty: false, owned: true, marked: true, source_online: true, shared: false, memory_snapshot_at: null }
    const open = async (extra: Record<string, unknown>) => {
      vi.mocked(workspace.preview).mockClear().mockResolvedValueOnce({ ...base, ...extra } as never)
      const wrapper = mount(SwitchRelayDialog, {
        props: { bot: { id: 'b1', version: 1, relay_server_id: 'r1', model: 'vllm/claude-sonnet-4-6', backend: 'claude', working_dir: '/home/ai/project' } as never, visible: true },
        global: { plugins: [ElementPlus, i18n] }, attachTo: document.body,
      })
      await flushPromises()
      await (wrapper.vm as unknown as { pick: (id: string) => Promise<void> }).pick('r2')
      await flushPromises()
      return wrapper
    }
    const text = (name: string) => document.querySelector(`[data-test="${name}"]`)?.textContent ?? null
    let wrapper = await open({ reauthorize: [{ skill_id: 's1', name: 'docs' }, { skill_id: 's2', name: 'board' }], reauthorize_console: true, env: 'carry' })
    expect(text('switch-reauthorize')).toContain(i18n.global.t('workspaceFiles.reauthorize', { names: 'docs、board' }))
    expect(text('switch-env')).toContain(i18n.global.t('workspaceFiles.envCarry'))
    wrapper.unmount()
    wrapper = await open({ reauthorize: [{ skill_id: 's1', name: 'docs' }], reauthorize_console: false, env: 'reinstall' })
    expect(text('switch-reauthorize')).toContain(i18n.global.t('workspaceFiles.reauthorizeNode', { names: 'docs' }))
    expect(text('switch-env')).toContain(i18n.global.t('workspaceFiles.envReinstall'))
    wrapper.unmount()
    // 没有要重新授权的、这项功能用不上：两条都不出现；旧版本服务端不带这几个字段也一样。
    wrapper = await open({ reauthorize: [], env: 'off' })
    expect(text('switch-reauthorize')).toBeNull()
    expect(text('switch-env')).toBeNull()
    wrapper.unmount()
    wrapper = await open({})
    expect(text('switch-reauthorize')).toBeNull()
    expect(text('switch-env')).toBeNull()
    wrapper.unmount()
    for (const key of ['reauthorize', 'reauthorizeNode', 'envCarry', 'envReinstall']) {
      for (const locale of ['zh', 'en'] as const) expect(i18n.global.t(`workspaceFiles.${key}`, {}, { locale })).toMatch(locale === 'zh' ? /预计/ : /expect/i)
    }
  })

  // 预检：说明这次切换属于哪一层，以及还在有效期内的会话换过去之后预计怎么接上。
  it('says which tier the switch is and how the sessions are expected to continue', async () => {
    const open = async (extra: Record<string, unknown>) => {
      vi.mocked(workspace.preview).mockClear().mockResolvedValueOnce({ ...fresh, ...extra } as never)
      const wrapper = mount(SwitchRelayDialog, {
        props: { bot: { id: 'b1', version: 1, relay_server_id: 'r1', model: 'vllm/claude-sonnet-4-6', backend: 'claude', working_dir: '/home/ai/project' } as never, visible: true },
        global: { plugins: [ElementPlus, i18n] }, attachTo: document.body,
      })
      await flushPromises()
      await (wrapper.vm as unknown as { pick: (id: string) => Promise<void> }).pick('r2')
      await flushPromises()
      return wrapper
    }
    const note = () => document.querySelector('[data-test="switch-outlook"]')
    let wrapper = await open({ tier: 5, sessions: { native: 0, summary: 2, text: 1 } })
    expect(note()!.textContent).toContain(i18n.global.t('autoSwitch.tiers.5'))
    expect(note()!.textContent).toContain(i18n.global.t('autoSwitch.preview.tierDetail.5'))
    expect(note()!.textContent).toContain(i18n.global.t('autoSwitch.preview.sessions.summary', { n: 2 }))
    expect(note()!.textContent).toContain(i18n.global.t('autoSwitch.preview.sessions.text', { n: 1 }))
    // 个数为 0 的不提。
    expect(note()!.textContent).not.toContain(i18n.global.t('autoSwitch.preview.sessions.native', { n: 0 }))
    expect(note()!.querySelector('.el-alert__description')).not.toBeNull()
    wrapper.unmount()
    document.body.innerHTML = ''
    // 没有还在有效期内的会话、个人助理（不估会话）：只说属于哪一层。
    for (const sessions of [{ native: 0, summary: 0, text: 0 }, null]) {
      wrapper = await open({ tier: 3, sessions })
      expect(note()!.textContent).toContain(i18n.global.t('autoSwitch.tiers.3'))
      expect(note()!.querySelector('.el-alert__description')).toBeNull()
      wrapper.unmount()
      document.body.innerHTML = ''
    }
    // 同一个实例（没有层）、升级前的服务端（不返回这两项）：不显示这一条。
    for (const extra of [{ tier: null, sessions: { native: 1, summary: 0, text: 0 } }, {}]) {
      wrapper = await open(extra)
      expect(note()).toBeNull()
      wrapper.unmount()
      document.body.innerHTML = ''
    }
    // 会话怎么接上是估的：文案里说明是预计。
    expect(i18n.global.t('autoSwitch.preview.sessionsNote', { parts: '' }, { locale: 'zh' })).toMatch(/预计/)
    expect(i18n.global.t('autoSwitch.preview.sessionsNote', { parts: '' }, { locale: 'en' })).toMatch(/estimate/i)
  })

  it('does not trigger a duplicate preview after pick updates targetDirectory', async () => {
    vi.useFakeTimers()
    try {
      vi.mocked(workspace.preview).mockClear().mockResolvedValue(fresh as never)
      const wrapper = mount(SwitchRelayDialog, {
        props: { bot: { id: 'b1', version: 1, relay_server_id: 'r1', model: 'vllm/claude-sonnet-4-6', backend: 'claude', working_dir: '/other/project', bot_key: 'demo' } as never, visible: true },
        global: { plugins: [ElementPlus, i18n] }, attachTo: document.body,
      })
      await flushPromises()
      await (wrapper.vm as unknown as { pick: (id: string) => Promise<void> }).pick('r2')
      await flushPromises()
      vi.advanceTimersByTime(1000)
      await flushPromises()
      expect(workspace.preview).toHaveBeenCalledTimes(1)
      wrapper.unmount()
    } finally {
      vi.useRealTimers()
    }
  })

  it('shows a retryable error banner when preview fails and clears it on retry', async () => {
    const errSpy = vi.spyOn(ElMessage, 'error').mockImplementation(() => ({ close: () => {} }) as never)
    vi.mocked(workspace.preview).mockClear()
      .mockRejectedValueOnce(new Error('timeout'))
      .mockResolvedValueOnce(fresh as never)
    const wrapper = mount(SwitchRelayDialog, {
      props: { bot: { id: 'b1', version: 1, relay_server_id: 'r1', model: 'vllm/claude-sonnet-4-6', backend: 'claude', working_dir: '/home/ai/project' } as never, visible: true },
      global: { plugins: [ElementPlus, i18n] }, attachTo: document.body,
    })
    await flushPromises()
    await (wrapper.vm as unknown as { pick: (id: string) => Promise<void> }).pick('r2')
    await flushPromises()
    expect(document.querySelector('[data-test="check-workspace-error"]')).not.toBeNull()
    ;(document.querySelector('[data-test="retry-check-workspace"]') as HTMLButtonElement).click()
    await flushPromises()
    expect(document.querySelector('[data-test="check-workspace-error"]')).toBeNull()
    expect(workspace.preview).toHaveBeenCalledTimes(2)
    errSpy.mockRestore()
    wrapper.unmount()
  })

  it('keeps a pure external API runtime selectable when it has a valid provider binding', async () => {
    const binding = { id: 'b1', provider_id: 'p1', provider_slug: 'deepseek', provider_display_name: 'DeepSeek', provider_active: true, protocol: 'anthropic', allowed_models: ['deepseek-chat'], effective_models: ['claude/ext/deepseek/deepseek-chat'], is_active: true }
    const external = {
      ...relayRow('r2', 'claude', 'claude/ext/deepseek/deepseek-chat'),
      unavailable_reason: 'login_required',
      health_status: 'auth_fail',
      effective_models: ['claude/ext/deepseek/deepseek-chat'],
      provider_bindings: [binding],
    }
    vi.mocked(relays.list).mockResolvedValueOnce({ items: [relayRow('r1', 'claude', 'vllm/claude-sonnet-4-6'), external], total: 2, page: 1, per_page: 200 } as never)
    vi.mocked(relays.models).mockImplementation(async (id: string) => id === 'r2'
      ? { provider: 'claude', mode: 'restricted', models: ['claude/ext/deepseek/deepseek-chat'], default: 'claude/ext/deepseek/deepseek-chat' }
      : { provider: 'claude', mode: 'inherit', models: ['vllm/claude-sonnet-4-6'], default: 'vllm/claude-sonnet-4-6' })
    const wrapper = mount(SwitchRelayDialog, {
      props: { bot: { id: 'b1', version: 1, relay_server_id: 'r1', model: 'vllm/claude-sonnet-4-6', backend: 'claude', working_dir: '/home/ai/project' } as never, visible: true },
      global: { plugins: [ElementPlus, i18n] }, attachTo: document.body,
    })
    await flushPromises()
    const radio = document.querySelector('[data-test="pick-r2"] input') as HTMLInputElement | null
    expect(radio).not.toBeNull()
    expect(radio!.disabled).toBe(false)
    await (wrapper.vm as unknown as { pick: (id: string) => Promise<void> }).pick('r2')
    await flushPromises()
    expect((wrapper.vm as unknown as { model: string }).model).toBe('claude/ext/deepseek/deepseek-chat')
    expect(document.body.textContent).not.toContain(i18n.global.t('runtimeNodes.unavailable.login_required'))
    wrapper.unmount()
    document.body.innerHTML = ''
  })
})
