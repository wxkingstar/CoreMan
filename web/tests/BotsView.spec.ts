import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus, { ElMessageBox } from 'element-plus'
import { createPinia, setActivePinia } from 'pinia'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { createMemoryHistory, createRouter } from 'vue-router'

// vi.mock() 工厂会被提升到模块顶部，直接引用模块级 const 会 ReferenceError；
// vi.hoisted() 先于它执行，返回值可以安全地在工厂里用。
const { bot } = vi.hoisted(() => {
  const perms = { role: 'creator', can_view_sensitive: true, can_view_env_full: false, can_edit: true, can_switch_relay: true, can_toggle: true, can_delete: true, can_manage_members: true, can_reassign_team: false }
  return {
    bot: { id: 'b1', bot_key: 'sales_bot', platform: 'wecom', name: '销售助手', description: '', avatar_url: null, enabled: true, team_id: 't1', team_name: '销售', created_by: 'me', created_by_name: 'U', relay_server_id: 'r1', relay_name: 'claude01', relay_url: 'http://h:1', model: 'vllm/claude-sonnet-4-6', backend: 'claude', working_dir: '/data/skills/sales_bot', verbosity_level: 1, effort_level: null, sse_timeout_seconds: 3600, welcome_message: null, rich_cards: true, dev_mode: false, notify_webhook_url: null, member_count: 0, allowed_user_count: 0, permissions: perms, version: 1, created_at: '', updated_at: '' },
  }
})

vi.mock('@/api/admin', () => ({
  bots: { list: vi.fn().mockResolvedValue({ items: [bot], total: 1, page: 1, per_page: 50 }), usedModels: vi.fn().mockResolvedValue([]), toggle: vi.fn().mockResolvedValue({ ...bot, enabled: false }), remove: vi.fn(), activeTasks: vi.fn() },
  relays: { list: vi.fn().mockResolvedValue({ items: [], total: 0, page: 1, per_page: 200 }) },
  catalog: { list: vi.fn().mockResolvedValue([]) },
}))

import { bots, catalog, relays } from '@/api/admin'
import { i18n } from '@/i18n'
import { useAuthStore } from '@/stores/auth'
import BotsView from '@/views/BotsView.vue'

describe('BotsView', () => {
  beforeEach(() => setActivePinia(createPinia()))

  it('lists bots with scope=mine and toggles', async () => {
    useAuthStore().user = { id: 'me', login_name: 'u', display_name: 'U', role: 'member', locale: 'zh', email: null, avatar_url: null, source: 'sync', team_id: 't1' }
    const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/', component: BotsView }, { path: '/bots/:id', name: 'bot-detail', component: { template: '<div />' } }] })
    const wrapper = mount(BotsView, { global: { plugins: [ElementPlus, i18n, router] } })
    await flushPromises()
    expect(bots.list).toHaveBeenCalledWith(expect.objectContaining({ scope: 'mine', page: 1, per_page: 50 }))
    expect(wrapper.text()).toContain('销售助手')
    expect(wrapper.text()).toContain('claude01')
    const confirm = vi.spyOn(ElMessageBox, 'confirm').mockResolvedValue('confirm' as never)
    await wrapper.get('[data-test="toggle-b1"]').trigger('click')
    await flushPromises()
    expect(bots.toggle).toHaveBeenCalledWith('b1')
    confirm.mockRestore()
  })

  it('links to usage statistics and runtime management before the create button, without a platform column', async () => {
    useAuthStore().user = { id: 'me', login_name: 'u', display_name: 'U', role: 'member', locale: 'zh', email: null, avatar_url: null, source: 'sync', team_id: 't1' }
    const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/', component: BotsView }, { path: '/statistics', name: 'statistics', component: { template: '<div />' } }, { path: '/runtimes', name: 'relays', component: { template: '<div />' } }] })
    const wrapper = mount(BotsView, { global: { plugins: [ElementPlus, i18n, router] } })
    await flushPromises()
    expect(wrapper.findAll('.page-header button').map(b => b.text())).toEqual(['使用统计', '运行时管理', '新建AI 员工'])
    expect(wrapper.findAll('.el-table__header th').map(th => th.text())).not.toContain('平台')
    await wrapper.get('[data-test="go-statistics"]').trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.path).toBe('/statistics')
    await wrapper.get('[data-test="go-runtimes"]').trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.path).toBe('/runtimes')
  })

  it('asks before disabling an employee, naming it and the consequence, and sends nothing when cancelled', async () => {
    vi.mocked(bots.list).mockResolvedValueOnce({ items: [{ ...bot, enabled: true }] as never, total: 1, page: 1, per_page: 50 })
    vi.mocked(bots.toggle).mockClear()
    const confirm = vi.spyOn(ElMessageBox, 'confirm').mockRejectedValueOnce('cancel')
    useAuthStore().user = { id: 'me', login_name: 'u', display_name: 'U', role: 'member', locale: 'zh', email: null, avatar_url: null, source: 'sync', team_id: 't1' }
    const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/', component: BotsView }, { path: '/bots/:id', name: 'bot-detail', component: { template: '<div />' } }] })
    const wrapper = mount(BotsView, { global: { plugins: [ElementPlus, i18n, router] } })
    await flushPromises()
    await wrapper.get('[data-test="toggle-b1"]').trigger('click')
    await flushPromises()
    expect(confirm).toHaveBeenCalledTimes(1)
    expect(String(confirm.mock.calls[0][0])).toContain('「销售助手」')
    expect(String(confirm.mock.calls[0][0])).toContain('不再接收和回复消息')
    expect(bots.toggle).not.toHaveBeenCalled()
    confirm.mockResolvedValueOnce('confirm' as never)
    await wrapper.get('[data-test="toggle-b1"]').trigger('click')
    await flushPromises()
    expect(confirm).toHaveBeenCalledTimes(2)
    expect(bots.toggle).toHaveBeenCalledTimes(1)
    expect(bots.toggle).toHaveBeenCalledWith('b1')
    confirm.mockRestore()
  })

  it('enables a disabled employee right away without asking', async () => {
    vi.mocked(bots.list).mockResolvedValueOnce({ items: [{ ...bot, enabled: false }] as never, total: 1, page: 1, per_page: 50 })
    vi.mocked(bots.toggle).mockClear()
    vi.mocked(bots.toggle).mockResolvedValueOnce({ ...bot, enabled: true } as never)
    const confirm = vi.spyOn(ElMessageBox, 'confirm').mockRejectedValue('cancel')
    useAuthStore().user = { id: 'me', login_name: 'u', display_name: 'U', role: 'member', locale: 'zh', email: null, avatar_url: null, source: 'sync', team_id: 't1' }
    const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/', component: BotsView }, { path: '/bots/:id', name: 'bot-detail', component: { template: '<div />' } }] })
    const wrapper = mount(BotsView, { global: { plugins: [ElementPlus, i18n, router] } })
    await flushPromises()
    await wrapper.get('[data-test="toggle-b1"]').trigger('click')
    await flushPromises()
    expect(confirm).not.toHaveBeenCalled()
    expect(bots.toggle).toHaveBeenCalledWith('b1')
    confirm.mockRestore()
  })

  it('flips a switch only once however often it is clicked while the request is pending', async () => {
    vi.mocked(bots.list).mockResolvedValueOnce({ items: [{ ...bot, enabled: false }] as never, total: 1, page: 1, per_page: 50 })
    let finish!: (value: never) => void
    vi.mocked(bots.toggle).mockClear().mockImplementationOnce(() => new Promise((resolve) => { finish = resolve }))
    useAuthStore().user = { id: 'me', login_name: 'u', display_name: 'U', role: 'member', locale: 'zh', email: null, avatar_url: null, source: 'sync', team_id: 't1' }
    const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/', component: BotsView }, { path: '/bots/:id', name: 'bot-detail', component: { template: '<div />' } }] })
    const wrapper = mount(BotsView, { global: { plugins: [ElementPlus, i18n, router] } })
    await flushPromises()
    const control = () => wrapper.get('[data-test="toggle-b1"]')
    void control().trigger('click')
    void control().trigger('click')
    await flushPromises()
    await control().trigger('click')
    await flushPromises()
    expect(bots.toggle).toHaveBeenCalledTimes(1)
    expect(control().classes()).toContain('is-disabled')
    finish({ ...bot, enabled: true } as never)
    await flushPromises()
    expect(control().classes()).toContain('is-checked')
    expect(control().classes()).not.toContain('is-disabled')
  })

  it('names the employee in the delete confirmation and deletes only after it is confirmed', async () => {
    vi.mocked(bots.list).mockResolvedValueOnce({ items: [{ ...bot }] as never, total: 1, page: 1, per_page: 50 })
    const confirm = vi.spyOn(ElMessageBox, 'confirm').mockRejectedValueOnce('cancel')
    useAuthStore().user = { id: 'me', login_name: 'u', display_name: 'U', role: 'member', locale: 'zh', email: null, avatar_url: null, source: 'sync', team_id: 't1' }
    const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/', component: BotsView }, { path: '/bots/:id', name: 'bot-detail', component: { template: '<div />' } }] })
    const wrapper = mount(BotsView, { global: { plugins: [ElementPlus, i18n, router] } })
    await flushPromises()
    await wrapper.get('[data-test="delete-b1"]').trigger('click')
    await flushPromises()
    expect(String(confirm.mock.calls[0][0])).toContain('「销售助手」')
    expect(bots.remove).not.toHaveBeenCalled()
    confirm.mockResolvedValueOnce('confirm' as never)
    await wrapper.get('[data-test="delete-b1"]').trigger('click')
    await flushPromises()
    expect(bots.remove).toHaveBeenCalledWith('b1')
    confirm.mockRestore()
  })

  it('clicking the active-task count lists start time, elapsed time and who triggered it', async () => {
    const started = new Date(Date.now() - 75 * 60_000).toISOString()
    vi.mocked(bots.list).mockResolvedValueOnce({ items: [{ ...bot, active_tasks: { count: 2, latest_started_at: started } }] as never, total: 1, page: 1, per_page: 50 })
    vi.mocked(bots.activeTasks).mockResolvedValueOnce([
      { id: 1, kind: 'chat', status: 'running', started_at: started, chat_type: 'group', triggered_by: '张三' },
      { id: 2, kind: 'cron_run', status: 'claimed', started_at: null, chat_type: null, triggered_by: null },
    ])
    useAuthStore().user = { id: 'me', login_name: 'u', display_name: 'U', role: 'member', locale: 'zh', email: null, avatar_url: null, source: 'sync', team_id: 't1' }
    const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/', component: BotsView }, { path: '/bots/:id', name: 'bot-detail', component: { template: '<div />' } }] })
    const wrapper = mount(BotsView, { attachTo: document.body, global: { plugins: [ElementPlus, i18n, router] } })
    await flushPromises()
    await wrapper.get('[data-test="active-b1"]').trigger('click')
    await flushPromises()
    expect(bots.activeTasks).toHaveBeenCalledWith('b1')
    const table = document.querySelector('[data-test="active-tasks-table"]')!.textContent!
    expect(table).toContain('张三')
    expect(table).toContain('1 小时 15 分钟')
    expect(table).toContain('群聊')
    expect(table).toContain('对话')
    expect(table).toContain('定时任务')
    wrapper.unmount()
  })

  it('opens the switch dialog in place, stays on the list and reloads after switching', async () => {
    useAuthStore().user = { id: 'me', login_name: 'u', display_name: 'U', role: 'member', locale: 'zh', email: null, avatar_url: null, source: 'sync', team_id: 't1' }
    const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/', component: BotsView }, { path: '/bots/:id', name: 'bot-detail', component: { template: '<div />' } }] })
    await router.push('/')
    const wrapper = mount(BotsView, { global: { plugins: [ElementPlus, i18n, router], stubs: { SwitchRelayDialog: { name: 'SwitchRelayDialog', props: ['bot', 'visible'], template: '<div data-test="switch-dialog" />' } } } })
    await flushPromises()
    vi.mocked(bots.list).mockClear()
    await wrapper.get('[data-test="switch-b1"]').trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.path).toBe('/')
    const dialog = wrapper.findComponent({ name: 'SwitchRelayDialog' })
    expect(dialog.props('bot')).toMatchObject({ id: 'b1' })
    dialog.vm.$emit('switched', { old_relay_id: 'r1', new_relay_id: 'r2', old_model: bot.model, new_model: bot.model, bot })
    dialog.vm.$emit('update:visible', false)
    await flushPromises()
    expect(bots.list).toHaveBeenCalled()
    expect(router.currentRoute.value.path).toBe('/')
    expect(wrapper.find('[data-test="switch-dialog"]').exists()).toBe(false)
  })

  it('shows backend logo, device icon, health dot, 7d quota always and 5h quota only >= 90%', async () => {
    const future = new Date(Date.now() + 86400_000).toISOString()
    const studio = { ...bot, id: 'b2', relay_server_id: 'r2', relay_name: 'MacStudio-A / claude' }
    const mini = { ...bot, id: 'b3', relay_server_id: 'r3', relay_name: 'mac-mini-b' }
    vi.mocked(bots.list).mockResolvedValueOnce({ items: [bot, studio, mini] as never, total: 3, page: 1, per_page: 50 })
    vi.mocked(relays.list).mockResolvedValueOnce({ items: [
      { id: 'r1', model_provider: 'claude', health_status: 'healthy', runtime_online: true, rate_limit_5h_used_pct: 95, rate_limit_5h_resets_at: new Date(Date.now() - 60_000).toISOString(), rate_limit_7d_used_pct: 50, rate_limit_7d_resets_at: future },
      { id: 'r2', model_provider: 'claude', health_status: 'healthy', runtime_online: false, rate_limit_5h_used_pct: 10, rate_limit_5h_resets_at: future, rate_limit_7d_used_pct: '98.0', rate_limit_7d_resets_at: future },
      { id: 'r3', model_provider: 'claude', health_status: 'healthy', runtime_online: true, rate_limit_5h_used_pct: 92, rate_limit_5h_resets_at: future, rate_limit_7d_used_pct: 30, rate_limit_7d_resets_at: future },
    ] as never, total: 3, page: 1, per_page: 200 })
    vi.mocked(catalog.list).mockResolvedValueOnce([{ provider: 'claude', model: 'vllm/claude-sonnet-4-6', display_name: 'Sonnet 4.6', is_default: false, retired: false, supports_xhigh: false, supports_max: false, sort_order: 1, backend: 'claude' }])
    useAuthStore().user = { id: 'me', login_name: 'u', display_name: 'U', role: 'member', locale: 'zh', email: null, avatar_url: null, source: 'sync', team_id: 't1' }
    const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/', component: BotsView }, { path: '/bots/:id', name: 'bot-detail', component: { template: '<div />' } }] })
    const wrapper = mount(BotsView, { global: { plugins: [ElementPlus, i18n, router] } })
    await flushPromises()
    expect(wrapper.get('[data-test="backend-b1"]').text()).toBe('Claude Code')
    expect(wrapper.get('[data-test="backend-b1"] img').attributes('src')).toBe('/providers/claude.svg')
    expect(wrapper.text()).toContain('Sonnet 4.6')
    expect(wrapper.findAll('[data-device]').map((e) => e.attributes('data-device'))).toEqual(['server', 'mac-studio', 'mac-mini'])
    expect(wrapper.get('[data-test="health-b1"]').classes()).toContain('health-healthy')
    expect(wrapper.get('[data-test="health-b2"]').classes()).toContain('health-down')
    // 7d 总是显示；b1 的 5h 虽然 95% 但已经重置过，不显示；b2 的 5h 只有 10%，不显示；b3 的 5h 92% 还没重置，显示。
    expect(wrapper.get('[data-test="quota-7d-b1"]').text()).toContain('50%')
    expect(wrapper.find('[data-test="quota-5h-b1"]').exists()).toBe(false)
    expect(wrapper.get('[data-test="quota-7d-b2"]').text()).toContain('98%')
    expect(wrapper.find('[data-test="quota-5h-b2"]').exists()).toBe(false)
    expect(wrapper.get('[data-test="quota-5h-b3"]').text()).toContain('92%')
    expect(wrapper.get('[data-test="quota-7d-b3"]').text()).toContain('30%')
  })

  it('filters by machine and provider separately, one option per machine, each with an icon', async () => {
    vi.mocked(relays.list).mockResolvedValueOnce({ items: [
      { id: 'r1', name: 'MacStudio-A / claude', runtime_node_id: 'n1', runtime_name: 'MacStudio-A', model_provider: 'claude' },
      { id: 'r2', name: 'MacStudio-A / codex', runtime_node_id: 'n1', runtime_name: 'MacStudio-A', model_provider: 'codex' },
      { id: 'r3', name: 'cloud-b / claude', runtime_node_id: 'n2', runtime_name: 'cloud-b', model_provider: 'claude' },
    ] as never, total: 3, page: 1, per_page: 200 })
    useAuthStore().user = { id: 'me', login_name: 'u', display_name: 'U', role: 'member', locale: 'zh', email: null, avatar_url: null, source: 'sync', team_id: 't1' }
    const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/', component: BotsView }, { path: '/bots/:id', name: 'bot-detail', component: { template: '<div />' } }] })
    const wrapper = mount(BotsView, { attachTo: document.body, global: { plugins: [ElementPlus, i18n, router] } })
    await flushPromises()
    const select = (label: string) => wrapper.findAllComponents({ name: 'ElSelect' }).find((s) => s.props('placeholder') === label)!
    const options = (label: string) => select(label).findAllComponents({ name: 'ElOption' })
    expect(options('机器').map((o) => [o.props('label'), o.props('value')])).toEqual([['MacStudio-A', 'n1'], ['cloud-b', 'n2']])
    expect(options('机器').map((o) => o.find('[data-device]').attributes('data-device'))).toEqual(['mac-studio', 'server'])
    expect(options('底座').map((o) => o.props('value'))).toEqual(['claude', 'antigravity', 'codex', 'opencode'])
    expect(options('底座')[2].find('img').attributes('src')).toBe('/providers/openai.svg')
    select('机器').vm.$emit('update:modelValue', 'n1')
    select('底座').vm.$emit('update:modelValue', 'codex')
    await flushPromises()
    expect(select('机器').find('.el-select__prefix [data-device="mac-studio"]').exists()).toBe(true)
    expect(select('底座').find('.el-select__prefix img').attributes('src')).toBe('/providers/openai.svg')
    vi.mocked(bots.list).mockClear()
    await wrapper.findAll('button').find((b) => b.text() === '查询' || b.text() === '搜索')!.trigger('click')
    await flushPromises()
    expect(bots.list).toHaveBeenCalledWith(expect.objectContaining({ runtime_node_id: 'n1', provider: 'codex' }))
    wrapper.unmount()
  })

  it('model filter lists only the models in use, under the names shown in the list', async () => {
    const row = { provider: 'codex', is_default: false, retired: false, supports_xhigh: false, supports_max: false, sort_order: 1, backend: 'codex' as const }
    vi.mocked(catalog.list).mockResolvedValueOnce([
      { ...row, model: 'codex/gpt-6-astra', display_name: 'GPT-6 Astra' },
      { ...row, model: 'codex/gpt-5-old', display_name: 'GPT-5 Old', retired: true },
      { ...row, model: 'codex/gpt-unused', display_name: 'GPT Unused' },
    ])
    vi.mocked(bots.usedModels).mockResolvedValueOnce(['codex/gpt-6-astra', 'codex/gpt-5-old'])
    useAuthStore().user = { id: 'me', login_name: 'u', display_name: 'U', role: 'member', locale: 'zh', email: null, avatar_url: null, source: 'sync', team_id: 't1' }
    const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/', component: BotsView }, { path: '/bots/:id', name: 'bot-detail', component: { template: '<div />' } }] })
    const wrapper = mount(BotsView, { attachTo: document.body, global: { plugins: [ElementPlus, i18n, router] } })
    await flushPromises()
    const select = wrapper.findAllComponents({ name: 'ElSelect' }).find((s) => s.props('placeholder') === '模型')!
    // 停用但还有人在用的要列；没人用的不列；目录里没有的（本页那条）显示原始 ID。
    expect(select.findAllComponents({ name: 'ElOption' }).map((o) => [o.props('label'), o.props('value')])).toEqual([
      ['GPT-5 Old', 'codex/gpt-5-old'],
      ['GPT-6 Astra', 'codex/gpt-6-astra'],
      ['vllm/claude-sonnet-4-6', 'vllm/claude-sonnet-4-6'],
    ])
    wrapper.unmount()
  })

  // 列宽合计超过常见笔记本的内容区，表格会横向滚动；操作列固定在右侧，才不用先滚到头再操作。jsdom 不排版，只能守住列属性。
  it('pins the actions column to the right so it stays reachable when the table scrolls sideways', async () => {
    useAuthStore().user = { id: 'me', login_name: 'u', display_name: 'U', role: 'member', locale: 'zh', email: null, avatar_url: null, source: 'sync', team_id: 't1' }
    const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/', component: BotsView }, { path: '/bots/:id', name: 'bot-detail', component: { template: '<div />' } }] })
    const wrapper = mount(BotsView, { global: { plugins: [ElementPlus, i18n, router] } })
    await flushPromises()
    const actions = wrapper.findAllComponents({ name: 'ElTableColumn' }).filter((c) => c.props('label') === i18n.global.t('common.actions'))
    expect(actions.map((c) => c.props('fixed'))).toEqual(['right'])
    wrapper.unmount()
  })

  // 下拉清空后的值是 undefined，不是 null 或空字符串。
  it('stops counting a filter on a phone once its dropdown is cleared', async () => {
    useAuthStore().user = { id: 'me', login_name: 'u', display_name: 'U', role: 'member', locale: 'zh', email: null, avatar_url: null, source: 'sync', team_id: 't1' }
    // 前面用例筛选过的条件会从 sessionStorage 恢复。
    sessionStorage.clear()
    vi.stubGlobal('matchMedia', () => ({ matches: true, addEventListener: () => {}, removeEventListener: () => {} }))
    const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/', component: BotsView }, { path: '/bots/:id', name: 'bot-detail', component: { template: '<div />' } }] })
    const wrapper = mount(BotsView, { attachTo: document.body, global: { plugins: [ElementPlus, i18n, router] } })
    await flushPromises()
    const platform = wrapper.findAllComponents({ name: 'ElSelect' }).find((s) => s.props('placeholder') === '平台')!
    platform.vm.$emit('update:modelValue', 'feishu')
    await flushPromises()
    expect(wrapper.get('[data-test="filter-toggle"]').text()).toBe('筛选（已用 1 项）')
    await platform.trigger('mouseenter')
    await platform.get('.el-select__clear').trigger('click')
    await flushPromises()
    expect(wrapper.get('[data-test="filter-toggle"]').text()).toBe('筛选')
    vi.unstubAllGlobals()
    wrapper.unmount()
  })
})
