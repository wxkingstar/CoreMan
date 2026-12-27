import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import ElementPlus, { ElMessage } from 'element-plus'
import { createPinia, setActivePinia } from 'pinia'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { ApiError } from '@/api/client'
import type { BotOut } from '@/api/types'

vi.mock('@/api/feishuApps', () => ({ feishuApps: { observePermission: vi.fn(), applyScopes: vi.fn() } }))
vi.mock('@/api/admin', () => ({
  bots: { patch: vi.fn(), get: vi.fn(), validate: vi.fn() },
  relays: { list: vi.fn().mockResolvedValue({ items: [], total: 0, page: 1, per_page: 200 }), models: vi.fn().mockResolvedValue({ provider: 'claude', mode: 'inherit', models: [], default: null }) },
  catalog: { list: vi.fn().mockResolvedValue([]) },
  settings: { defaults: vi.fn().mockResolvedValue({ default_model: null, default_verbosity_level: 2, default_effort_level: 'high' }) },
  teams: { list: vi.fn().mockResolvedValue([]) },
}))
import { feishuApps } from '@/api/feishuApps'
import { i18n } from '@/i18n'
import BotForm from '@/views/BotForm.vue'

const api = vi.mocked(feishuApps)
const t = i18n.global.t
const bot = {
  id: 'b1', bot_key: 'demo_bot', platform: 'feishu', name: '示例员工', description: '', avatar_url: null, enabled: true, team_id: null, team_name: null,
  created_by: 'me', created_by_name: 'U', relay_server_id: null, relay_name: null, model: null, backend: 'claude', working_dir: '/home/ai/demo_bot',
  workspace_state: 'ready', workspace_error: null, verbosity_level: 1, effort_level: null, sse_timeout_seconds: 3600, welcome_message: null, rich_cards: true, dev_mode: false,
  notify_webhook_url: null, group_observe: 'off', group_observe_scope: '', group_role: 'member', unprompted_system_tokens: false, auto_switch: 'on', group_observe_ready: true,
  member_count: 0, allowed_user_count: 0, version: 1, created_at: '', updated_at: '', system_prompt: '', credentials: { app_id: 'cli_1', app_secret: '••••••••' }, env_vars: {},
  permissions: { role: 'creator', can_view_sensitive: true, can_view_env_full: false, can_edit: true, can_switch_relay: true, can_toggle: true, can_delete: true, can_manage_members: true, can_reassign_team: true },
} as unknown as BotOut

let wrapper: VueWrapper
async function open(data: BotOut = bot) {
  wrapper = mount(BotForm, { props: { mode: 'edit', bot: data }, global: { plugins: [ElementPlus, i18n] }, attachTo: document.body })
  await flushPromises()
}
const notice = () => wrapper.get('[data-test="observe-permission"]').text()
/** 关闭 / 旁听 / 开启三档里哪些不能选。 */
const locked = () => wrapper.get('[data-test="group-observe"]').findAll<HTMLInputElement>('input[type="radio"]').map((r) => r.element.disabled)
const click = async (name: string) => { await wrapper.get(`[data-test="${name}"]`).trigger('click'); await flushPromises() }
const messages = () => Array.from(document.querySelectorAll('.el-message')).map((m) => m.textContent)

describe('BotForm group observing while the permission is under review', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    api.observePermission.mockReset().mockResolvedValue({ status: 'pending' })
    api.applyScopes.mockReset().mockResolvedValue({ ok: true })
  })
  afterEach(() => {
    wrapper.unmount()
    ElMessage.closeAll()
    document.body.innerHTML = ''
  })

  it('submits the request to the administrator from the pending notice', async () => {
    await open()
    expect(notice()).toContain(t('groupObserve.permission.pending'))
    expect(locked()).toEqual([false, true, true])
    expect(api.applyScopes).not.toHaveBeenCalled()
    await click('observe-request')
    expect(api.applyScopes).toHaveBeenCalledWith('b1')
    expect(messages()).toEqual([t('feishuApp.applied')])
    expect(wrapper.get('[data-test="observe-request"]').classes()).not.toContain('is-loading')
  })

  it('reports a rejected request instead of claiming it was submitted', async () => {
    api.applyScopes.mockRejectedValueOnce(new ApiError(502, 502, '飞书接口暂不可用'))
    await open()
    await click('observe-request')
    expect(messages()).toEqual(['飞书接口暂不可用'])
    // 失败后可以再点一次。
    expect(wrapper.get('[data-test="observe-request"]').classes()).not.toContain('is-loading')
    await click('observe-request')
    expect(api.applyScopes).toHaveBeenCalledTimes(2)
  })

  it('unlocks observing once a recheck finds the permission approved', async () => {
    await open()
    await click('observe-recheck')
    expect(api.observePermission).toHaveBeenCalledTimes(2)
    expect(locked()).toEqual([false, true, true])
    api.observePermission.mockResolvedValue({ status: 'granted' })
    await click('observe-recheck')
    expect(notice()).toBe(t('groupObserve.permission.granted'))
    expect(locked()).toEqual([false, false, false])
  })

  it('shows why the permission could not be checked and keeps observing locked', async () => {
    api.observePermission.mockRejectedValue(new ApiError(502, 502, '飞书接口暂不可用'))
    await open()
    expect(notice()).toBe(t('groupObserve.permission.failed', { error: '飞书接口暂不可用' }))
    expect(locked()).toEqual([false, true, true])
  })

  it('shows why a recheck failed in place of the pending notice', async () => {
    await open()
    api.observePermission.mockRejectedValueOnce(new ApiError(502, 502, '飞书接口暂不可用'))
    await click('observe-recheck')
    expect(notice()).toBe(t('groupObserve.permission.failed', { error: '飞书接口暂不可用' }))
    expect(wrapper.find('[data-test="observe-request"]').exists()).toBe(false)
  })

  it('only warns, without locking the choices, when observing is already on', async () => {
    await open({ ...bot, group_observe: 'on' })
    expect(notice()).toContain(t('groupObserve.permission.pending'))
    expect(locked()).toEqual([false, false, false])
  })
})
