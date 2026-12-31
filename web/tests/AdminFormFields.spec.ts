import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import ElementPlus, { ElDatePicker, ElMessage, ElMessageBox } from 'element-plus'
import { createPinia, setActivePinia } from 'pinia'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

vi.mock('@/api/admin', () => {
  const fns = (...names: string[]) => Object.fromEntries(names.map((name) => [name, vi.fn()]))
  return {
    settings: fns('get', 'update'), departments: fns('tree'), users: fns('get', 'list'), bots: fns('list'), relays: fns('list'),
    platformApps: fns('create', 'update'), announcements: fns('list', 'create', 'update'), teams: fns('list', 'create', 'update'), repoGates: fns('list', 'save'),
  }
})
vi.mock('@/api/skills', () => ({ allSkills: vi.fn(async () => []) }))
vi.mock('@/api/cron', () => ({ cron: { notificationChats: vi.fn(), create: vi.fn(), update: vi.fn() } }))
vi.mock('@/api/infrastructure', async (original) => ({
  ...(await original<typeof import('@/api/infrastructure')>()),
  systems: { providers: vi.fn(), list: vi.fn(), create: vi.fn(), update: vi.fn() },
  credentials: { clients: vi.fn(), keys: vi.fn(), create: vi.fn(), update: vi.fn(), silentWriteOptions: vi.fn() },
  batchAlert: { get: vi.fn(), save: vi.fn() },
}))
vi.mock('@/components/AlertSettings.vue', () => ({ default: { template: '<div />' } }))
vi.mock('@/components/NotificationSettings.vue', () => ({ default: { template: '<div />' } }))

import { announcements, bots, departments, platformApps, relays, repoGates, settings, teams, users } from '@/api/admin'
import { cron, type CronOut } from '@/api/cron'
import { batchAlert, credentials, systems, type ApiClient, type BatchAlertOut, type BusinessSystem } from '@/api/infrastructure'
import type { AnnouncementOut, RepoGateOut, SettingsOut, TeamOut } from '@/api/types'
import AssistantPlatformSettings from '@/components/AssistantPlatformSettings.vue'
import BatchAlertDialog from '@/components/BatchAlertDialog.vue'
import CronEditorDialog from '@/components/cron/CronEditorDialog.vue'
import PlatformAppFormDialog from '@/components/platformApps/PlatformAppFormDialog.vue'
import { i18n } from '@/i18n'
import { useAuthStore } from '@/stores/auth'
import AnnouncementsView from '@/views/AnnouncementsView.vue'
import CredentialsView from '@/views/CredentialsView.vue'
import RepoGatesView from '@/views/RepoGatesView.vue'
import SettingsView from '@/views/SettingsView.vue'
import SystemsView from '@/views/SystemsView.vue'
import TeamsPanel from '@/views/TeamsPanel.vue'
import { choose, chooseUser, flip, item, pickRadio, press, pressRepeatedly, type, typeAndLeave } from './helpers/formControls'

const t = i18n.global.t
const page = <T>(items: T[]) => ({ items, total: items.length, page: 1, per_page: 50 }) as never
const never = () => new Promise<never>(() => {})

let wrapper: VueWrapper
async function show(component: unknown, props: Record<string, unknown> = {}) {
  wrapper = mount(component as typeof TeamsPanel, { props: props as never, global: { plugins: [ElementPlus, i18n] }, attachTo: document.body }) as unknown as VueWrapper
  await flushPromises()
}

beforeEach(() => {
  setActivePinia(createPinia())
  useAuthStore().user = { id: 'me', role: 'platform_admin', display_name: 'Test', locale: 'zh' } as never
  const people = ['甲', '乙'].map((name, i) => ({ id: `u${i + 1}`, display_name: name, login_name: null }))
  vi.mocked(users.get).mockReset().mockImplementation(async (id) => people.find((u) => u.id === id) as never)
  vi.mocked(users.list).mockReset().mockImplementation(async (query) => page(people.filter((u) => u.display_name === query?.keyword)))
  vi.mocked(bots.list).mockReset().mockResolvedValue(page([{ id: 'b1', name: '甲员工', bot_key: 'a', platform: 'feishu' }, { id: 'b2', name: '乙员工', bot_key: 'b', platform: 'feishu' }, { id: 'b3', name: '丙员工', bot_key: 'c', platform: 'feishu' }]))
  vi.mocked(relays.list).mockReset().mockResolvedValue(page([]))
  for (const kind of ['success', 'info', 'warning', 'error'] as const) vi.spyOn(ElMessage, kind).mockReturnValue({ close: () => {} })
  vi.spyOn(ElMessageBox, 'confirm').mockResolvedValue('confirm' as never)
})
afterEach(() => {
  wrapper.unmount()
  document.body.innerHTML = ''
  vi.restoreAllMocks()
})

describe('assistant platform settings', () => {
  const server = {
    assistant_eligibility: { mode: 'listed', department_ids: [], user_ids: [] }, assistant_backends: ['claude'],
    assistant_node_concurrency: 2, assistant_daily_turn_budget: 200, assistant_web_domains: [],
  }
  const sent = () => vi.mocked(settings.update).mock.calls.map(([body]) => body)
  beforeEach(async () => {
    vi.mocked(settings.get).mockReset().mockResolvedValue(server as never)
    vi.mocked(settings.update).mockReset().mockImplementation(async (body) => ({ ...server, ...body }) as never)
    vi.mocked(departments.tree).mockReset().mockResolvedValue([{ id: 'd1', name: '销售部', children: [] }] as never)
    await show(AssistantPlatformSettings, { isPlatformAdmin: true })
  })

  it('changes concurrency without touching the budget', async () => {
    await typeAndLeave(item(wrapper, t('assistant.platform.concurrency')), '4')
    await press(wrapper, 'save-assistant-platform')
    expect(sent()).toEqual([{ assistant_node_concurrency: 4 }])
  })

  it('changes the budget without touching concurrency', async () => {
    await typeAndLeave(item(wrapper, t('assistant.platform.budget')), '320')
    await press(wrapper, 'save-assistant-platform')
    expect(sent()).toEqual([{ assistant_daily_turn_budget: 320 }])
  })

  it('submits nothing when a number is only cleared', async () => {
    await typeAndLeave(item(wrapper, t('assistant.platform.concurrency')), '')
    await typeAndLeave(item(wrapper, t('assistant.platform.budget')), '')
    await press(wrapper, 'save-assistant-platform')
    expect(sent()).toEqual([])
  })

  it('lists a chosen person as a person and a chosen department as a department', async () => {
    await chooseUser(item(wrapper, t('assistant.platform.users')), '甲')
    await press(wrapper, 'save-assistant-platform')
    expect(sent()).toEqual([{ assistant_eligibility: { mode: 'listed', department_ids: [], user_ids: ['u1'] } }])
    const tree = item(wrapper, t('assistant.platform.departments')).getComponent({ name: 'ElSelect' })
    await tree.get('.el-select__wrapper').trigger('click')
    await flushPromises()
    document.getElementById(tree.get('[role="combobox"]').attributes('aria-controls')!)!.querySelector<HTMLElement>('.el-checkbox')!.click()
    await flushPromises()
    await press(wrapper, 'save-assistant-platform')
    expect(sent()[1]).toEqual({ assistant_eligibility: { mode: 'listed', department_ids: ['d1'], user_ids: ['u1'] } })
  })
})

it('saves the typed time zone and alert template each in its own field', async () => {
  const saved: BatchAlertOut = { version: 3, enabled: true, threshold: 1000, timezone: 'UTC', url_host: 'hooks.example.com', header_names: [], template: '{"text":"old"}', variables: ['count'] }
  vi.mocked(batchAlert.get).mockReset().mockResolvedValue(saved)
  vi.mocked(batchAlert.save).mockReset().mockResolvedValue(saved)
  await show(BatchAlertDialog, { modelValue: true })
  await type(item(wrapper, t('batchAlert.timezone')), 'Asia/Tokyo')
  await type(item(wrapper, t('batchAlert.template')), '{"text":"{{count}}"}')
  await press(wrapper, 'alert-save')
  expect(vi.mocked(batchAlert.save).mock.calls).toEqual([[{ enabled: true, threshold: 1000, timezone: 'Asia/Tokyo', template: '{"text":"{{count}}"}', headers: [] }, 3]])
})

describe('scheduled task editor', () => {
  const content = {
    schedule_kind: 'recurring', run_at: null, bot_id: 'b1', name: '日报', cron_expression: '0 9 * * *', timezone: 'Asia/Shanghai', prompt: '汇总昨天的数据',
    system_prompt: '只用中文', precheck_script: 'def should_trigger(ctx):\n    return False', precheck_timeout_seconds: 45, enabled: true,
    expires_at: '2999-01-01T00:00:00.000Z', target_users: ['u1', 'u2'], target_chats: ['chat1'], notify_emails: ['a@example.com', 'b@example.com'], notify_webhook: true, notify_webhook_url: null,
  }
  const row = { ...content, id: 'j1', version: 3, has_webhook_url: true, created_by: 'me' } as unknown as CronOut
  async function open(task?: CronOut) {
    await show(CronEditorDialog, { botOptions: [{ id: 'b1', name: '甲员工', platform: 'feishu' }] })
    await (wrapper.vm as unknown as { open: (row?: CronOut) => Promise<void> }).open(task)
    await flushPromises()
  }
  beforeEach(() => {
    vi.mocked(cron.notificationChats).mockReset().mockResolvedValue([{ id: 'chat1', name: '销售群' }] as never)
    vi.mocked(cron.update).mockReset().mockResolvedValue(row)
    vi.mocked(cron.create).mockReset().mockResolvedValue(row)
  })

  it('sends recipients, prompts and the precheck back when only the name changes', async () => {
    await open(row)
    await type(item(wrapper, t('cron.name')), '晨报')
    await press(wrapper, 'save-cron')
    expect(vi.mocked(cron.update).mock.calls).toEqual([['j1', { ...content, name: '晨报' }, 3]])
  })

  it('keeps the instruction and the system prompt apart, and can switch the task off', async () => {
    await open(row)
    await type(item(wrapper, t('cron.prompt')), '新的指令')
    await type(item(wrapper, t('cron.systemPrompt')), '新的系统提示')
    await flip(item(wrapper, t('common.enable')))
    await press(wrapper, 'save-cron')
    expect(vi.mocked(cron.update).mock.calls).toEqual([['j1', { ...content, prompt: '新的指令', system_prompt: '新的系统提示', enabled: false }, 3]])
  })

  it('creates one task however often save is pressed', async () => {
    vi.mocked(cron.create).mockImplementation(never)
    await open()
    await type(item(wrapper, t('cron.name')), '晨报')
    await choose(item(wrapper, t('cron.bot')), '甲员工')
    await type(item(wrapper, t('cron.prompt')), '汇总')
    await pressRepeatedly(wrapper, 'save-cron')
    // 表单自己的提交也走同一个保存。
    await wrapper.get('form').trigger('submit')
    expect(cron.create).toHaveBeenCalledTimes(1)
  })
})

describe('platform app form', () => {
  beforeEach(async () => {
    vi.mocked(platformApps.create).mockReset().mockResolvedValue({} as never)
    await show(PlatformAppFormDialog)
    ;(wrapper.vm as unknown as { open: (app: null) => void }).open(null)
    await flushPromises()
  })

  it('creates an app with every credential in its own field', async () => {
    await pickRadio(item(wrapper, t('apps.platform')), t('platforms.feishu'))
    await type(item(wrapper, t('apps.name')), '通讯录应用')
    const capabilities = item(wrapper, t('apps.capabilities'))
    for (const name of ['login', 'callback']) await capabilities.findAll('.el-checkbox').find((c) => c.text() === t(`apps.caps.${name}`))!.get('input').setValue(true)
    await type(item(wrapper, t('apps.corpId')), 'demo-corp')
    await type(item(wrapper, t('apps.appId')), 'demo-app')
    await type(item(wrapper, t('apps.secret')), 'demo-secret')
    for (const [label, value] of [['apps.callbackToken', 'demo-token'], ['apps.callbackAesKey', 'demo-aes-key']]) {
      await press(item(wrapper, t(label!)), 'modify')
      await type(item(wrapper, t(label!)), value!)
    }
    await type(item(wrapper, t('apps.extra')), '{"region":"demo"}')
    await flip(item(wrapper, t('common.enabled')))
    await press(wrapper, 'save-app')
    expect(vi.mocked(platformApps.create).mock.calls).toEqual([[{
      platform: 'feishu', name: '通讯录应用', capabilities: ['login', 'callback'], corp_id: 'demo-corp', app_id: 'demo-app', secret: 'demo-secret',
      callback_token: 'demo-token', callback_aes_key: 'demo-aes-key', extra: { region: 'demo' }, enabled: false,
    }]])
  })
})

describe('announcement form', () => {
  const row = {
    id: 'a1', scope: 'global', relay_server_id: null, bot_id: null, content: '系统维护', is_active: true, start_at: '2030-01-01T00:00:00.000Z', end_at: '2030-01-01T02:00:00.000Z',
    time_status: 'pending', created_by: 'me', created_at: '2029-12-01T00:00:00Z', updated_at: '2029-12-01T00:00:00Z',
  } as unknown as AnnouncementOut
  const content = { scope: 'global', bot_id: null, relay_server_id: null, content: '系统维护', is_active: true, start_at: row.start_at, end_at: row.end_at }
  async function edit(stored: AnnouncementOut) {
    vi.mocked(announcements.list).mockReset().mockResolvedValue([stored])
    vi.mocked(announcements.update).mockReset().mockResolvedValue(stored)
    await show(AnnouncementsView)
    await press(wrapper, 'edit-a1')
  }

  it('saves the announcement window and the switch as they were set', async () => {
    await edit(row)
    // 先改结束再改开始：中间也不会出现结束早于开始。
    for (const [name, value] of [['form-end', '2030-01-05T06:00:00.000Z'], ['form-start', '2030-01-05T04:00:00.000Z']]) {
      const picker = wrapper.findAllComponents(ElDatePicker).find((p) => p.element.closest(`[data-test="${name}"]`))!
      picker.vm.$emit('update:modelValue', new Date(value!))
      await flushPromises()
    }
    await flip(item(wrapper, t('announcements.active')))
    await press(wrapper, 'save-announcement')
    expect(vi.mocked(announcements.update).mock.calls).toEqual([['a1', { ...content, is_active: false, start_at: '2030-01-05T04:00:00.000Z', end_at: '2030-01-05T06:00:00.000Z' }]])
  })

  it('keeps a hidden announcement hidden when only its text changes', async () => {
    await edit({ ...row, is_active: false })
    await type(item(wrapper, t('announcements.content')), '维护改期')
    await press(wrapper, 'save-announcement')
    expect(vi.mocked(announcements.update).mock.calls).toEqual([['a1', { ...content, content: '维护改期', is_active: false }]])
  })
})

describe('team form', () => {
  const content = { slug: 'dev', name_zh: '研发', name_ja: '開発', name_en: 'Dev', sort_order: 5, enabled: true, is_default: false }
  beforeEach(async () => {
    vi.mocked(teams.list).mockReset().mockResolvedValue([{ ...content, id: 't1', member_count: 2, rules: [] } as unknown as TeamOut])
    vi.mocked(teams.update).mockReset().mockResolvedValue({} as never)
    await show(TeamsPanel)
    await press(wrapper, 'edit-team-t1')
  })

  it('makes a team the default and keeps its other fields', async () => {
    await type(item(wrapper, t('teams.nameEn')), 'Engineering')
    await flip(item(wrapper, t('teams.isDefault')))
    await press(wrapper, 'save-team')
    expect(vi.mocked(teams.update).mock.calls).toEqual([['t1', { ...content, name_en: 'Engineering', is_default: true }]])
  })

  it('keeps a disabled team disabled when only its name changes', async () => {
    wrapper.unmount()
    vi.mocked(teams.list).mockResolvedValue([{ ...content, enabled: false, id: 't1', member_count: 2, rules: [] } as unknown as TeamOut])
    await show(TeamsPanel)
    await press(wrapper, 'edit-team-t1')
    await type(item(wrapper, t('teams.nameEn')), 'Engineering')
    await press(wrapper, 'save-team')
    expect(vi.mocked(teams.update).mock.calls).toEqual([['t1', { ...content, name_en: 'Engineering', enabled: false }]])
  })

  it('saves once however often save is pressed', async () => {
    vi.mocked(teams.update).mockImplementation(never)
    await pressRepeatedly(wrapper, 'save-team')
    expect(teams.update).toHaveBeenCalledTimes(1)
  })
})

describe('repository release steps', () => {
  const REPO = 'example-org/web-app'
  const releases = [{ env: 'prod', workflow: 'promote.yml', inputs: { tag: '{tag}' }, migrate_inputs: { 'run-migrations': 'true' } }]
  const row = {
    repo: REPO, kind: 'external', note: '主站', approvers: [{ id: 'u1', name: '甲', active: true }], releases: [], watch_live: false, by_hand: false, updated_by: 'me', updated_at: '2030-01-01T00:00:00Z',
  } as unknown as RepoGateOut
  beforeEach(() => { vi.mocked(repoGates.save).mockReset().mockResolvedValue(row) })
  const inputs = () => item(wrapper, t('repoGates.releases')).findAll('.release input')

  it('stores what is always sent apart from what is only sent with table changes', async () => {
    vi.mocked(repoGates.list).mockReset().mockResolvedValue([row])
    await show(RepoGatesView)
    await press(wrapper, `edit-${REPO}`)
    await press(wrapper, 'add-release')
    for (const [i, value] of ['prod', 'promote.yml', 'tag={tag}', 'run-migrations=true'].entries()) await inputs()[i]!.setValue(value)
    await press(wrapper, 'save-repo-gate')
    expect(vi.mocked(repoGates.save).mock.calls).toEqual([[REPO, { kind: 'external', approvers: ['u1'], note: '主站', releases, watch_live: false, by_hand: false }]])
  })

  it('shows the saved inputs in the box they belong to', async () => {
    vi.mocked(repoGates.list).mockReset().mockResolvedValue([{ ...row, releases } as RepoGateOut])
    await show(RepoGatesView)
    await press(wrapper, `edit-${REPO}`)
    const shown = Object.fromEntries(inputs().map((i) => [i.attributes('placeholder'), (i.element as HTMLInputElement).value]))
    expect(shown[t('repoGates.releaseInputs')]).toBe('tag={tag}')
    expect(shown[t('repoGates.releaseMigrate')]).toBe('run-migrations=true')
  })

  it('saves once however often save is pressed', async () => {
    vi.mocked(repoGates.list).mockReset().mockResolvedValue([row])
    vi.mocked(repoGates.save).mockImplementation(never)
    await show(RepoGatesView)
    await press(wrapper, `edit-${REPO}`)
    await pressRepeatedly(wrapper, 'save-repo-gate')
    expect(repoGates.save).toHaveBeenCalledTimes(1)
  })
})

describe('business system form', () => {
  const content = {
    key: 'demo', name: '演示系统', description: '订单查询', base_url: 'https://demo.example.com', openapi_url: '', token_provider: 'builtin', token_delivery: 'proxy',
    mcp_url: '', companion_skill_id: null, token_audience: 'demo-api', access_test_url: 'https://demo.example.com/me', enabled: true, environment: 'production', sort_order: 6,
    default_for_all_bots: false, allowed_bot_ids: ['b1'], batch_write_max: 800, batch_destructive_max: 20, proxy_calls_per_turn: 2000, batch_interval_ms: 100, own_approval: false, test_write_confirm: false,
  }
  const row = { ...content, version: 2 } as BusinessSystem
  beforeEach(async () => {
    vi.mocked(systems.providers).mockReset().mockResolvedValue([{ id: 'builtin', max_token_ttl_seconds: null }])
    vi.mocked(systems.list).mockReset().mockResolvedValue(page([row]))
    vi.mocked(systems.create).mockReset().mockResolvedValue(row)
    vi.mocked(systems.update).mockReset().mockResolvedValue(row)
    await show(SystemsView)
  })
  const dialog = () => wrapper.findAllComponents({ name: 'ElDialog' }).find((d) => d.props('title') === t('menu.systems'))! as VueWrapper

  it('creates a disabled system for the chosen employees with everything that was filled in', async () => {
    await press(wrapper, 'create-system')
    const form = dialog()
    for (const [label, value] of [['key', 'demo'], ['name', '演示系统'], ['description', '订单查询'], ['baseUrl', 'https://demo.example.com'], ['tokenAudience', 'demo-api'], ['accessTestUrl', 'https://demo.example.com/me']]) {
      await type(item(form, t(`infra.${label}`)), value!)
    }
    await pickRadio(item(form, t('infra.tokenDelivery')), t('infra.tokenDeliveryProxy'))
    for (const [label, value] of [['batchWriteMax', '800'], ['batchDestructiveMax', '20'], ['proxyCallsPerTurn', '2000'], ['batchIntervalMs', '100'], ['sortOrder', '6']]) {
      await typeAndLeave(item(form, t(`infra.${label}`)), value!)
    }
    await flip(item(form, t('infra.enabled')))
    await choose(item(form, t('infra.allowedBots')), '甲员工', '丙员工')
    await press(form, 'save-system')
    expect(vi.mocked(systems.create).mock.calls).toEqual([[{ ...content, enabled: false, allowed_bot_ids: ['b1', 'b3'] }]])
  })

  it('opens a system to everyone by default and keeps its other fields', async () => {
    await press(wrapper, t('common.edit'))
    const form = dialog()
    await flip(item(form, t('infra.defaultAccess')))
    await flip(item(form, t('infra.restrictBots')))
    await press(form, 'save-system')
    expect(vi.mocked(systems.update).mock.calls).toEqual([[row, { ...content, default_for_all_bots: true, allowed_bot_ids: null }]])
  })

  it('keeps a disabled system disabled and limited to its employees when only the name changes', async () => {
    const stored = { ...row, enabled: false }
    wrapper.unmount()
    vi.mocked(systems.list).mockResolvedValue(page([stored]))
    await show(SystemsView)
    await press(wrapper, t('common.edit'))
    await type(item(dialog(), t('infra.name')), '新名字')
    await press(dialog(), 'save-system')
    expect(vi.mocked(systems.update).mock.calls).toEqual([[stored, { ...content, name: '新名字', enabled: false }]])
  })

  it('creates one system however often save is pressed', async () => {
    vi.mocked(systems.create).mockImplementation(never)
    await press(wrapper, 'create-system')
    await pressRepeatedly(wrapper, 'save-system')
    await dialog().get('form').trigger('submit')
    expect(systems.create).toHaveBeenCalledTimes(1)
  })
})

describe('API client form', () => {
  const row: ApiClient = { app_key: 'demo-client', name: '工单系统', scopes: ['notify', 'org'], bot_ids: [], silent_writes: [], task_creator_ids: [], enabled: true, version: 4, last_used_at: null, has_secret: true }
  beforeEach(async () => {
    vi.mocked(credentials.clients).mockReset().mockResolvedValue(page([row]))
    vi.mocked(credentials.keys).mockReset().mockResolvedValue([])
    vi.mocked(credentials.silentWriteOptions).mockReset().mockResolvedValue([])
    vi.mocked(credentials.update).mockReset().mockResolvedValue({} as never)
    vi.mocked(credentials.create).mockReset().mockImplementation(never)
    await show(CredentialsView)
  })

  it('disables a client and keeps its other fields', async () => {
    await press(wrapper, t('common.edit'))
    await flip(item(wrapper, t('infra.enabled')))
    await press(wrapper, 'save-client')
    expect(vi.mocked(credentials.update).mock.calls).toEqual([[{ ...row, enabled: false }]])
  })

  it('keeps a disabled client disabled when only its name changes', async () => {
    wrapper.unmount()
    vi.mocked(credentials.clients).mockResolvedValue(page([{ ...row, enabled: false }]))
    await show(CredentialsView)
    await press(wrapper, t('common.edit'))
    await type(item(wrapper, t('infra.name')), '新名字')
    await press(wrapper, 'save-client')
    expect(vi.mocked(credentials.update).mock.calls).toEqual([[{ ...row, name: '新名字', enabled: false }]])
  })

  it('creates one client however often save is pressed', async () => {
    await press(wrapper, 'create-client')
    await type(item(wrapper, t('infra.key')), 'new-client')
    await type(item(wrapper, t('infra.name')), '新调用方')
    await pressRepeatedly(wrapper, 'save-client')
    expect(credentials.create).toHaveBeenCalledTimes(1)
  })
})

it('submits platform settings once however often save is pressed', async () => {
  vi.mocked(settings.get).mockReset().mockResolvedValue({ jwt_issuer: 'demo', max_concurrent_tasks: 30 } as unknown as SettingsOut)
  vi.mocked(settings.update).mockReset().mockImplementation(never)
  vi.mocked(departments.tree).mockReset().mockResolvedValue([])
  await show(SettingsView)
  await typeAndLeave(item(wrapper, t('settings.maxConcurrent')), '40')
  await pressRepeatedly(wrapper, 'save')
  expect(settings.update).toHaveBeenCalledTimes(1)
})
