import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { createPinia, setActivePinia } from 'pinia'
import { beforeEach, expect, it, vi } from 'vitest'
import { defineComponent } from 'vue'
import { i18n } from '@/i18n'
import SetupView from '@/views/SetupView.vue'
import { useAuthStore } from '@/stores/auth'
import { onboarding, type OnboardingLastTurn, type OnboardingStatus } from '@/api/onboarding'
import { runtimeNodes } from '@/api/runtimeNodes'
import { bots, catalog, relays, settings } from '@/api/admin'
import { ApiError } from '@/api/client'

const push = vi.fn()
vi.mock('vue-router', () => ({ useRouter: () => ({ push }) }))
vi.mock('@/api/onboarding', () => ({ onboarding: { status: vi.fn(), complete: vi.fn() } }))
vi.mock('@/api/runtimeNodes', () => ({ runtimeNodes: { createLink: vi.fn(), list: vi.fn() } }))
vi.mock('@/api/admin', () => ({
  bots: { validate: vi.fn(), create: vi.fn() },
  relays: { list: vi.fn(), models: vi.fn() },
  catalog: { list: vi.fn() },
  settings: { defaults: vi.fn() },
}))

// eslint-disable-next-line vue/one-component-per-file
const FeishuStub = defineComponent({
  name: 'FeishuRegistrationDialog',
  props: { visible: Boolean, purpose: { type: String, default: '' }, preset: { type: Object, default: null }, busy: Boolean },
  emits: ['succeeded', 'update:visible'],
  template: '<div />',
})
// eslint-disable-next-line vue/one-component-per-file
const WecomStub = defineComponent({ name: 'WecomProvisionDialog', props: { visible: Boolean, busy: Boolean }, emits: ['succeeded', 'update:visible'], template: '<div />' })

function status(opts: { runtime?: boolean; bot?: boolean; first?: boolean; last?: OnboardingLastTurn | null } = {}): OnboardingStatus {
  return {
    completed_at: null,
    public_base_url: window.location.origin,
    deployment: 'quickstart',
    steps: {
      runtime: {
        done: !!opts.runtime,
        nodes: [{ id: 'n1', name: 'My Mac', online: true, providers: { claude: { installed: true, login: opts.runtime ? 'ready' : 'required' } } }],
      },
      bot: {
        done: !!opts.bot,
        bot: opts.bot ? { id: 'b1', name: 'Weekly bot', platform: 'feishu', connection_state: 'connected', heartbeat_at: null } : null,
      },
      first_message: { done: !!opts.first, last: opts.last ?? null },
    },
  }
}

async function mountSetup() {
  const wrapper = mount(SetupView, {
    global: {
      plugins: [ElementPlus, i18n],
      stubs: { FeishuRegistrationDialog: FeishuStub, WecomProvisionDialog: WecomStub, RouterLink: { template: '<a><slot /></a>' } },
    },
  })
  await flushPromises()
  return wrapper
}

beforeEach(() => {
  setActivePinia(createPinia())
  vi.resetAllMocks()
  useAuthStore().user = { id: 'u', role: 'platform_admin', display_name: 'Admin', team_id: null } as never
  vi.mocked(settings.defaults).mockResolvedValue({ wecom_qr_provisioning_enabled: false } as never)
})

it('shows the install command after generating a link', async () => {
  vi.mocked(onboarding.status).mockResolvedValue(status({ runtime: false }))
  vi.mocked(runtimeNodes.createLink).mockResolvedValue({ command: "curl -fsSL 'http://localhost:8080/x' | sh" } as never)
  const wrapper = await mountSetup()
  await wrapper.get('[data-test="create-install-link"]').trigger('click')
  await flushPromises()
  expect(runtimeNodes.createLink).toHaveBeenCalledWith(expect.objectContaining({ workspace_root: '~/CoreMan', visibility: 'all' }))
  expect(wrapper.get('[data-test="install-command"]').element).toHaveProperty('value', "curl -fsSL 'http://localhost:8080/x' | sh -s -- --replace")
  expect(wrapper.find('[data-test="replace-note"]').exists()).toBe(true)
  wrapper.unmount()
})

it('disables bot creation until a runtime is ready', async () => {
  vi.mocked(onboarding.status).mockResolvedValue(status({ runtime: false }))
  const wrapper = await mountSetup()
  expect(wrapper.get('[data-test="scan-create"]').attributes('disabled')).toBeDefined()
  wrapper.unmount()
})

it('shows the failure reason of the last turn', async () => {
  vi.mocked(onboarding.status).mockResolvedValue(status({ runtime: true, bot: true, last: { status: 'error', error_code: 'runtime_busy', error_message: null, request_at: null } }))
  const wrapper = await mountSetup()
  expect(wrapper.text()).toContain('runtime_busy')
  wrapper.unmount()
})

it('completes and goes home', async () => {
  vi.mocked(onboarding.status).mockResolvedValue(status({ runtime: true, bot: true, first: true }))
  vi.mocked(onboarding.complete).mockResolvedValue({ completed_at: 'x' })
  const wrapper = await mountSetup()
  await wrapper.get('[data-test="finish"]').trigger('click')
  await flushPromises()
  expect(onboarding.complete).toHaveBeenCalled()
  expect(push).toHaveBeenCalledWith({ name: 'home' })
  wrapper.unmount()
})

it('scans to create with defaults and retries a taken bot key once', async () => {
  vi.mocked(onboarding.status).mockResolvedValue(status({ runtime: true }))
  vi.mocked(runtimeNodes.list).mockResolvedValue([
    { id: 'n0', online: false, workspace_root: '/home/demo/Old', capabilities: { claude: { installed: true, login: 'ready' } } },
    { id: 'n1', online: true, workspace_root: '/home/demo/CoreMan', capabilities: { codex: { installed: false, login: 'unknown' }, claude: { installed: true, login: 'ready' } } },
  ] as never)
  vi.mocked(relays.list).mockResolvedValue({ items: [
    { id: 'r0', runtime_node_id: 'n1', unavailable_reason: 'not_installed', effective_models: ['m'] },
    { id: 'r1', runtime_node_id: 'n1', unavailable_reason: null, effective_models: ['sonnet', 'opus'] },
  ] } as never)
  vi.mocked(relays.models).mockResolvedValue({ models: ['sonnet', 'opus'], default: 'opus' } as never)
  vi.mocked(settings.defaults).mockResolvedValue({ default_model: 'sonnet', default_verbosity_level: 2, default_effort_level: 'max', wecom_qr_provisioning_enabled: false } as never)
  vi.mocked(catalog.list).mockResolvedValue([{ model: 'sonnet', supports_xhigh: true, supports_max: false }] as never)
  vi.mocked(bots.validate).mockRejectedValueOnce(new ApiError(409, 409, 'taken')).mockResolvedValueOnce({ valid: true })
  vi.mocked(bots.create).mockResolvedValue({ id: 'b1' } as never)
  const wrapper = await mountSetup()
  await wrapper.get('[data-test="bot-name"]').setValue('Weekly Bot')
  await wrapper.get('[data-test="scan-create"]').trigger('click')
  await flushPromises()
  expect(relays.list).toHaveBeenCalledWith({ is_active: true, per_page: 200 })
  expect(relays.models).toHaveBeenCalledWith('r1')
  expect(bots.validate).toHaveBeenCalledTimes(2)
  expect(vi.mocked(bots.validate).mock.calls[0][0]).toMatchObject({
    bot_key: 'weekly-bot', name: 'Weekly Bot', platform: 'feishu', relay_server_id: 'r1', model: 'sonnet',
    verbosity_level: 2, effort_level: 'xhigh',
    working_dir: '/home/demo/CoreMan/weekly-bot', credentials: {},
  })
  const retry = vi.mocked(bots.validate).mock.calls[1][0]
  expect(retry.bot_key).toMatch(/^weekly-bot-[a-z0-9]{4}$/)
  expect(retry.working_dir).toBe(`/home/demo/CoreMan/${retry.bot_key}`)
  const dialog = wrapper.findComponent(FeishuStub)
  expect(dialog.props('visible')).toBe(true)
  dialog.vm.$emit('succeeded', { id: 'reg-1' })
  await flushPromises()
  expect(bots.create).toHaveBeenCalledWith(expect.objectContaining({ bot_key: retry.bot_key, credentials: {}, feishu_registration_id: 'reg-1' }))
  // 建好后等长连接期间不能再扫码，免得重复建应用和员工。
  expect(wrapper.get('[data-test="scan-create"]').attributes('disabled')).toBeDefined()
  await wrapper.get('[data-test="scan-create"]').trigger('click')
  await flushPromises()
  expect(bots.validate).toHaveBeenCalledTimes(2)
  wrapper.unmount()
})

it('falls back to the backend default model when the platform default is not offered', async () => {
  vi.mocked(onboarding.status).mockResolvedValue(status({ runtime: true }))
  vi.mocked(runtimeNodes.list).mockResolvedValue([{ id: 'n1', online: true, workspace_root: '/home/demo/CoreMan', capabilities: { claude: { installed: true, login: 'ready' } } }] as never)
  vi.mocked(relays.list).mockResolvedValue({ items: [{ id: 'r1', runtime_node_id: 'n1', unavailable_reason: null, effective_models: ['opus'] }] } as never)
  vi.mocked(relays.models).mockResolvedValue({ models: ['opus'], default: 'opus' } as never)
  vi.mocked(settings.defaults).mockResolvedValue({ default_model: 'other', default_verbosity_level: 3, default_effort_level: null } as never)
  vi.mocked(catalog.list).mockResolvedValue([] as never)
  vi.mocked(bots.validate).mockResolvedValue({ valid: true })
  const wrapper = await mountSetup()
  await wrapper.get('[data-test="bot-name"]').setValue('Ops')
  await wrapper.get('[data-test="scan-create"]').trigger('click')
  await flushPromises()
  expect(vi.mocked(bots.validate).mock.calls[0][0]).toMatchObject({ model: 'opus', verbosity_level: 3, effort_level: null })
  wrapper.unmount()
})

it('tells how to sign in to Antigravity so the runtime can read the token file', async () => {
  const s = status({ runtime: false })
  s.steps.runtime.nodes[0].providers.antigravity = { installed: true, login: 'required' }
  vi.mocked(onboarding.status).mockResolvedValue(s)
  const wrapper = await mountSetup()
  expect(wrapper.text()).toContain('AGY_CLI_FORCE_FILE_TOKEN_STORAGE=true agy')
})

it('explains a reply that was generated but never reached the chat', async () => {
  const s = status({ runtime: true, bot: true, last: { status: 'success', error_code: null, error_message: null, request_at: null, delivery: { state: 'failed', error: 'Feishu 21001: API request failed' } } })
  vi.mocked(onboarding.status).mockResolvedValue(s)
  const wrapper = await mountSetup()
  const alert = wrapper.get('[data-test="delivery-failed"]')
  expect(alert.text()).toContain('21001')
  expect(alert.text()).toContain('个人账号')
})

it('shows that a finished reply is still being sent', async () => {
  const s = status({ runtime: true, bot: true, last: { status: 'success', error_code: null, error_message: null, request_at: null, delivery: { state: 'sending', error: null } } })
  vi.mocked(onboarding.status).mockResolvedValue(s)
  const wrapper = await mountSetup()
  expect(wrapper.find('[data-test="delivery-sending"]').exists()).toBe(true)
})

// 读不到引导进度不等于「一步都没做」：不把各步标成未完成，说明出错并给重试入口。
it('shows the load error with a retry instead of unfinished steps when the status cannot be read', async () => {
  vi.mocked(onboarding.status).mockRejectedValueOnce(new Error('服务暂时不可用'))
  const wrapper = await mountSetup()
  expect(wrapper.text()).not.toContain(i18n.global.t('onboarding.pending'))
  const alert = wrapper.get('.cm-state .el-alert')
  expect(alert.text()).toContain(i18n.global.t('common.loadFailed'))
  expect(alert.text()).toContain('服务暂时不可用')
  vi.mocked(onboarding.status).mockResolvedValue(status({ runtime: false }))
  await alert.get('button').trigger('click')
  await flushPromises()
  expect(wrapper.find('.cm-state .el-alert').exists()).toBe(false)
  expect(wrapper.text()).toContain(i18n.global.t('onboarding.pending'))
  wrapper.unmount()
})

// 已经读到过进度、后面某次轮询失败：各步照旧显示，同时标出这次没读到。
it('keeps the steps and flags the failure when a later poll fails', async () => {
  vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval'] })
  try {
    vi.mocked(onboarding.status).mockResolvedValueOnce(status({ runtime: true }))
    const wrapper = await mountSetup()
    vi.mocked(onboarding.status).mockRejectedValueOnce(new Error('Network Error'))
    vi.advanceTimersByTime(3000)
    await flushPromises()
    expect(wrapper.get('.cm-state .el-alert').text()).toContain('Network Error')
    expect(wrapper.find('[data-test="scan-create"]').exists()).toBe(true)
    wrapper.unmount()
  } finally { vi.useRealTimers() }
})
