/* eslint-disable vue/one-component-per-file -- 每条用例各有一个小页面 */
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { createPinia, setActivePinia } from 'pinia'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { defineComponent, ref, type Component } from 'vue'
import { createMemoryHistory, createRouter, type Router } from 'vue-router'

const { saved, employee } = vi.hoisted(() => ({
  employee: {
    id: 'b1', bot_key: 'demo_bot', platform: 'wecom', name: '示例员工', description: '', avatar_url: null, enabled: true, team_id: null, team_name: null,
    created_by: 'me', created_by_name: 'Demo', relay_server_id: null, relay_name: null, relay_url: null, model: 'demo-model', backend: 'claude',
    working_dir: '/data/demo_bot', verbosity_level: 1, effort_level: null, sse_timeout_seconds: 3600, welcome_message: null, rich_cards: true, dev_mode: false,
    notify_webhook_url: null, member_count: 0, allowed_user_count: 0, version: 1, created_at: '2026-09-10T00:00:00Z', updated_at: '2026-09-10T00:00:00Z',
    system_prompt: '', credentials: {}, env_vars: {},
    permissions: { role: 'creator', can_view_sensitive: true, can_view_env_full: false, can_edit: true, can_switch_relay: true, can_toggle: true, can_delete: true, can_manage_members: true, can_reassign_team: false },
  },
  saved: {
    bootstrap_admin_enabled: true, feishu_login_enabled: true, wecom_login_enabled: true, default_model: null, default_verbosity_level: 4,
    default_effort_level: null, session_ttl_hours: 72, jwt_issuer: 'demo', max_concurrent_tasks: 30, fast_lane_slots: 2, card_icon_url: '',
    wecom_qr_provisioning_enabled: true, group_observe_threshold: 0.3, group_observe_quiet_seconds: 15, group_observe_max_wait_seconds: 60,
    group_observe_bot_streak_limit: 3, busy_confirm_minutes: 10, auto_switch_mode: 'observe', work_task_tier_mode: 'observe', work_task_notifier_bot_id: '',
    prompt_org_context: '', prompt_security_policy: '', prompt_codex_contract: '', prompt_runtime_mode: '', prompt_cron_mode: '',
    prompt_runtime_tail: '', prompt_verbosity_1: '', prompt_verbosity_2: '', prompt_verbosity_3: '',
  },
}))
vi.mock('@/api/cron', () => ({ cron: { notificationChats: vi.fn().mockResolvedValue([]), create: vi.fn(), update: vi.fn(), precheck: vi.fn() } }))
vi.mock('@/api/admin', () => ({
  bots: {
    list: vi.fn().mockResolvedValue({ items: [], total: 0 }), usedModels: vi.fn().mockResolvedValue([]), create: vi.fn(), validate: vi.fn(), patch: vi.fn(),
    get: vi.fn().mockResolvedValue(employee), members: vi.fn().mockResolvedValue([]), allowedUsers: vi.fn().mockResolvedValue([]), approvers: vi.fn().mockResolvedValue([]),
  },
  relays: { list: vi.fn().mockResolvedValue({ items: [], total: 0, page: 1, per_page: 200 }), models: vi.fn() },
  catalog: { list: vi.fn().mockResolvedValue([]) },
  settings: {
    defaults: vi.fn().mockResolvedValue({ default_model: 'demo-model', default_verbosity_level: 2, default_effort_level: null }),
    get: vi.fn().mockResolvedValue({ ...saved }),
    update: vi.fn().mockImplementation(async (body: Record<string, unknown>) => ({ ...saved, ...body })),
  },
  teams: { list: vi.fn().mockResolvedValue([]) },
  users: { get: vi.fn() },
}))
vi.mock('@/components/AlertSettings.vue', () => ({ default: { template: '<div />' } }))
vi.mock('@/components/NotificationSettings.vue', () => ({ default: { template: '<div />' } }))
vi.mock('@/components/AssistantPlatformSettings.vue', () => ({ default: { template: '<div />' } }))

import { settings } from '@/api/admin'
import CronEditorDialog from '@/components/cron/CronEditorDialog.vue'
import { useUnsavedChanges } from '@/composables/useUnsavedChanges'
import { i18n } from '@/i18n'
import { useAuthStore } from '@/stores/auth'
import BotDetailView from '@/views/BotDetailView.vue'
import BotForm from '@/views/BotForm.vue'
import BotsView from '@/views/BotsView.vue'
import SettingsView from '@/views/SettingsView.vue'

let wrapper: VueWrapper
let router: Router

const demoUser = { id: 'me', login_name: 'demo', display_name: 'Demo', role: 'platform_admin', locale: 'zh', email: null, avatar_url: null, source: 'sync' as const, team_id: null }

/** 把组件放在 /edit 页上打开；离开的目的地是 /other。 */
async function open(component: Component) {
  router = createRouter({
    history: createMemoryHistory(),
    routes: [{ path: '/edit', component }, { path: '/other', component: { template: '<p>other page</p>' } }],
  })
  await router.push('/edit')
  // 弹窗收起动画放完才通知页面「已关」：动画被替身换掉的话，页面会一直以为它开着。
  wrapper = mount({ template: '<router-view />' }, { global: { plugins: [ElementPlus, i18n, router], stubs: { transition: false } }, attachTo: document.body })
  await flushPromises()
}

// 默认只等一秒，慢机器上弹窗收起可能更久。
const within = { timeout: 10_000 }
const box = () => Array.from(document.querySelectorAll<HTMLElement>('.el-overlay.is-message-box')).find(el => el.style.display !== 'none')
/** 等确认框弹出来，再点「确定」或「取消」。 */
async function answer(choice: '确定' | '取消') {
  await vi.waitFor(() => expect(box()?.textContent ?? '').toContain('还有未保存的修改'), within)
  Array.from(box()!.querySelectorAll('button')).find(button => button.textContent?.trim() === choice)!.click()
  // 等它收起来，免得下一次点到还没消失的旧框。
  await vi.waitFor(() => expect(box()).toBeUndefined(), within)
  await flushPromises()
}
/** 关标签页或刷新：返回浏览器会不会拦下来问一句。 */
function closingTabIsHeld(): boolean {
  const event = new Event('beforeunload', { cancelable: true })
  window.dispatchEvent(event)
  return event.defaultPrevented
}

beforeEach(() => setActivePinia(createPinia()))
afterEach(() => {
  wrapper.unmount()
  document.body.innerHTML = ''
})

describe('leaving a page with a form', () => {
  const Editor = defineComponent({
    setup() {
      const text = ref('')
      useUnsavedChanges(() => text.value !== '')
      return { text }
    },
    template: '<input v-model="text">',
  })

  it('goes straight through when nothing was changed', async () => {
    await open(Editor)
    expect(closingTabIsHeld()).toBe(false)
    await router.push('/other')
    expect(wrapper.text()).toBe('other page')
    expect(box()).toBeUndefined()
  })

  it('stays with the content intact when the user decides to keep editing', async () => {
    await open(Editor)
    await wrapper.get('input').setValue('long prompt')
    const leaving = router.push('/other')
    await answer('取消')
    await leaving
    expect(router.currentRoute.value.path).toBe('/edit')
    expect(wrapper.get('input').element.value).toBe('long prompt')
  })

  it('leaves once the user confirms', async () => {
    await open(Editor)
    await wrapper.get('input').setValue('long prompt')
    const leaving = router.push('/other')
    await answer('确定')
    await leaving
    expect(wrapper.text()).toBe('other page')
  })

  it('holds the closing tab only while there are unsaved changes on this page', async () => {
    await open(Editor)
    await wrapper.get('input').setValue('long prompt')
    expect(closingTabIsHeld()).toBe(true)
    await wrapper.get('input').setValue('')
    expect(closingTabIsHeld()).toBe(false)
    await wrapper.get('input').setValue('long prompt')
    const leaving = router.push('/other')
    await answer('确定')
    await leaving
    expect(closingTabIsHeld()).toBe(false)
  })
})

describe('forms that ask first', () => {
  it('asks before cancelling an employee form that was edited', async () => {
    const onCancel = vi.fn()
    await open(defineComponent({ components: { BotForm }, setup: () => ({ onCancel }), template: '<BotForm mode="create" @cancel="onCancel" />' }))
    const cancel = wrapper.get('[data-test="cancel"]')
    await cancel.trigger('click')
    await flushPromises()
    expect(onCancel).toHaveBeenCalledTimes(1)

    await wrapper.get('[data-test="description"] textarea').setValue('写了很久的说明')
    await cancel.trigger('click')
    await answer('取消')
    expect(onCancel).toHaveBeenCalledTimes(1)
    await cancel.trigger('click')
    await answer('确定')
    expect(onCancel).toHaveBeenCalledTimes(2)
  })

  // 新建和编辑员工的弹窗各在一个页面上，右上角的叉不经过表单里的「取消」。
  it.each([
    { page: 'the employee list', view: BotsView, opener: '[data-test="create-bot"]' },
    { page: 'the employee page', view: BotDetailView, opener: '[data-test="edit-bot"]' },
  ])('asks before the employee dialog on $page is closed from its corner', async ({ view, opener }) => {
    useAuthStore().user = demoUser
    await open(view)
    await wrapper.get(opener).trigger('click')
    await flushPromises()
    const field = () => document.querySelector<HTMLTextAreaElement>('.employee-dialog [data-test="description"] textarea')
    const corner = () => document.querySelector<HTMLElement>('.employee-dialog .el-dialog__headerbtn')!
    await vi.waitFor(() => expect(field()).not.toBeNull(), within)
    field()!.value = '写了很久的说明'
    field()!.dispatchEvent(new Event('input'))
    await flushPromises()
    corner().click()
    await answer('取消')
    expect(field()?.value).toBe('写了很久的说明')
    corner().click()
    await answer('确定')
    await vi.waitFor(() => expect(field()).toBeNull(), within)
  })

  it('asks before closing a scheduled job editor that was edited', async () => {
    await open(defineComponent({ components: { CronEditorDialog }, template: '<CronEditorDialog ref="editor" :bot-options="[]" />' }))
    const editor = wrapper.getComponent(CronEditorDialog)
    const dialog = () => document.querySelector<HTMLElement>('.cron-editor-dialog')
    const shown = () => !!dialog() && dialog()!.closest<HTMLElement>('.el-overlay')!.style.display !== 'none'
    const button = (label: string) => Array.from(dialog()!.querySelectorAll('button')).find(el => el.textContent?.trim() === label)!
    await editor.vm.open()
    await vi.waitFor(() => expect(shown()).toBe(true), within)

    const name = dialog()!.querySelector<HTMLInputElement>('input[maxlength="100"]')!
    name.value = '每日提醒'
    name.dispatchEvent(new Event('input'))
    await flushPromises()
    button('取消').click()
    await answer('取消')
    expect(shown()).toBe(true)
    expect(name.value).toBe('每日提醒')
    // 右上角的叉走的是同一道确认。
    dialog()!.querySelector<HTMLElement>('.el-dialog__headerbtn')!.click()
    await answer('确定')
    await vi.waitFor(() => expect(shown()).toBe(false), within)
    // 已经放弃的内容不再拦人。
    expect(closingTabIsHeld()).toBe(false)
    await router.push('/other')
    expect(wrapper.text()).toBe('other page')
  })

  it('asks before leaving the settings page until the change is saved', async () => {
    // 会话时长只有平台管理员能改。
    useAuthStore().user = demoUser
    await open(SettingsView)
    expect(closingTabIsHeld()).toBe(false)
    const hours = wrapper.get('[data-test="session-ttl"] input')
    await hours.setValue('24')
    await hours.trigger('change')
    const leaving = router.push('/other')
    await answer('取消')
    await leaving
    expect(router.currentRoute.value.path).toBe('/edit')

    await wrapper.get('[data-test="save"]').trigger('click')
    await flushPromises()
    expect(settings.update).toHaveBeenCalledWith({ session_ttl_hours: 24 })
    await router.push('/other')
    expect(wrapper.text()).toBe('other page')
  })
})
