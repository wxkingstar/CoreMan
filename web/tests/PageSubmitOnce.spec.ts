import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import ElementPlus, { ElMessage } from 'element-plus'
import { createPinia, setActivePinia } from 'pinia'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type { Component } from 'vue'

vi.mock('qrcode', () => ({ default: { toDataURL: vi.fn().mockResolvedValue('data:image/png;base64,qr') } }))
vi.mock('@/api/admin', () => ({
  bots: { list: vi.fn(), create: vi.fn(), validate: vi.fn(), patch: vi.fn() },
  relays: { list: vi.fn(), models: vi.fn() },
  catalog: { list: vi.fn(), create: vi.fn() },
  settings: { defaults: vi.fn() },
  teams: { list: vi.fn().mockResolvedValue([]) },
  users: { list: vi.fn(), get: vi.fn() },
}))
vi.mock('@/api/feishuApps', () => ({ feishuApps: { startRegistration: vi.fn(), registration: vi.fn(), cancelRegistration: vi.fn() } }))
vi.mock('@/api/wecomBots', () => ({ wecomBots: { startProvision: vi.fn(), provision: vi.fn(), cancelProvision: vi.fn() } }))
vi.mock('@/api/infrastructure', () => ({
  credentials: {
    clients: vi.fn(), keys: vi.fn(), rotate: vi.fn(), rotateKey: vi.fn(),
    groupRoutes: vi.fn(), groupRouteOptions: vi.fn(), removeGroupRoute: vi.fn(),
  },
}))
vi.mock('@/api/cron', () => ({ cron: { list: vi.fn(), run: vi.fn() } }))
vi.mock('@/api/knowledge', () => ({
  knowledge: { overview: vi.fn(), save: vi.fn(), pages: vi.fn() },
}))

import { bots, catalog, relays, settings } from '@/api/admin'
import { cron } from '@/api/cron'
import { feishuApps } from '@/api/feishuApps'
import { credentials } from '@/api/infrastructure'
import { knowledge } from '@/api/knowledge'
import { wecomBots } from '@/api/wecomBots'
import { i18n } from '@/i18n'
import { useAuthStore } from '@/stores/auth'
import BotForm from '@/views/BotForm.vue'
import CatalogPanel from '@/views/CatalogPanel.vue'
import CredentialsView from '@/views/CredentialsView.vue'
import CronView from '@/views/CronView.vue'
import KnowledgeView from '@/views/KnowledgeView.vue'
import { at, click, closeConfirmBox, expectSentOnce, labelled, loading, type Submission } from './submitOnce'

const t = i18n.global.t
const MODEL = 'demo/model'
const page = (...items: unknown[]) => ({ items, total: items.length, page: 1, per_page: 50 }) as never
const bot = {
  id: 'b1', bot_key: 'demo_bot', platform: 'wecom', name: '示例助手', description: '', avatar_url: null, enabled: true, team_id: null, relay_server_id: 'r1',
  model: MODEL, backend: 'claude', working_dir: '/srv/demo_bot', workspace_state: 'ready', verbosity_level: 1, effort_level: null, sse_timeout_seconds: 3600,
  welcome_message: null, rich_cards: true, dev_mode: false, group_observe: 'off', group_observe_scope: '', group_role: 'member', unprompted_system_tokens: false,
  auto_switch: 'on', member_count: 0, allowed_user_count: 0, version: 1, created_at: '2026-01-05T00:00:00Z', updated_at: '2026-01-05T00:00:00Z',
  permissions: { role: 'creator', can_view_sensitive: true, can_edit: true, can_switch_relay: true, can_toggle: true, can_delete: true, can_manage_members: true },
}
const client = { app_key: 'demo-client', name: '工单系统', scopes: ['tasks'], bot_ids: ['b1'], silent_writes: [], task_creator_ids: [], enabled: true, version: 1, last_used_at: null, has_secret: true }
const job = { id: 'j1', bot_id: 'b1', name: '日报', cron_expression: '0 9 * * *', timezone: 'UTC', enabled: true, version: 3, can_edit: true, schedule_kind: 'cron', force_run_at: null, running_task_id: null }

let wrapper: VueWrapper
async function render(component: Component, props: Record<string, unknown> = {}) {
  wrapper = mount(component, { props, global: { plugins: [ElementPlus, i18n], directives: { loading } }, attachTo: document.body })
  await flushPromises()
}
/** 新建员工填好必填项，两个平台都走扫码创建。 */
async function newBot(platform: 'feishu' | 'wecom') {
  vi.mocked(settings.defaults).mockResolvedValue({ default_model: MODEL, default_verbosity_level: 2, default_effort_level: null, wecom_qr_provisioning_enabled: platform === 'wecom' })
  await render(BotForm, { mode: 'create' })
  await wrapper.get('[data-test="bot_key"] input').setValue('demo_bot')
  await wrapper.get('[data-test="name"] input').setValue('示例助手')
  ;(wrapper.vm as unknown as { form: { platform: string } }).form.platform = platform
  await flushPromises()
}
const editBot = async () => {
  await render(BotForm, { mode: 'edit', bot })
  await wrapper.get('[data-test="name"] input').setValue('新名字')
}
const scanned = { id: 's1', status: 'succeeded', url: null, expires_at: '2026-01-05T08:05:00Z', error: null, reused: true, app_id: 'cli_1', wecom_bot_id: 'aib-1', verified: true }
/** 创建失败要先收起扫码弹窗，露出表单里的原因；再点保存重新打开，还能接着用刚才扫好的。 */
async function scanAgain(button: string) {
  expect(document.querySelector(`[data-test="${button}"]`)?.closest<HTMLElement>('.el-overlay')?.style.display ?? 'none').toBe('none')
  await click(at('[data-test="submit"]'))
}
const openGroups = async () => { await render(CredentialsView); await click(at('[data-test="client-groups"]')) }

const SUBMISSIONS: Submission[] = [
  { name: 'changes to an employee', send: bots.patch, press: at('[data-test="submit"]'), open: editBot },
  // 先核对再扫码：核对没回来时再点一次，也不能多核对一次、多开一个扫码。
  { name: 'the check before a new employee is scanned', send: bots.validate, press: at('[data-test="submit"]'), open: () => newBot('feishu') },
  {
    name: 'a new employee from an unused Feishu app', send: bots.create, press: at('[data-test="registration-reuse"]'), retry: () => scanAgain('registration-reuse'),
    open: async () => { vi.mocked(feishuApps.startRegistration).mockResolvedValue({ ...scanned, purpose: 'create' } as never); await newBot('feishu'); await click(at('[data-test="submit"]')) },
  },
  {
    name: 'a new employee from an unused WeCom bot', send: bots.create, press: at('[data-test="provision-reuse"]'), retry: () => scanAgain('provision-reuse'),
    open: async () => { vi.mocked(wecomBots.startProvision).mockResolvedValue(scanned as never); await newBot('wecom'); await click(at('[data-test="submit"]')) },
  },
  {
    name: 'a new model', send: catalog.create, press: at('[data-test="save-model"]'),
    open: async () => {
      await render(CatalogPanel)
      ;(wrapper.vm as unknown as { openCreate: () => void }).openCreate()
      Object.assign((wrapper.vm as unknown as { form: object }).form, { provider: 'claude', model: 'demo/next' })
      await flushPromises()
    },
  },
  { name: 'rotation of a client secret', send: credentials.rotate, press: labelled(t('infra.rotateSecret')), confirms: true, open: () => render(CredentialsView) },
  { name: 'rotation of the signing key', send: credentials.rotateKey, press: labelled(t('infra.rotateKey')), confirms: true, open: () => render(CredentialsView) },
  { name: 'removal of a group route', send: credentials.removeGroupRoute, press: labelled(t('common.delete'), '.el-dialog'), confirms: true, open: openGroups },
  { name: 'a manual run of a scheduled task', send: cron.run, press: at('[data-test="run-j1"]'), open: () => render(CronView) },
  {
    name: 'an early run of a one-off task', send: cron.run, press: at('[data-test="run-j1"]'), confirms: true,
    open: () => { vi.mocked(cron.list).mockResolvedValue(page({ ...job, schedule_kind: 'once', consumed_at: null })); return render(CronView) },
  },
  { name: 'knowledge base settings', send: knowledge.save, press: at('[data-test="save"]'), open: () => render(KnowledgeView) },
]

beforeEach(() => {
  setActivePinia(createPinia())
  useAuthStore().user = { id: 'me', login_name: 'x', display_name: 'X', role: 'platform_admin', locale: 'zh', email: null, avatar_url: null, source: 'sync', team_id: null }
  vi.mocked(bots.list).mockResolvedValue(page(bot))
  vi.mocked(bots.validate).mockReset().mockResolvedValue({ valid: true })
  vi.mocked(relays.list).mockResolvedValue(page({ id: 'r1', name: 'demo', unavailable_reason: null, effective_models: [MODEL], model_provider: 'claude', is_active: true, health_status: 'healthy', default_model: MODEL }))
  vi.mocked(relays.models).mockResolvedValue({ provider: 'claude', mode: 'inherit', models: [MODEL], default: MODEL })
  vi.mocked(catalog.list).mockResolvedValue([{ provider: 'claude', model: MODEL, supports_xhigh: false, supports_max: false, retired: false, is_default: true, display_name: null, sort_order: 1, backend: 'claude' }])
  vi.mocked(credentials.clients).mockResolvedValue(page(client))
  vi.mocked(credentials.keys).mockResolvedValue([])
  vi.mocked(credentials.groupRoutes).mockResolvedValue([{ id: 1, bot_id: 'b1', chat_id: 'chat-1', chat_name: '示例群', service_user: 'svc' }] as never)
  vi.mocked(credentials.groupRouteOptions).mockResolvedValue({ bot_chats: [], alert_sources: [], service_users: [] })
  vi.mocked(cron.list).mockResolvedValue(page(job))
  vi.mocked(knowledge.overview).mockResolvedValue({
    enabled: true, bot_key: 'demo_bot', bot_problem: null, schedule: { hour: 2, timezone: 'UTC' }, quota: { seven_day: 95, five_hour: 80 },
    review: 'daily', sensitive_keywords: [], cold_start: false, purge_pending: false, items: {}, last_run: null, candidates: [{ bot_key: 'demo_bot', name: '示例助手' }],
    readers: { mode: 'off', bot_keys: [], topics: [], members_can_browse: false }, platform: { source: 'workspace', switched_at: null, shadow: false, waiting: 0 }, reader_candidates: [{ bot_key: 'demo-bot', name: 'demo-bot' }],
  })
  for (const kind of ['success', 'error', 'warning', 'info'] as const) vi.spyOn(ElMessage, kind).mockReturnValue({ close: () => {} })
})
afterEach(async () => {
  wrapper.unmount()
  await closeConfirmBox()
  vi.restoreAllMocks()
})

describe('two quick clicks on a page', () => {
  it.each(SUBMISSIONS)('send $name only once', expectSentOnce)
})
