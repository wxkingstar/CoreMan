import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus, { ElMessageBox } from 'element-plus'
import { createPinia, setActivePinia } from 'pinia'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { createMemoryHistory, createRouter } from 'vue-router'

const perms = (over: Record<string, unknown> = {}) => ({
  role: 'creator', can_view_sensitive: true, can_view_env_full: false, can_edit: true,
  can_switch_relay: true, can_toggle: true, can_delete: true, can_manage_members: true,
  can_reassign_team: false, ...over,
})
const bot = (over: Record<string, unknown> = {}) => ({
  id: 'b1', bot_key: 'sales_bot', platform: 'wecom', name: '销售助手', description: '', avatar_url: null,
  enabled: true, team_id: 't1', team_name: '销售', created_by: 'me', created_by_name: 'U',
  relay_server_id: 'r1', relay_name: 'claude01', relay_url: 'http://h:1', model: 'vllm/claude-sonnet-4-6',
  backend: 'claude', working_dir: '/data/skills/sales_bot', verbosity_level: 1, effort_level: null,
  sse_timeout_seconds: 3600, welcome_message: null, rich_cards: true, dev_mode: false, notify_webhook_url: 'ht••••-1',
  member_count: 1, allowed_user_count: 0, permissions: perms(), version: 1,
  created_at: '2026-09-10T00:00:00Z', updated_at: '2026-09-10T00:00:00Z', system_prompt: '你是销售',
  credentials: { bot_id: 'we••••-1', secret: 'we••••ue' }, env_vars: { DB_PASSWORD: 'pw••••56' }, ...over,
})

vi.mock('@/api/admin', () => ({
  bots: {
    get: vi.fn(),
    members: vi.fn().mockResolvedValue([{ user_id: 'u1', login_name: 'lisi', display_name: '李四', added_at: '', added_by: 'me' }]),
    allowedUsers: vi.fn().mockResolvedValue([]),
    approvers: vi.fn().mockResolvedValue([]),
    addMember: vi.fn(),
    removeMember: vi.fn().mockResolvedValue(null),
    toggle: vi.fn(),
    remove: vi.fn(),
    setAllowedUsers: vi.fn(),
  },
  relays: { list: vi.fn().mockResolvedValue({ items: [], total: 0, page: 1, per_page: 200 }) },
  users: { list: vi.fn().mockResolvedValue({ items: [], total: 0, page: 1, per_page: 20 }) },
  catalog: { list: vi.fn().mockResolvedValue([]) },
  settings: { defaults: vi.fn().mockResolvedValue({}) },
  teams: { list: vi.fn().mockResolvedValue([]) },
}))

import { bots } from '@/api/admin'
import BotAllowedUsersPanel from '@/components/bot/BotAllowedUsersPanel.vue'
import UserPicker from '@/components/UserPicker.vue'
import { i18n } from '@/i18n'
import { useAuthStore } from '@/stores/auth'
import BotDetailView from '@/views/BotDetailView.vue'
import SwitchRelayDialog from '@/views/SwitchRelayDialog.vue'

let router: ReturnType<typeof createRouter>

async function mountDetail(data: ReturnType<typeof bot>, path = '/bots/b1') {
  vi.mocked(bots.get).mockResolvedValue(data as never)
  router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: '/bots', name: 'bots', component: { template: '<div />' } },
      { path: '/bots/:id', name: 'bot-detail', component: BotDetailView },
    ],
  })
  await router.push(path)
  await router.isReady()
  const wrapper = mount(BotDetailView, { global: { plugins: [ElementPlus, i18n, router] }, attachTo: document.body })
  await flushPromises()
  return wrapper
}

async function openAccessTab(wrapper: Awaited<ReturnType<typeof mountDetail>>) {
  ;(wrapper.vm as unknown as { detailTab: string }).detailTab = 'access'
  await flushPromises()
}

describe('BotDetailView', () => {
  beforeEach(() => setActivePinia(createPinia()))

  it('shows sensitive fields for creator and manages members', async () => {
    useAuthStore().user = { id: 'me', login_name: 'u', display_name: 'U', role: 'member', locale: 'zh', email: null, avatar_url: null, source: 'sync', team_id: 't1' }
    const wrapper = await mountDetail(bot())
    expect(wrapper.text()).toContain('你是销售')
    expect(wrapper.text()).toContain('we••••ue')
    // 通知目的地已移到定时任务，员工详情不再展示。
    expect(wrapper.text()).not.toContain('ht••••-1')
    await openAccessTab(wrapper)
    expect(document.body.textContent).toContain('李四')
    document.querySelector<HTMLButtonElement>('[data-test="remove-member-u1"]')!.click()
    await flushPromises()
    expect(bots.removeMember).toHaveBeenCalledWith('b1', 'u1')
    wrapper.unmount()
  })

  // 工作目录 pending / failed 时任务不会被认领；迁移失败（ready 带着错误）照常工作，不报警。
  it('warns prominently only while the workspace keeps tasks from running', async () => {
    useAuthStore().user = { id: 'me', login_name: 'u', display_name: 'U', role: 'member', locale: 'zh', email: null, avatar_url: null, source: 'sync', team_id: 't1' }
    let wrapper = await mountDetail(bot({ workspace_state: 'failed', workspace_error: 'AGENTS.md 与 CLAUDE.md 内容不一致' }))
    const alert = wrapper.find('[data-test="workspace-blocked"]')
    expect(alert.exists()).toBe(true)
    expect(alert.text()).toContain(i18n.global.t('bots.detail.workspaceBlocked'))
    expect(alert.text()).toContain('AGENTS.md 与 CLAUDE.md 内容不一致')
    wrapper.unmount()
    wrapper = await mountDetail(bot({ workspace_state: 'ready', workspace_error: '迁移失败：目标离线' }))
    expect(wrapper.find('[data-test="workspace-blocked"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('hides sensitive section and write buttons for outsiders', async () => {
    useAuthStore().user = { id: 'x', login_name: 'x', display_name: 'X', role: 'member', locale: 'zh', email: null, avatar_url: null, source: 'sync', team_id: null }
    const data = bot({ permissions: perms({ role: null, can_view_sensitive: false, can_edit: false, can_switch_relay: false, can_toggle: false, can_delete: false, can_manage_members: false }) })
    delete (data as Record<string, unknown>).system_prompt
    delete (data as Record<string, unknown>).credentials
    delete (data as Record<string, unknown>).env_vars
    delete (data as Record<string, unknown>).notify_webhook_url
    const wrapper = await mountDetail(data)
    expect(wrapper.text()).not.toContain(i18n.global.t('bots.detail.sensitive'))
    expect(wrapper.text()).not.toContain('ht••••-1')
    expect(wrapper.find('[data-test="edit-bot"]').exists()).toBe(false)
    expect(wrapper.find('[data-test="delete-bot"]').exists()).toBe(false)
    wrapper.unmount()
  })

  // 后端 build_out 里 env_vars_full 只看 can_view_env_full，与 can_view_sensitive 无关：
  // AI 委员会成员既不是创建者也不是协作者时，只会拿到明文这一块，页面不能把它一起藏掉。
  it('shows the plaintext env table when only can_view_env_full is granted', async () => {
    useAuthStore().user = { id: 'c', login_name: 'c', display_name: 'C', role: 'ai_committee', locale: 'zh', email: null, avatar_url: null, source: 'sync', team_id: null }
    const data = bot({
      permissions: perms({
        role: null, can_view_sensitive: false, can_view_env_full: true, can_edit: false,
        can_delete: false, can_manage_members: false, can_reassign_team: true,
      }),
      env_vars_full: { DB_PASSWORD: 'pw-123456' },
    })
    delete (data as Record<string, unknown>).system_prompt
    delete (data as Record<string, unknown>).credentials
    delete (data as Record<string, unknown>).env_vars
    delete (data as Record<string, unknown>).notify_webhook_url
    const wrapper = await mountDetail(data)
    expect(wrapper.text()).toContain('pw-123456')
    expect(wrapper.text()).toContain(i18n.global.t('bots.detail.envVarsFull'))
    // 脱敏那三块后端没下发，不能凭空渲染出空标题。
    expect(wrapper.text()).not.toContain(i18n.global.t('bots.detail.systemPrompt'))
    wrapper.unmount()
  })

  it('auto-opens the switch dialog from ?action=switch, drops the query and applies the result', async () => {
    const wrapper = await mountDetail(bot(), '/bots/b1?action=switch')
    const dialog = wrapper.findComponent(SwitchRelayDialog)
    expect(dialog.exists()).toBe(true)
    // query 留着的话，刷新页面会再弹一次。
    expect(router.currentRoute.value.fullPath).toBe('/bots/b1')
    dialog.vm.$emit('switched', {
      old_relay_id: 'r1', new_relay_id: 'r2',
      old_model: 'vllm/claude-sonnet-4-6', new_model: 'codex/gpt-5.5',
      bot: bot({ relay_server_id: 'r2', relay_name: 'codex01', model: 'codex/gpt-5.5', backend: 'codex', version: 2 }),
    })
    await flushPromises()
    expect(wrapper.text()).toContain('codex01')
    expect(wrapper.text()).toContain('codex/gpt-5.5')
    wrapper.unmount()
  })

  // 页签记在地址的 ?tab= 里：刷新、把链接发给同事，都落在同一个页签。
  it('opens the tab named in ?tab=', async () => {
    const wrapper = await mountDetail(bot(), '/bots/b1?tab=collaboration')
    expect(wrapper.find('.el-tabs__item.is-active').attributes('id')).toBe('tab-collaboration')
    // 这个页签是懒加载的：真的落在它上面，里面的内容才会渲染出来。
    expect(wrapper.text()).toContain(i18n.global.t('collaboration.platform'))
    wrapper.unmount()
  })

  it('writes the open tab into the address without adding history entries', async () => {
    const wrapper = await mountDetail(bot())
    // 先攒出「上一页」：从列表点进详情。
    await router.push('/bots')
    await router.push('/bots/b1')
    await wrapper.get('#tab-configuration').trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.fullPath).toBe('/bots/b1?tab=configuration')
    expect(wrapper.find('.el-tabs__item.is-active').attributes('id')).toBe('tab-configuration')
    await wrapper.get('#tab-collaboration').trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.fullPath).toBe('/bots/b1?tab=collaboration')
    // 默认页签不写进地址。
    await wrapper.get('#tab-overview').trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.fullPath).toBe('/bots/b1')
    // 切了三次页签，后退一步就回到列表，而不是回到上一个页签。
    router.back()
    await flushPromises()
    expect(router.currentRoute.value.fullPath).toBe('/bots')
    wrapper.unmount()
  })

  it('falls back to the first tab when ?tab= is unknown or not shown for this bot', async () => {
    let wrapper = await mountDetail(bot(), '/bots/b1?tab=nope')
    expect(wrapper.find('.el-tabs__item.is-active').attributes('id')).toBe('tab-overview')
    wrapper.unmount()
    // 企微员工没有「飞书应用」页签。
    wrapper = await mountDetail(bot(), '/bots/b1?tab=feishu-app')
    expect(wrapper.find('#tab-feishu-app').exists()).toBe(false)
    expect(wrapper.find('.el-tabs__item.is-active').attributes('id')).toBe('tab-overview')
    wrapper.unmount()
  })

  it('keeps ?tab= when ?action=switch is dropped', async () => {
    const wrapper = await mountDetail(bot(), '/bots/b1?tab=configuration&action=switch')
    expect(wrapper.findComponent(SwitchRelayDialog).exists()).toBe(true)
    expect(router.currentRoute.value.fullPath).toBe('/bots/b1?tab=configuration')
    expect(wrapper.find('.el-tabs__item.is-active').attributes('id')).toBe('tab-configuration')
    wrapper.unmount()
  })

  it('replaces the allowed-user set from the picker', async () => {
    vi.mocked(bots.setAllowedUsers).mockResolvedValue([{ user_id: 'u9', login_name: 'wang', display_name: '王九' }])
    const wrapper = await mountDetail(bot())
    await openAccessTab(wrapper)
    wrapper.findComponent(BotAllowedUsersPanel).findComponent(UserPicker).vm.$emit('update:modelValue', ['u9'])
    await flushPromises()
    document.querySelector<HTMLButtonElement>('[data-test="save-allowed"]')!.click()
    await flushPromises()
    expect(bots.setAllowedUsers).toHaveBeenCalledWith('b1', ['u9'])
    wrapper.unmount()
  })

  it('names the employee in the delete confirmation and deletes only after it is confirmed', async () => {
    const confirm = vi.spyOn(ElMessageBox, 'confirm').mockRejectedValueOnce('cancel')
    const wrapper = await mountDetail(bot())
    await wrapper.get('[data-test="delete-bot"]').trigger('click')
    await flushPromises()
    expect(String(confirm.mock.calls[0][0])).toContain('「销售助手」')
    expect(bots.remove).not.toHaveBeenCalled()
    confirm.mockResolvedValueOnce('confirm' as never)
    await wrapper.get('[data-test="delete-bot"]').trigger('click')
    await flushPromises()
    expect(bots.remove).toHaveBeenCalledWith('b1')
    expect(router.currentRoute.value.name).toBe('bots')
    confirm.mockRestore()
    wrapper.unmount()
  })

  it('asks before disabling the employee, naming it, and sends nothing when cancelled', async () => {
    vi.mocked(bots.toggle).mockReset()
    vi.mocked(bots.toggle).mockResolvedValue(bot({ enabled: false }) as never)
    const confirm = vi.spyOn(ElMessageBox, 'confirm').mockRejectedValueOnce('cancel')
    const wrapper = await mountDetail(bot({ enabled: true }))
    await wrapper.get('[data-test="toggle-bot"]').trigger('click')
    await flushPromises()
    expect(confirm).toHaveBeenCalledTimes(1)
    expect(String(confirm.mock.calls[0][0])).toContain('「销售助手」')
    expect(bots.toggle).not.toHaveBeenCalled()
    expect(wrapper.get('[data-test="toggle-bot"]').classes()).toContain('is-checked')
    confirm.mockResolvedValueOnce('confirm' as never)
    await wrapper.get('[data-test="toggle-bot"]').trigger('click')
    await flushPromises()
    expect(confirm).toHaveBeenCalledTimes(2)
    expect(bots.toggle).toHaveBeenCalledTimes(1)
    expect(bots.toggle).toHaveBeenCalledWith('b1')
    expect(wrapper.get('[data-test="toggle-bot"]').classes()).not.toContain('is-checked')
    confirm.mockRestore()
    wrapper.unmount()
  })

  it('enables a disabled employee right away without asking', async () => {
    vi.mocked(bots.toggle).mockReset()
    vi.mocked(bots.toggle).mockResolvedValue(bot({ enabled: true }) as never)
    const confirm = vi.spyOn(ElMessageBox, 'confirm').mockRejectedValue('cancel')
    const wrapper = await mountDetail(bot({ enabled: false }))
    await wrapper.get('[data-test="toggle-bot"]').trigger('click')
    await flushPromises()
    expect(confirm).not.toHaveBeenCalled()
    expect(bots.toggle).toHaveBeenCalledWith('b1')
    confirm.mockRestore()
    wrapper.unmount()
  })

  it('flips the switch only once however often it is clicked while the request is pending', async () => {
    let finish!: (value: never) => void
    vi.mocked(bots.toggle).mockReset().mockImplementationOnce(() => new Promise((resolve) => { finish = resolve }))
    const wrapper = await mountDetail(bot({ enabled: false }))
    const control = () => wrapper.get('[data-test="toggle-bot"]')
    void control().trigger('click')
    void control().trigger('click')
    await flushPromises()
    await control().trigger('click')
    await flushPromises()
    expect(bots.toggle).toHaveBeenCalledTimes(1)
    expect(control().classes()).toContain('is-disabled')
    finish(bot({ enabled: true }) as never)
    await flushPromises()
    expect(control().classes()).toContain('is-checked')
    expect(control().classes()).not.toContain('is-disabled')
    wrapper.unmount()
  })
})
