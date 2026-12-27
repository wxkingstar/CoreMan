import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import ElementPlus, { ElMessage, ElMessageBox } from 'element-plus'
import { createPinia, setActivePinia } from 'pinia'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type { Component } from 'vue'

vi.mock('@/api/admin', () => ({
  bots: { approvers: vi.fn(), setApprovers: vi.fn(), members: vi.fn(), addMember: vi.fn(), removeMember: vi.fn(), patch: vi.fn(), get: vi.fn(), validate: vi.fn() },
  users: { list: vi.fn(), get: vi.fn() },
  departments: { tree: vi.fn() },
  relays: { list: vi.fn(), models: vi.fn() }, catalog: { list: vi.fn() }, settings: { defaults: vi.fn() }, teams: { list: vi.fn() },
}))
vi.mock('@/api/cron', () => ({ cron: { notificationChats: vi.fn(), create: vi.fn(), update: vi.fn(), runs: vi.fn() } }))
vi.mock('@/api/workspace', () => ({ workspaceFleet: { usage: vi.fn(), copies: vi.fn(), confirm: vi.fn(), drop: vi.fn() } }))
vi.mock('@/api/feishuApps', () => ({
  feishuApps: {
    overview: vi.fn(), updateBase: vi.fn(), uploadAvatar: vi.fn(), updateBot: vi.fn(), updateVisibility: vi.fn(), visibility: vi.fn(),
    applyScopes: vi.fn(), createCommand: vi.fn(), addDefaultCommands: vi.fn(), observePermission: vi.fn(),
  },
}))

import { bots, catalog, departments, relays, settings, teams, users } from '@/api/admin'
import { cron } from '@/api/cron'
import { feishuApps, type FeishuAppOverview, type FeishuVisibility } from '@/api/feishuApps'
import type { BotOut } from '@/api/types'
import { workspaceFleet } from '@/api/workspace'
import BotApproversPanel from '@/components/bot/BotApproversPanel.vue'
import BotMembersPanel from '@/components/bot/BotMembersPanel.vue'
import CronEditorDialog from '@/components/cron/CronEditorDialog.vue'
import CronHistoryDrawer from '@/components/cron/CronHistoryDrawer.vue'
import FeishuAppPanel from '@/components/feishuApp/FeishuAppPanel.vue'
import FeishuAppVisibility from '@/components/feishuApp/FeishuAppVisibility.vue'
import UserPicker from '@/components/UserPicker.vue'
import WorkspaceUsageDialog from '@/components/WorkspaceUsageDialog.vue'
import { i18n } from '@/i18n'
import BotForm from '@/views/BotForm.vue'
import { button, expectSentOnce, hold, press } from './helpers/repeatedSubmit'

let wrapper: VueWrapper
let confirm: ReturnType<typeof vi.spyOn>
async function render(component: Component, props: Record<string, unknown> = {}) {
  wrapper = mount(component, { props, global: { plugins: [ElementPlus, i18n] }, attachTo: document.body })
  await flushPromises()
}
async function pickUsers(...ids: string[]) {
  wrapper.findComponent(UserPicker).vm.$emit('update:modelValue', ids)
  await flushPromises()
}

beforeEach(() => {
  vi.restoreAllMocks()
  setActivePinia(createPinia())
  for (const group of [bots, users, departments, relays, catalog, settings, teams, cron, workspaceFleet, feishuApps]) {
    for (const api of Object.values(group)) vi.mocked(api as () => unknown).mockReset()
  }
  vi.mocked(users.list).mockResolvedValue({ items: [], total: 0, page: 1, per_page: 20 })
  vi.mocked(departments.tree).mockResolvedValue([])
  confirm = vi.spyOn(ElMessageBox, 'confirm').mockResolvedValue('confirm' as never)
  for (const kind of ['success', 'error', 'info'] as const) vi.spyOn(ElMessage, kind).mockReturnValue({ close: () => {} })
})
afterEach(() => { wrapper.unmount(); document.body.innerHTML = '' })

describe('old copies of a working directory', () => {
  const copy = (id: string) => ({
    id, bot_id: 'b1', bot_key: 'demo-bot', bot_name: 'Demo', relay_server_id: 'r1', relay_name: 'node-1', working_dir: `/home/ai/${id}`,
    stage: 'found', source: 'node', left_at: null, size_bytes: 1, next_step: null, next_at: null, error_code: null,
  })

  it.each([
    { action: 'copy-confirm', other: 'copy-drop', api: 'confirm' },
    { action: 'copy-drop', other: 'copy-confirm', api: 'drop' },
  ] as const)('handles a copy once and locks the row buttons until the list is refreshed ($action)', async ({ action, other, api }) => {
    vi.mocked(workspaceFleet.usage).mockResolvedValue({ items: [] } as never)
    vi.mocked(workspaceFleet.copies).mockResolvedValue({ enabled: true, slim_after_days: 7, remove_after_days: 30, items: [copy('a')] } as never)
    await render(WorkspaceUsageDialog, { visible: true })
    const locked = () => [button(action).disabled, button(other).disabled]
    const { call, fail } = hold(workspaceFleet[api])
    await press(button(action))
    await press(button(action))
    await press(button(other))
    expect(confirm).toHaveBeenCalledTimes(1)
    expect(call.mock.calls).toEqual([['a']])
    expect(locked()).toEqual([true, true])
    await fail()
    expect(locked()).toEqual([false, false])

    // 做完了但名单还没刷新，这一行还在：不能对着它再做一遍。
    const { release } = hold(workspaceFleet[api])
    const list = hold(workspaceFleet.copies)
    await press(button(action))
    await release()
    expect(locked()).toEqual([true, true])
    await list.release({ enabled: true, slim_after_days: 7, remove_after_days: 30, items: [] })
    expect(button(action)).toBeNull()
    expect(call).toHaveBeenCalledTimes(2)
  })
})

describe('people allowed on an employee', () => {
  const perms = { can_edit: true, can_manage_members: true }
  const member = (id: string) => ({ user_id: id, display_name: id, login_name: id, added_by: null, added_at: '2026-12-01T00:00:00Z' })

  it('saves the approvers once', async () => {
    vi.mocked(bots.approvers).mockResolvedValue([])
    await render(BotApproversPanel, { botId: 'b1', perms })
    await pickUsers('u9')
    await expectSentOnce(() => button('save-approvers'), bots.setApprovers, [{ user_id: 'u9', login_name: 'u9', display_name: 'u9' }])
  })

  // 移除期间整个面板都不能再动：再移一个或加人都要等名单刷新。
  it('removes a collaborator once and holds the other changes meanwhile', async () => {
    vi.mocked(bots.members).mockResolvedValue([member('u1'), member('u2')])
    await render(BotMembersPanel, { botId: 'b1', createdBy: 'me', perms })
    await pickUsers('u3')
    const { call, fail } = hold(bots.removeMember)
    await press(button('remove-member-u1'))
    await press(button('remove-member-u1'))
    await press(button('remove-member-u2'))
    await press(button('add-member'))
    expect(call.mock.calls).toEqual([['b1', 'u1']])
    expect(bots.addMember).not.toHaveBeenCalled()
    await fail()
    expect(wrapper.emitted('changed')).toBeUndefined()

    // 移完了但名单还没刷新，这个人还列着：不能再移一次。
    const { release } = hold(bots.removeMember)
    const list = hold(bots.members)
    await press(button('remove-member-u1'))
    await release()
    await press(button('remove-member-u1'))
    expect(call.mock.calls).toEqual([['b1', 'u1'], ['b1', 'u1']])
    await list.release([member('u2')])
    expect(button('remove-member-u1')).toBeNull()
    expect(button('remove-member-u2').classList).not.toContain('is-loading')
    expect(wrapper.emitted('changed')).toHaveLength(1)
  })

  it('adds the picked collaborators once and waits for the refreshed list', async () => {
    vi.mocked(bots.members).mockResolvedValue([])
    await render(BotMembersPanel, { botId: 'b1', createdBy: 'me', perms })
    await pickUsers('u3')
    const { call, release } = hold(bots.addMember)
    const list = hold(bots.members)
    await press(button('add-member'))
    await press(button('add-member'))
    expect(call.mock.calls).toEqual([['b1', 'u3']])
    expect(button('add-member').classList).toContain('is-loading')
    await release()
    // 名单还没刷新，刚加的人还能被选中：不能再加一次。
    await pickUsers('u3')
    await press(button('add-member'))
    expect(call).toHaveBeenCalledTimes(1)
    await list.release([member('u3')])
    expect(button('add-member').classList).not.toContain('is-loading')
    expect(button('remove-member-u3')).not.toBeNull()
  })
})

it('asks the Feishu administrator for the observing permission once', async () => {
  vi.mocked(relays.list).mockResolvedValue({ items: [], total: 0, page: 1, per_page: 200 })
  vi.mocked(relays.models).mockResolvedValue({ provider: 'claude', mode: 'inherit', models: [], default: null } as never)
  vi.mocked(catalog.list).mockResolvedValue([])
  vi.mocked(teams.list).mockResolvedValue([])
  vi.mocked(settings.defaults).mockResolvedValue({ default_model: null, default_verbosity_level: 2, default_effort_level: 'high' } as never)
  vi.mocked(feishuApps.observePermission).mockResolvedValue({ status: 'pending' })
  const bot = {
    id: 'b1', bot_key: 'demo_bot', platform: 'feishu', name: '示例员工', description: '', enabled: true, backend: 'claude', working_dir: '/home/ai/demo_bot',
    workspace_state: 'ready', verbosity_level: 1, sse_timeout_seconds: 3600, rich_cards: true, group_observe: 'off', group_observe_scope: '', group_role: 'member',
    auto_switch: 'on', group_observe_ready: true, version: 1, system_prompt: '', credentials: { app_id: 'cli_1', app_secret: '••••••••' }, env_vars: {},
    permissions: { role: 'creator', can_edit: true, can_switch_relay: true },
  } as unknown as BotOut
  await render(BotForm, { mode: 'edit', bot })
  await expectSentOnce(() => button('observe-request'), feishuApps.applyScopes)
})

describe('scheduled jobs', () => {
  // 任务没有唯一约束：多发一次就多出一条到点照样执行的任务。
  it('creates a job once however the form is submitted meanwhile', async () => {
    vi.mocked(cron.notificationChats).mockResolvedValue([])
    await render(CronEditorDialog, { botOptions: [{ id: 'b1', name: '员工', platform: 'feishu' }] })
    await (wrapper.vm as unknown as { open: () => Promise<void> }).open()
    await flushPromises()
    await wrapper.get('input[maxlength="100"]').setValue('日报')
    wrapper.findComponent({ name: 'ElSelect' }).vm.$emit('update:modelValue', 'b1')
    for (const area of wrapper.findAll('textarea')) await area.setValue('写日报')
    await flushPromises()
    const { call, release } = hold(cron.create)
    await press(button('save-cron'))
    expect(call).toHaveBeenCalledTimes(1)
    await press(button('save-cron'))
    // 表单自己的提交不经过按钮。
    await wrapper.get('form.cron-form').trigger('submit')
    await flushPromises()
    expect(call).toHaveBeenCalledTimes(1)
    expect(button('save-cron').classList).toContain('is-loading')
    await release()
    expect(wrapper.emitted('saved')).toHaveLength(1)
  })

  // 一次性任务保存前要先查收件人再弹确认：查的时候再点，不能弹两次、存两次。
  it('asks once about a one-time job while the recipients are being looked up', async () => {
    const row = {
      id: 'j1', version: 3, schedule_kind: 'once', run_at: '2026-12-01T01:00:00Z', bot_id: 'b1', name: '日报', cron_expression: '', timezone: 'UTC', prompt: '写日报',
      system_prompt: null, precheck_script: null, precheck_timeout_seconds: 30, enabled: true, expires_at: null, target_users: [], target_chats: [], notify_emails: [],
      notify_webhook: false, notify_webhook_url: null, created_by: 'u1',
    }
    vi.mocked(cron.notificationChats).mockResolvedValue([])
    await render(CronEditorDialog, { botOptions: [{ id: 'b1', name: '员工', platform: 'feishu' }] })
    await (wrapper.vm as unknown as { open: (job: unknown) => Promise<void> }).open(row)
    await flushPromises()
    const { call, release } = hold(users.get)
    await press(button('save-cron'))
    await press(button('save-cron'))
    await wrapper.get('form.cron-form').trigger('submit')
    expect(call.mock.calls).toEqual([['u1']])
    await release({ id: 'u1', display_name: '张三' })
    expect(confirm).toHaveBeenCalledTimes(1)
    expect(vi.mocked(cron.update).mock.calls.map(([id, , version]) => [id, version])).toEqual([['j1', 3]])
  })

  it('covers the run history while it is loading and lists each run once after repeated refreshes', async () => {
    const run = { id: 1, task_id: 1, status: 'success', prompt: '写日报', reply: '好', error_message: null, precheck_meta: null, delivery: {}, deliveries: [], started_at: '2026-12-01T01:00:00Z', finished_at: null, trigger_kind: 'scheduled', input_tokens: null, output_tokens: null }
    vi.mocked(cron.runs).mockResolvedValue({ items: [run], total: 1 } as never)
    await render(CronHistoryDrawer)
    const first = hold(cron.runs)
    ;(wrapper.vm as unknown as { open: (row: unknown) => void }).open({ id: 'j1', name: '日报' })
    await flushPromises()
    const drawer = document.querySelector<HTMLElement>('.el-drawer')!
    expect(drawer.querySelector('.el-loading-mask')).not.toBeNull()
    const refresh = Array.from(drawer.querySelectorAll('button')).find((b) => b.textContent!.trim() === i18n.global.t('common.refresh'))!
    // 读不出来也要撤掉遮罩，否则挡着刷新。
    await first.fail()
    await vi.waitFor(() => expect(drawer.querySelector('.el-loading-mask')).toBeNull(), { timeout: 5000 })
    expect(ElMessage.error).toHaveBeenCalledTimes(1)
    refresh.click()
    refresh.click()
    await flushPromises()
    expect(vi.mocked(cron.runs).mock.calls.every(([id, page]) => id === 'j1' && page === 1)).toBe(true)
    expect(drawer.querySelectorAll('.el-table__body-wrapper tbody tr.el-table__row')).toHaveLength(1)
  })
})

describe('the Feishu app behind an employee', () => {
  const overview = {
    app_id: 'cli_1',
    app: { app_id: 'cli_1', name: '销售助手', description: '卖货', avatar_url: null, status: 1, create_source: null, primary_language: 'zh_cn', help_use: null, online_version_id: null, under_review: false },
    scopes: [], missing_scopes: { tenant: [], user: [] }, pending_grants: ['im:chat:readonly'],
    personal_levels: { messages_readonly: true, all_except_send: true, all: true, no_messages: true }, personal_connections: 0,
    versions: { online: null, under_review: null }, slash_commands: [],
    errors: { app: null, grants: null, versions: null, slash_commands: null }, origin: { one_click: false },
    employee: { name: '销售助手', description: '负责销售问答' }, next_version: '1.0.0', console_url: 'https://example.com/app/cli_1',
  } as unknown as FeishuAppOverview
  const visible = (over: object = {}) => ({
    permission: 'granted', platform_app: '飞书登录', via: 'platform', visible_to_all: false,
    users: [{ feishu_id: 'fs_1', id: 'u1', display_name: '张三', login_name: 'zhangsan' }],
    departments: [{ feishu_id: 'D1', id: 'd1', name: '销售部', path: '/D1' }],
    groups: [], invisible: { users: [], departments: [], groups: [] }, ...over,
  }) as unknown as FeishuVisibility

  describe('app settings', () => {
    beforeEach(async () => {
      vi.mocked(feishuApps.overview).mockResolvedValue(overview)
      vi.mocked(feishuApps.visibility).mockResolvedValue({ permission: 'missing', platform_app: null, via: null })
      await render(FeishuAppPanel, { botId: 'b1' })
    })

    it.each([
      { name: 'bot-save', api: 'updateBot' },
      { name: 'profile-save', api: 'updateBase' },
      { name: 'apply-scopes', api: 'applyScopes' },
      { name: 'command-defaults', api: 'addDefaultCommands' },
    ] as const)('sends $name once', async ({ name, api }) => {
      await expectSentOnce(() => button(name), feishuApps[api], { created: [] })
    })

    it('creates a slash command once', async () => {
      await press(button('command-add'))
      for (const [name, value] of [['command-name', 'daily'], ['command-description', '生成日报']]) {
        const input = button(name!) as unknown as HTMLInputElement
        input.value = value!
        input.dispatchEvent(new Event('input'))
      }
      await flushPromises()
      await expectSentOnce(() => button('command-save'), feishuApps.createCommand, { command_id: '1' })
    })

    it('shows that the avatar is being uploaded and does not open the file box again', async () => {
      const input = button('avatar-input') as unknown as HTMLInputElement
      const picker = vi.spyOn(input, 'click')
      const upload = input.parentElement!.querySelector<HTMLButtonElement>('button')!
      Object.defineProperty(input, 'files', { configurable: true, value: [new File(['x'], 'a.png', { type: 'image/png' })] })
      const { call, release } = hold(feishuApps.uploadAvatar)
      input.dispatchEvent(new Event('change'))
      await flushPromises()
      await press(upload)
      expect(picker).not.toHaveBeenCalled()
      expect(call).toHaveBeenCalledTimes(1)
      await release()
      await press(upload)
      expect(picker).toHaveBeenCalledTimes(1)
    })
  })

  describe('who can use it', () => {
    beforeEach(async () => {
      vi.mocked(feishuApps.visibility).mockResolvedValue(visible())
      await render(FeishuAppVisibility, { botId: 'b1' })
    })
    const closers = () => wrapper.findAll('[data-test="visibility-user"] .el-tag__close, [data-test="visibility-dept"] .el-tag__close')

    it('opens it to everyone once', async () => {
      await expectSentOnce(() => button('visibility-open-all'), feishuApps.updateVisibility, visible())
      expect(confirm).toHaveBeenCalledTimes(2)
    })

    it('adds the picked people once', async () => {
      await pickUsers('u2')
      await expectSentOnce(() => button('visibility-add'), feishuApps.updateVisibility, visible())
    })

    // 每次返回的是整份名单：上一次没回来就再移一个，页面会拿旧名单盖掉新的。
    it('takes away the remove marks while a removal is on its way', async () => {
      expect(closers()).toHaveLength(2)
      const { call, release } = hold(feishuApps.updateVisibility)
      await closers()[0]!.trigger('click')
      await flushPromises()
      expect(closers()).toHaveLength(0)
      await press(button('visibility-open-all'))
      expect(call.mock.calls).toEqual([['b1', { remove_user_ids: ['u1'] }]])
      await release(visible({ users: [] }))
      expect(closers()).toHaveLength(1)
    })
  })
})
