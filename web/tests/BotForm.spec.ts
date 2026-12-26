import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus, { ElMessage, ElMessageBox } from 'element-plus'
import { createPinia, setActivePinia } from 'pinia'
import { beforeEach, describe, expect, it, vi } from 'vitest'

vi.mock('qrcode', () => ({ default: { toDataURL: vi.fn().mockResolvedValue('data:image/png;base64,qr') } }))
vi.mock('@/api/feishuApps', () => ({
  feishuApps: { startRegistration: vi.fn(), registration: vi.fn(), cancelRegistration: vi.fn(), observePermission: vi.fn(), applyScopes: vi.fn() },
}))
vi.mock('@/api/wecomBots', () => ({
  wecomBots: { startProvision: vi.fn(), provision: vi.fn(), cancelProvision: vi.fn() },
}))
vi.mock('@/api/admin', () => ({
  bots: { create: vi.fn().mockImplementation(async (b: Record<string, unknown>) => ({ id: 'b1', version: 1, ...b })), validate: vi.fn().mockResolvedValue({ valid: true }), patch: vi.fn(), get: vi.fn() },
  relays: { list: vi.fn().mockResolvedValue({ items: [{ id: 'r1', name: 'claude01', unavailable_reason: null, effective_models: ['vllm/claude-sonnet-4-6'], model_provider: 'claude', team_id: null, team_name: null, is_active: true, default_model: 'vllm/claude-sonnet-4-6' }, { id: 'r2', name: 'codex01', unavailable_reason: null, effective_models: ['codex/gpt-5.5'], model_provider: 'codex', team_id: null, team_name: null, is_active: true, default_model: 'codex/gpt-5.5' }], total: 2, page: 1, per_page: 200 }), models: vi.fn().mockImplementation(async (id: string) => id === 'r1' ? { provider: 'claude', mode: 'inherit', models: ['vllm/claude-sonnet-4-6', 'vllm/claude-opus-4-6'], default: 'vllm/claude-sonnet-4-6' } : { provider: 'codex', mode: 'inherit', models: ['codex/gpt-5.5'], default: 'codex/gpt-5.5' }) },
  catalog: { list: vi.fn().mockResolvedValue([{ provider: 'claude', model: 'vllm/claude-sonnet-4-6', supports_xhigh: false, supports_max: false, retired: false, is_default: true, display_name: null, sort_order: 1, backend: 'claude' }, { provider: 'codex', model: 'codex/gpt-5.5', supports_xhigh: true, supports_max: false, retired: false, is_default: true, display_name: null, sort_order: 1, backend: 'codex' }]) },
  settings: { defaults: vi.fn().mockResolvedValue({ default_model: 'vllm/claude-sonnet-4-6', default_verbosity_level: 2, default_effort_level: 'high' }) },
  teams: { list: vi.fn().mockResolvedValue([]) },
}))

import { bots, relays, settings } from '@/api/admin'
import { feishuApps } from '@/api/feishuApps'
import { ApiError } from '@/api/client'
import FeishuRegistrationDialog from '@/components/feishuApp/FeishuRegistrationDialog.vue'
import WecomProvisionDialog from '@/components/wecomBot/WecomProvisionDialog.vue'
import { wecomBots } from '@/api/wecomBots'
import { VERSION_CONFLICT_CODE } from '@/utils/errors'
import type { BotOut } from '@/api/types'
import { i18n } from '@/i18n'
import { useAuthStore } from '@/stores/auth'
import BotForm from '@/views/BotForm.vue'

// 完整的 BotOut（含敏感字段），用于编辑态。除 team_id 外每个字段都与表单载入后的值一致，
// 这样 changedFields() 的产出里只可能出现 team_id。
const editBot: BotOut = {
  id: 'b1', bot_key: 'sales_bot', platform: 'wecom', name: '销售助手', description: '',
  avatar_url: null, enabled: true, team_id: 't1', team_name: '销售',
  created_by: 'me', created_by_name: 'U',
  relay_server_id: 'r1', relay_name: 'claude01', relay_url: 'http://h:1',
  model: 'vllm/claude-sonnet-4-6', backend: 'claude', working_dir: '/home/ai/sales_bot',
  workspace_state: 'ready', workspace_error: null,
  verbosity_level: 1, effort_level: null, sse_timeout_seconds: 3600,
  welcome_message: null, rich_cards: true, dev_mode: false, notify_webhook_url: 'ht••••-1',
  group_observe: 'off', group_observe_scope: '', group_role: 'member', unprompted_system_tokens: false, auto_switch: 'on', group_observe_ready: false,
  member_count: 0, allowed_user_count: 0,
  permissions: {
    role: 'creator', can_view_sensitive: true, can_view_env_full: false, can_edit: true,
    can_switch_relay: true, can_toggle: true, can_delete: true, can_manage_members: true,
    can_reassign_team: true,
  },
  version: 1, created_at: '', updated_at: '',
  system_prompt: '你是销售助手', credentials: { bot_id: 'bot-1', secret: '••••••••' },
  env_vars: { FOO: '••••••••' },
}

// 名称转标识要异步加载拼音字典。
async function settle(): Promise<void> {
  await vi.dynamicImportSettled()
  await flushPromises()
}

describe('BotForm', () => {
  beforeEach(() => setActivePinia(createPinia()))

  it('hides backends the node reports as signed out, and runtimes with none signed in', async () => {
    vi.mocked(relays.list).mockResolvedValueOnce({ items: [
      { id: 'offline-ai', name: 'demo-node / codex', runtime_node_id: 'demo-node', runtime_name: 'demo-node', model_provider: 'codex', unavailable_reason: 'login_required', effective_models: ['codex/gpt-5.5'] },
      { id: 'ready-ai', name: 'runtime-02 / claude', runtime_node_id: 'runtime-02', runtime_name: 'runtime-02', model_provider: 'claude', unavailable_reason: null, effective_models: ['vllm/claude-sonnet-4-6'] },
      { id: 'missing-ai', name: 'runtime-02 / codex', runtime_node_id: 'runtime-02', runtime_name: 'runtime-02', model_provider: 'codex', unavailable_reason: 'not_installed', effective_models: [] },
      { id: 'expired-ai', name: 'runtime-03 / codex', runtime_node_id: 'runtime-03', runtime_name: 'runtime-03', model_provider: 'codex', unavailable_reason: null, health_status: 'auth_fail', effective_models: ['codex/gpt-5.5'] },
      { id: 'unknown-ai', name: 'runtime-04 / codex', runtime_node_id: 'runtime-04', runtime_name: 'runtime-04', model_provider: 'codex', unavailable_reason: 'unknown', effective_models: ['codex/gpt-5.5'] },
      { id: 'down-node-ai', name: 'runtime-05 / codex', runtime_node_id: 'runtime-05', runtime_name: 'runtime-05', model_provider: 'codex', unavailable_reason: null, runtime_online: false, effective_models: ['codex/gpt-5.5'] },
    ] } as never)
    const wrapper = mount(BotForm, { props: { mode: 'create' }, global: { plugins: [ElementPlus, i18n] } })
    await flushPromises()
    const vm = wrapper.vm as unknown as { selectRuntime: (id: string) => Promise<void>; runtimeGroups: { id: string; name: string }[]; form: { relay_server_id: string | null } }
    expect(vm.runtimeGroups).toEqual([{ id: 'runtime-02', name: 'runtime-02' }])
    await vm.selectRuntime('runtime-02')
    expect(vm.form.relay_server_id).toBe('ready-ai')
    const values = wrapper.findAllComponents({ name: 'ElOption' }).map(o => o.props('value'))
    expect(values).not.toContain('offline-ai')
    expect(values).not.toContain('missing-ai')
    wrapper.unmount()
  })

  it('offers only the effort levels the model supports and steps down to the highest one', async () => {
    // 平台默认 max 高于默认模型（xhigh / max 都不支持）能用的档位：载入时降到 high。
    vi.mocked(settings.defaults).mockResolvedValueOnce({ default_model: 'vllm/claude-sonnet-4-6', default_verbosity_level: 2, default_effort_level: 'max' })
    // Claude 健康检查通过、Codex 状态未知：自动挑中 Claude，默认模型不变。
    const [claude, codex] = (await relays.list({})).items
    vi.mocked(relays.list).mockResolvedValueOnce({ items: [{ ...claude, health_status: 'healthy' }, codex], total: 2, page: 1, per_page: 200 } as never)
    const wrapper = mount(BotForm, { props: { mode: 'create' }, global: { plugins: [ElementPlus, i18n] } })
    await flushPromises()
    const vm = wrapper.vm as unknown as { selectRelay: (id: string) => Promise<void>; form: { effort_level: string | null } }
    const option = (lv: string) => wrapper.findAllComponents({ name: 'ElOption' }).find(o => o.props('value') === lv)!
    expect(vm.form.effort_level).toBe('high')
    expect(option('xhigh').props('disabled')).toBe(true)
    expect(option('xhigh').props('label')).toBe('xhigh（当前模型不支持）')
    expect(option('max').props('disabled')).toBe(true)
    await vm.selectRelay('r2')
    await flushPromises()
    // codex/gpt-5.5 支持 xhigh、不支持 max。
    expect(option('xhigh').props('disabled')).toBe(false)
    expect(option('xhigh').props('label')).toBe('xhigh')
    expect(option('max').props('disabled')).toBe(true)
    vm.form.effort_level = 'xhigh'
    await vm.selectRelay('r1')
    await flushPromises()
    expect(vm.form.effort_level).toBe('high')
    wrapper.unmount()
  })

  it('links working_dir to bot_key, switches model with relay, and submits create', async () => {
    useAuthStore().user = { id: 'me', login_name: 'u', display_name: 'U', role: 'member', locale: 'zh', email: null, avatar_url: null, source: 'sync', team_id: 't1' }
    const wrapper = mount(BotForm, { props: { mode: 'create' }, global: { plugins: [ElementPlus, i18n] } })
    await flushPromises()
    expect(wrapper.find('[data-test="agent_timeout"]').exists()).toBe(false)
    await wrapper.get('[data-test="bot_key"] input').setValue('sales_bot')
    expect((wrapper.get('[data-test="working_dir"] input').element as HTMLInputElement).value).toBe('/home/ai/sales_bot')
    ;(wrapper.vm as unknown as { selectRelay: (id: string) => Promise<void> }).selectRelay('r1')
    await flushPromises()
    expect((wrapper.vm as unknown as { form: { model: string; verbosity_level: number } }).form.model).toBe('vllm/claude-sonnet-4-6')
    ;(wrapper.vm as unknown as { selectRelay: (id: string) => Promise<void> }).selectRelay('r2')
    await flushPromises()
    expect((wrapper.vm as unknown as { form: { model: string } }).form.model).toBe('codex/gpt-5.5')
    await wrapper.get('[data-test="name"] input').setValue('销售')
    ;(wrapper.vm as unknown as { form: { platform: string } }).form.platform = 'wecom'
    await flushPromises()
    await wrapper.get('[data-test="cred-bot_id"] input').setValue('bot-id')
    await wrapper.get('[data-test="cred-secret"] input').setValue('secret-value')
    await wrapper.get('[data-test="submit"]').trigger('click')
    await flushPromises()
    expect(bots.create).toHaveBeenCalledWith(expect.objectContaining({ bot_key: 'sales_bot', relay_server_id: 'r2', model: 'codex/gpt-5.5', working_dir: '/home/ai/sales_bot', credentials: { bot_id: 'bot-id', secret: 'secret-value' } }))
    expect(wrapper.emitted('saved')).toBeTruthy()
  })

  it('patches team_id as an explicit null when a manager clears the team', async () => {
    useAuthStore().user = { id: 'me', login_name: 'u', display_name: 'U', role: 'platform_admin', locale: 'zh', email: null, avatar_url: null, source: 'sync', team_id: 't1' }
    vi.mocked(bots.patch).mockResolvedValue({ ...editBot, team_id: null, team_name: null, version: 2 })
    const wrapper = mount(BotForm, { props: { mode: 'edit', bot: editBot }, global: { plugins: [ElementPlus, i18n] } })
    await flushPromises()
    // Element Plus 的清空手势派发的是 undefined 而不是 null，这里走模板上那个处理器把它归一化。
    const teamSelect = wrapper.get('[data-test="team"]').findComponent({ name: 'ElSelect' })
    teamSelect.vm.$emit('update:modelValue', undefined)
    await flushPromises()
    await wrapper.get('[data-test="submit"]').trigger('click')
    await flushPromises()
    expect(bots.patch).toHaveBeenCalledWith('b1', { team_id: null }, 1)
    // 关键点：axios 会 JSON.stringify 请求体，undefined 会让这个键整个消失。
    const body = vi.mocked(bots.patch).mock.calls[0][1]
    expect(Object.keys(JSON.parse(JSON.stringify(body)) as Record<string, unknown>)).toEqual(['team_id'])
  })

  it('shows the rich card switch only for Feishu and patches it when toggled', async () => {
    const wecom = mount(BotForm, { props: { mode: 'edit', bot: editBot }, global: { plugins: [ElementPlus, i18n] } })
    await flushPromises()
    expect(wecom.find('[data-test="rich-cards"]').exists()).toBe(false)
    wecom.unmount()
    const feishuBot: BotOut = { ...editBot, platform: 'feishu', credentials: { app_id: 'cli_1', app_secret: '••••••••' } }
    vi.mocked(bots.patch).mockResolvedValue({ ...feishuBot, rich_cards: false, version: 2 })
    const wrapper = mount(BotForm, { props: { mode: 'edit', bot: feishuBot }, global: { plugins: [ElementPlus, i18n] } })
    await flushPromises()
    wrapper.get('[data-test="rich-cards"]').findComponent({ name: 'ElSwitch' }).vm.$emit('update:modelValue', false)
    await flushPromises()
    await wrapper.get('[data-test="submit"]').trigger('click')
    await flushPromises()
    expect(bots.patch).toHaveBeenCalledWith('b1', { rich_cards: false }, 1)
    wrapper.unmount()
  })

  it('blocks turning group observing on until the Feishu app has the permission, and scans to add it', async () => {
    const feishuBot: BotOut = { ...editBot, platform: 'feishu', group_observe_ready: true, credentials: { app_id: 'cli_1', app_secret: '••••••••' } }
    vi.mocked(feishuApps.observePermission).mockResolvedValueOnce({ status: 'missing' }).mockResolvedValueOnce({ status: 'granted' })
    vi.mocked(feishuApps.startRegistration).mockResolvedValue({ id: 'reg2', purpose: 'update', status: 'pending', bot_id: 'b1', app_id: 'cli_1', url: 'https://open.feishu.cn/page/launcher?user_code=B', expires_at: '', retry_after: 30, error: null, created_at: null, reused: false })
    const wrapper = mount(BotForm, { props: { mode: 'edit', bot: feishuBot }, global: { plugins: [ElementPlus, i18n] } })
    await flushPromises()
    expect(feishuApps.observePermission).toHaveBeenCalledWith('b1')
    const radios = () => wrapper.get('[data-test="group-observe"]').findAll('input[type="radio"]')
    expect(radios().map((r) => (r.element as HTMLInputElement).disabled)).toEqual([false, true, true])
    await wrapper.get('[data-test="observe-scan"]').trigger('click')
    await flushPromises()
    expect(feishuApps.startRegistration).toHaveBeenLastCalledWith({ purpose: 'update', bot_id: 'b1', observe: true })
    wrapper.findComponent(FeishuRegistrationDialog).vm.$emit('succeeded', { id: 'reg2', status: 'consumed' })
    await flushPromises()
    expect(radios().map((r) => (r.element as HTMLInputElement).disabled)).toEqual([false, false, false])
    wrapper.unmount()
  })

  it('offers the unprompted-token switch only while group observing is on, and patches it', async () => {
    const quiet: BotOut = { ...editBot, platform: 'feishu', credentials: { app_id: 'cli_1', app_secret: '••••••••' } }
    const off = mount(BotForm, { props: { mode: 'edit', bot: quiet }, global: { plugins: [ElementPlus, i18n] } })
    await flushPromises()
    expect(off.find('[data-test="unprompted-system-tokens"]').exists()).toBe(false)
    off.unmount()
    const observing: BotOut = { ...quiet, group_observe: 'on', group_observe_scope: '库存问题' }
    vi.mocked(bots.patch).mockResolvedValue({ ...observing, unprompted_system_tokens: true, version: 2 })
    const wrapper = mount(BotForm, { props: { mode: 'edit', bot: observing }, global: { plugins: [ElementPlus, i18n] } })
    await flushPromises()
    wrapper.get('[data-test="unprompted-system-tokens"]').findComponent({ name: 'ElSwitch' }).vm.$emit('update:modelValue', true)
    await flushPromises()
    await wrapper.get('[data-test="submit"]').trigger('click')
    await flushPromises()
    expect(bots.patch).toHaveBeenCalledWith('b1', { unprompted_system_tokens: true }, 1)
    wrapper.unmount()
  })

  it('lets an editor narrow automatic switching and patches only that field', async () => {
    const create = mount(BotForm, { props: { mode: 'create' }, global: { plugins: [ElementPlus, i18n] } })
    await flushPromises()
    expect(create.find('[data-test="auto-switch"]').exists()).toBe(false)
    create.unmount()
    vi.mocked(bots.patch).mockClear()
    vi.mocked(bots.patch).mockResolvedValue({ ...editBot, auto_switch: 'seat_only', version: 2 })
    const wrapper = mount(BotForm, { props: { mode: 'edit', bot: editBot }, global: { plugins: [ElementPlus, i18n] } })
    await flushPromises()
    const select = wrapper.get('[data-test="auto-switch"]').findComponent({ name: 'ElSelect' })
    expect(select.props('modelValue')).toBe('on')
    select.vm.$emit('update:modelValue', 'seat_only')
    await flushPromises()
    await wrapper.get('[data-test="submit"]').trigger('click')
    await flushPromises()
    expect(bots.patch).toHaveBeenCalledWith('b1', { auto_switch: 'seat_only' }, 1)
    wrapper.unmount()
  })

  it('hides automatic switching for a locked bot and never sends it', async () => {
    vi.mocked(bots.patch).mockClear()
    vi.mocked(bots.patch).mockResolvedValue({ ...editBot, version: 2 })
    const locked = { ...editBot, auto_switch: 'seat_only' as const, auto_switch_locked: true }
    const wrapper = mount(BotForm, { props: { mode: 'edit', bot: locked }, global: { plugins: [ElementPlus, i18n] } })
    await flushPromises()
    expect(wrapper.find('[data-test="auto-switch"]').exists()).toBe(false)
    await wrapper.get('[data-test="dev-mode"]').findComponent({ name: 'ElSwitch' }).vm.$emit('update:modelValue', true)
    await flushPromises()
    await wrapper.get('[data-test="submit"]').trigger('click')
    await flushPromises()
    expect(bots.patch).toHaveBeenCalledWith('b1', { dev_mode: true }, 1)
    wrapper.unmount()
  })

  it('patches the development mode switch when toggled', async () => {
    vi.mocked(bots.patch).mockResolvedValue({ ...editBot, dev_mode: true, version: 2 })
    const wrapper = mount(BotForm, { props: { mode: 'edit', bot: editBot }, global: { plugins: [ElementPlus, i18n] } })
    await flushPromises()
    wrapper.get('[data-test="dev-mode"]').findComponent({ name: 'ElSwitch' }).vm.$emit('update:modelValue', true)
    await flushPromises()
    await wrapper.get('[data-test="submit"]').trigger('click')
    await flushPromises()
    expect(bots.patch).toHaveBeenCalledWith('b1', { dev_mode: true }, 1)
    wrapper.unmount()
  })

  it('keeps notification destinations out of the employee editor', async () => {
    const wrapper = mount(BotForm, { props: { mode: 'edit', bot: editBot }, global: { plugins: [ElementPlus, i18n] } })
    await flushPromises()
    expect(wrapper.find('[data-test="webhook"]').exists()).toBe(false)
    expect(wrapper.find('[data-test="command_modules"]').exists()).toBe(false)
    wrapper.unmount()
  })

  // 机器人绑在自己看不见的 relay 上（visibility=admins）时 /models 是 404：静默回落到目录全集。
  it('falls back to the catalog when the relay model list is not visible (404)', async () => {
    useAuthStore().user = { id: 'me', login_name: 'u', display_name: 'U', role: 'member', locale: 'zh', email: null, avatar_url: null, source: 'sync', team_id: 't1' }
    const error = vi.spyOn(ElMessage, 'error').mockReturnValue({ close: () => {} })
    vi.mocked(relays.models).mockRejectedValueOnce(new ApiError(404, 404, 'relay 实例不存在'))
    const wrapper = mount(BotForm, {
      props: { mode: 'edit', bot: { ...editBot, relay_url: null } },
      global: { plugins: [ElementPlus, i18n] },
    })
    await flushPromises()
    expect(error).not.toHaveBeenCalled()
    const vm = wrapper.vm as unknown as { modelOptions: string[]; form: { model: string } }
    expect(vm.modelOptions).toEqual(['vllm/claude-sonnet-4-6', 'codex/gpt-5.5'])
    expect(vm.form.model).toBe('vllm/claude-sonnet-4-6')
    error.mockRestore()
  })

  // 422 明细要落到对应表单项上，提示里用表单标签而不是字段名。
  it('shows backend validation errors on the matching form item', async () => {
    useAuthStore().user = { id: 'me', login_name: 'u', display_name: 'U', role: 'member', locale: 'zh', email: null, avatar_url: null, source: 'sync', team_id: 't1' }
    const error = vi.spyOn(ElMessage, 'error').mockReturnValue({ close: () => {} })
    vi.mocked(bots.create).mockRejectedValueOnce(new ApiError(422, 422, '参数校验失败', [
      { loc: ['body', 'working_dir'], msg: 'Value error, 工作目录必须是绝对路径', type: 'value_error' },
    ]))
    const wrapper = mount(BotForm, { props: { mode: 'create' }, global: { plugins: [ElementPlus, i18n] } })
    await flushPromises()
    await wrapper.get('[data-test="bot_key"] input').setValue('sales_bot')
    await wrapper.get('[data-test="name"] input').setValue('销售')
    await (wrapper.vm as unknown as { selectRelay: (id: string) => Promise<void> }).selectRelay('r1')
    ;(wrapper.vm as unknown as { form: { platform: string } }).form.platform = 'wecom'
    await flushPromises()
    await wrapper.get('[data-test="submit"]').trigger('click')
    await flushPromises()
    expect(error).toHaveBeenCalledWith(`${i18n.global.t('bots.workingDir')}：工作目录必须是绝对路径`)
    // 错误文字在 transition 里异步出现，这里断言表单项已进入错误态。
    expect(wrapper.get('[data-test="working_dir"]').classes()).toContain('is-error')
    expect(wrapper.get('[data-test="name"]').classes()).not.toContain('is-error')
    // 出错字段收在「更多设置」里：自动展开，免得用户找不到。
    expect((wrapper.vm as unknown as { moreOpen: string[] }).moreOpen).toEqual(['more'])
    expect(wrapper.emitted('saved')).toBeFalsy()
    error.mockRestore()
    wrapper.unmount()
  })

  // 只有版本冲突才提示「已被他人修改」；工作目录被占用这类 409 要把后端原话给用户，不能误导去刷新。
  it('shows the backend message for non-version 409 conflicts', async () => {
    const error = vi.spyOn(ElMessage, 'error').mockReturnValue({ close: () => {} })
    const warning = vi.spyOn(ElMessage, 'warning').mockReturnValue({ close: () => {} })
    vi.mocked(bots.patch).mockRejectedValueOnce(new ApiError(409, 409, '该实例工作目录已属于另一个机器人'))
    const wrapper = mount(BotForm, { props: { mode: 'edit', bot: editBot }, global: { plugins: [ElementPlus, i18n] } })
    await flushPromises()
    await wrapper.get('[data-test="working_dir"] input').setValue('/data/skills/other_bot')
    await wrapper.get('[data-test="submit"]').trigger('click')
    await flushPromises()
    expect(error).toHaveBeenCalledWith('该实例工作目录已属于另一个机器人')
    expect(warning).not.toHaveBeenCalled()
    expect(bots.get).not.toHaveBeenCalled()
    error.mockRestore()
    warning.mockRestore()
    wrapper.unmount()
  })

  // 版本冲突后要拿到最新版本号，否则用户再点保存还是带旧 If-Match，必然再 409。
  it('reloads the version after an optimistic-lock conflict and retries with it', async () => {
    const warning = vi.spyOn(ElMessage, 'warning').mockReturnValue({ close: () => {} })
    vi.mocked(bots.patch).mockReset()
    vi.mocked(bots.patch)
      .mockRejectedValueOnce(new ApiError(409, VERSION_CONFLICT_CODE, '记录已被他人修改，请刷新后重试'))
      .mockResolvedValueOnce({ ...editBot, name: '新名字', version: 6 })
    vi.mocked(bots.get).mockResolvedValueOnce({ ...editBot, description: '别人改的', version: 5 })
    const wrapper = mount(BotForm, { props: { mode: 'edit', bot: editBot }, global: { plugins: [ElementPlus, i18n] } })
    await flushPromises()
    await wrapper.get('[data-test="name"] input').setValue('新名字')
    await wrapper.get('[data-test="submit"]').trigger('click')
    await flushPromises()
    expect(warning).toHaveBeenCalledWith(i18n.global.t('common.conflictReloaded'))
    expect(bots.get).toHaveBeenCalledWith('b1')
    expect(wrapper.emitted('saved')).toBeFalsy()
    await wrapper.get('[data-test="submit"]').trigger('click')
    await flushPromises()
    // 只提交自己改过的字段（别人改的 description 不会被旧值覆盖），版本号用刚拉到的最新值。
    expect(vi.mocked(bots.patch).mock.calls.map((c) => [c[1], c[2]])).toEqual([[{ name: '新名字' }, 1], [{ name: '新名字' }, 5]])
    expect(wrapper.emitted('saved')).toBeTruthy()
    warning.mockRestore()
    wrapper.unmount()
  })

  it('defaults new employees to Feishu, asks only for the name, and fills the rest', async () => {
    useAuthStore().user = { id: 'me', login_name: 'u', display_name: 'U', role: 'member', locale: 'zh', email: null, avatar_url: null, source: 'sync', team_id: 't1' }
    vi.mocked(bots.validate).mockClear()
    const wrapper = mount(BotForm, { props: { mode: 'create' }, global: { plugins: [ElementPlus, i18n] } })
    await flushPromises()
    const vm = wrapper.vm as unknown as { form: { platform: string; bot_key: string; relay_server_id: string | null; model: string; working_dir: string }; moreOpen: string[] }
    expect(vm.form.platform).toBe('feishu')
    expect(vm.moreOpen).toEqual([])
    expect(wrapper.find('.el-collapse-item.is-active').exists()).toBe(false)
    // 平台在最上面、名称紧随其后；运行时收进「更多设置」并已自动选好（Codex 排在 Claude 前面）。
    const essentials = wrapper.findAll('.employee-form-fields > .el-form-item').map(w => w.attributes('data-test'))
    expect(essentials.slice(0, 3)).toEqual(['platform', 'name', 'bot_key'])
    expect(wrapper.find('.employee-form-fields > [data-test="relay"]').exists()).toBe(false)
    expect(wrapper.find('.more-settings [data-test="relay"]').exists()).toBe(true)
    expect(vm.form.relay_server_id).toBe('r2')
    expect(vm.form.model).toBe('codex/gpt-5.5')
    expect(wrapper.find('[data-test="feishu-one-click"]').exists()).toBe(true)
    expect(wrapper.find('[data-test="cred-app_id"]').exists()).toBe(false)
    expect(wrapper.get('[data-test="submit"]').text()).toBe(i18n.global.t('feishuApp.scanAndCreate'))
    // 只填名称：标识按拼音生成，工作目录跟着标识走，直接就能提交。
    await wrapper.get('[data-test="name"] input').setValue('销售小王')
    await settle()
    expect(vm.form.bot_key).toBe('xiaoshouxiaowang')
    expect(vm.form.working_dir).toBe('/home/ai/xiaoshouxiaowang')
    await wrapper.get('[data-test="submit"]').trigger('click')
    await flushPromises()
    expect(bots.validate).toHaveBeenCalledWith(expect.objectContaining({ name: '销售小王', bot_key: 'xiaoshouxiaowang', relay_server_id: 'r2' }))
    wrapper.unmount()
  })

  it('stops following the name once the identifier is edited by hand', async () => {
    useAuthStore().user = { id: 'me', login_name: 'u', display_name: 'U', role: 'member', locale: 'zh', email: null, avatar_url: null, source: 'sync', team_id: 't1' }
    const wrapper = mount(BotForm, { props: { mode: 'create' }, global: { plugins: [ElementPlus, i18n] } })
    await flushPromises()
    const vm = wrapper.vm as unknown as { form: { bot_key: string } }
    await wrapper.get('[data-test="name"] input').setValue('AI 助手')
    await settle()
    expect(vm.form.bot_key).toBe('ai-zhushou')
    await wrapper.get('[data-test="bot_key"] input').setValue('helper')
    await wrapper.get('[data-test="name"] input').setValue('销售')
    await settle()
    expect(vm.form.bot_key).toBe('helper')
    wrapper.unmount()
  })

  it('adds a suffix when the generated identifier is taken, but not to one typed by hand', async () => {
    useAuthStore().user = { id: 'me', login_name: 'u', display_name: 'U', role: 'member', locale: 'zh', email: null, avatar_url: null, source: 'sync', team_id: 't1' }
    const error = vi.spyOn(ElMessage, 'error').mockReturnValue({ close: () => {} })
    vi.mocked(bots.validate).mockReset().mockRejectedValueOnce(new ApiError(409, 409, '机器人标识已存在')).mockResolvedValue({ valid: true })
    const wrapper = mount(BotForm, { props: { mode: 'create' }, global: { plugins: [ElementPlus, i18n] }, attachTo: document.body })
    await flushPromises()
    const vm = wrapper.vm as unknown as { form: { bot_key: string; working_dir: string } }
    await wrapper.get('[data-test="name"] input').setValue('销售')
    await settle()
    await wrapper.get('[data-test="submit"]').trigger('click')
    await flushPromises()
    expect(vi.mocked(bots.validate).mock.calls.map(c => c[0].bot_key)).toEqual(['xiaoshou', 'xiaoshou-2'])
    expect(vm.form.working_dir).toBe('/home/ai/xiaoshou-2')
    expect(error).not.toHaveBeenCalled()
    wrapper.unmount()

    vi.mocked(bots.validate).mockReset().mockRejectedValueOnce(new ApiError(409, 409, '机器人标识已存在')).mockResolvedValue({ valid: true })
    const manual = mount(BotForm, { props: { mode: 'create' }, global: { plugins: [ElementPlus, i18n] } })
    await flushPromises()
    await manual.get('[data-test="bot_key"] input').setValue('sales_bot')
    await manual.get('[data-test="name"] input').setValue('销售')
    await manual.get('[data-test="submit"]').trigger('click')
    await flushPromises()
    expect(bots.validate).toHaveBeenCalledTimes(1)
    expect(error).toHaveBeenCalled()
    error.mockRestore()
    manual.unmount()
  })

  it('opens more settings when no runtime is available to pick', async () => {
    useAuthStore().user = { id: 'me', login_name: 'u', display_name: 'U', role: 'member', locale: 'zh', email: null, avatar_url: null, source: 'sync', team_id: 't1' }
    const error = vi.spyOn(ElMessage, 'error').mockReturnValue({ close: () => {} })
    vi.mocked(relays.list).mockResolvedValueOnce({ items: [], total: 0, page: 1, per_page: 200 } as never)
    vi.mocked(bots.validate).mockClear()
    const wrapper = mount(BotForm, { props: { mode: 'create' }, global: { plugins: [ElementPlus, i18n] } })
    await flushPromises()
    const vm = wrapper.vm as unknown as { moreOpen: string[] }
    await wrapper.get('[data-test="name"] input').setValue('销售')
    await settle()
    await wrapper.get('[data-test="submit"]').trigger('click')
    await flushPromises()
    expect(wrapper.get('[data-test="relay"]').classes()).toContain('is-error')
    expect(bots.validate).not.toHaveBeenCalled()
    expect(vm.moreOpen).toEqual(['more'])
    error.mockRestore()
    wrapper.unmount()
  })

  it('validates first, then creates the employee from the scanned registration', async () => {
    useAuthStore().user = { id: 'me', login_name: 'u', display_name: 'U', role: 'member', locale: 'zh', email: null, avatar_url: null, source: 'sync', team_id: 't1' }
    vi.mocked(feishuApps.startRegistration).mockResolvedValue({ id: 'reg1', purpose: 'create', status: 'pending', bot_id: null, app_id: null, url: 'https://open.feishu.cn/page/launcher?user_code=A', expires_at: '', retry_after: 30, error: null, created_at: null, reused: false })
    vi.mocked(bots.create).mockClear()
    const wrapper = mount(BotForm, { props: { mode: 'create' }, global: { plugins: [ElementPlus, i18n] }, attachTo: document.body })
    await flushPromises()
    await wrapper.get('[data-test="bot_key"] input').setValue('sales_bot')
    await wrapper.get('[data-test="name"] input').setValue('销售')
    await (wrapper.vm as unknown as { selectRelay: (id: string) => Promise<void> }).selectRelay('r1')
    await wrapper.get('[data-test="submit"]').trigger('click')
    await flushPromises()
    expect(bots.validate).toHaveBeenCalledWith(expect.objectContaining({ bot_key: 'sales_bot', platform: 'feishu', credentials: {} }))
    expect(bots.create).not.toHaveBeenCalled()
    const dialog = wrapper.findComponent(FeishuRegistrationDialog)
    expect((dialog.props() as { visible: boolean }).visible).toBe(true)
    expect(feishuApps.startRegistration).toHaveBeenCalledWith(expect.objectContaining({ purpose: 'create', name: '销售', reuse: true }))
    dialog.vm.$emit('succeeded', { id: 'reg1', purpose: 'create', status: 'succeeded', app_id: 'cli_1' })
    await flushPromises()
    expect(bots.create).toHaveBeenCalledWith(expect.objectContaining({ bot_key: 'sales_bot', credentials: {}, feishu_registration_id: 'reg1' }))
    expect(wrapper.emitted('saved')).toBeTruthy()
    wrapper.unmount()
  })

  it('scans to create a WeCom bot when the platform switch is on and keeps a manual fallback', async () => {
    useAuthStore().user = { id: 'me', login_name: 'u', display_name: 'U', role: 'member', locale: 'zh', email: null, avatar_url: null, source: 'sync', team_id: 't1' }
    const qrOn = { default_model: 'vllm/claude-sonnet-4-6', default_verbosity_level: 2, default_effort_level: 'high' as const, wecom_qr_provisioning_enabled: true }
    vi.mocked(settings.defaults).mockResolvedValueOnce(qrOn)
    vi.mocked(wecomBots.startProvision).mockResolvedValue({ id: 'p1', status: 'pending', bot_id: null, wecom_bot_id: null, url: 'https://work.weixin.qq.com/ai/qc/c?s=Ab12Cd34Ef56Gh78', upstream_status: null, verified: false, expires_at: '', retry_after: 30, error: null, created_at: null, reused: false })
    vi.mocked(bots.create).mockClear()
    vi.mocked(bots.validate).mockClear()
    const fill = async (wrapper: ReturnType<typeof mount>) => {
      await wrapper.get('[data-test="bot_key"] input').setValue('wecom_bot')
      await wrapper.get('[data-test="name"] input').setValue('销售')
      await (wrapper.vm as unknown as { selectRelay: (id: string) => Promise<void> }).selectRelay('r1')
      ;(wrapper.vm as unknown as { form: { platform: string } }).form.platform = 'wecom'
      await flushPromises()
    }
    const wrapper = mount(BotForm, { props: { mode: 'create' }, global: { plugins: [ElementPlus, i18n] }, attachTo: document.body })
    await flushPromises()
    await fill(wrapper)
    expect(wrapper.find('[data-test="wecom-one-click"]').exists()).toBe(true)
    expect(wrapper.find('[data-test="cred-bot_id"]').exists()).toBe(false)
    expect(wrapper.get('[data-test="submit"]').text()).toBe(i18n.global.t('wecomBot.scanAndCreate'))
    await wrapper.get('[data-test="submit"]').trigger('click')
    await flushPromises()
    expect(bots.validate).toHaveBeenCalledWith(expect.objectContaining({ bot_key: 'wecom_bot', platform: 'wecom', credentials: {} }))
    expect(bots.create).not.toHaveBeenCalled()
    const dialog = wrapper.findComponent(WecomProvisionDialog)
    expect((dialog.props() as { visible: boolean }).visible).toBe(true)
    const alert = vi.spyOn(ElMessageBox, 'alert').mockResolvedValue('confirm' as never)
    dialog.vm.$emit('succeeded', { id: 'p1', status: 'succeeded', wecom_bot_id: 'aib-1', verified: true })
    await flushPromises()
    expect(bots.create).toHaveBeenCalledWith(expect.objectContaining({ bot_key: 'wecom_bot', credentials: {}, wecom_provision_id: 'p1' }))
    expect(wrapper.emitted('saved')).toBeTruthy()
    // 创建后单独提醒改「多人使用」，不随弹窗关闭一闪而过。
    expect(alert).toHaveBeenCalledWith(i18n.global.t('wecomBot.usageModeHint'), expect.any(String), expect.objectContaining({ type: 'warning' }))
    alert.mockRestore()
    wrapper.unmount()

    // 兜底：同一页面改为手动填写 Bot ID 与 Secret，直接创建（后端同样先校验）。
    vi.mocked(settings.defaults).mockResolvedValueOnce(qrOn)
    vi.mocked(bots.create).mockClear()
    const manual = mount(BotForm, { props: { mode: 'create' }, global: { plugins: [ElementPlus, i18n] }, attachTo: document.body })
    await flushPromises()
    await fill(manual)
    manual.get('[data-test="wecom-manual-credentials"]').findComponent({ name: 'ElSwitch' }).vm.$emit('update:modelValue', true)
    await flushPromises()
    expect(manual.find('[data-test="wecom-one-click"]').exists()).toBe(false)
    await manual.get('[data-test="cred-bot_id"] input').setValue('aib-manual')
    await manual.get('[data-test="cred-secret"] input').setValue('manual-secret')
    await manual.get('[data-test="submit"]').trigger('click')
    await flushPromises()
    expect(bots.create).toHaveBeenCalledWith(expect.objectContaining({ credentials: { bot_id: 'aib-manual', secret: 'manual-secret' } }))
    expect(vi.mocked(bots.create).mock.calls[0][0]).not.toHaveProperty('wecom_provision_id')
    manual.unmount()
  })

  // 模型目录为空或全部退役时默认模型是 null：保持空，由必填校验提示用户选择。
  it('keeps the model empty when there is no default model', async () => {
    useAuthStore().user = { id: 'me', login_name: 'u', display_name: 'U', role: 'member', locale: 'zh', email: null, avatar_url: null, source: 'sync', team_id: 't1' }
    vi.mocked(settings.defaults).mockResolvedValueOnce({ default_model: null, default_verbosity_level: 3, default_effort_level: null })
    vi.mocked(relays.list).mockResolvedValueOnce({ items: [], total: 0, page: 1, per_page: 200 } as never)
    const wrapper = mount(BotForm, { props: { mode: 'create' }, global: { plugins: [ElementPlus, i18n] } })
    await flushPromises()
    const vm = wrapper.vm as unknown as { form: { model: string; verbosity_level: number } }
    expect(vm.form.model).toBe('')
    expect(vm.form.verbosity_level).toBe(3)
    wrapper.unmount()
  })

  it('keeps the form open when a masked variable was only partly replaced', async () => {
    const error = vi.spyOn(ElMessage, 'error').mockClear()
    vi.mocked(bots.patch).mockClear()
    const wrapper = mount(BotForm, { props: { mode: 'edit', bot: { ...editBot, env_vars: { API_KEY: 'ab••••gh' } } }, global: { plugins: [ElementPlus, i18n] } })
    await flushPromises()
    const value = wrapper.get('[data-test="row-value-0"] input')
    await value.setValue('newvalue••••gh')
    await wrapper.get('[data-test="submit"]').trigger('click'); await flushPromises()
    expect(bots.patch).not.toHaveBeenCalled()
    expect(error).toHaveBeenLastCalledWith(i18n.global.t('skillEditor.modifiedMask'))
    vi.mocked(bots.patch).mockResolvedValueOnce(editBot)
    await value.setValue('completely-new')
    await wrapper.get('[data-test="submit"]').trigger('click'); await flushPromises()
    expect(vi.mocked(bots.patch).mock.lastCall![1]).toEqual({ env_vars: { API_KEY: 'completely-new' } })
    wrapper.unmount()
  })

  it('keeps the form and the pasted text while the variables cannot be read', async () => {
    const error = vi.spyOn(ElMessage, 'error').mockClear()
    vi.mocked(bots.patch).mockClear()
    const wrapper = mount(BotForm, { props: { mode: 'edit', bot: editBot }, global: { plugins: [ElementPlus, i18n] } })
    await flushPromises()
    await wrapper.get('[data-test="mode-raw"]').trigger('click')
    const area = wrapper.get('[data-test="raw-text"] textarea')
    const broken = 'REGION=cn\nAPI_KEY="new'
    await area.setValue(broken); await area.trigger('blur')
    await wrapper.get('[data-test="submit"]').trigger('click'); await flushPromises()
    expect(bots.patch).not.toHaveBeenCalled()
    expect(wrapper.emitted('cancel')).toBeUndefined()
    expect((area.element as HTMLTextAreaElement).value).toBe(broken)
    expect(error).toHaveBeenLastCalledWith(i18n.global.t('skillEditor.envError.quote', { line: 2 }))
    // 切回表格放弃这段内容后，不再拦着保存。
    await wrapper.get('[data-test="mode-kv"]').trigger('click')
    await wrapper.get('[data-test="submit"]').trigger('click'); await flushPromises()
    expect(wrapper.emitted('cancel')).toHaveLength(1)
    wrapper.unmount()
  })
})
