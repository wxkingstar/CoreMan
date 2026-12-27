import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import ElementPlus, { ElMessage, ElMessageBox } from 'element-plus'
import { createPinia, setActivePinia } from 'pinia'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { defineComponent } from 'vue'
import { bots, catalog, relays, settings } from '@/api/admin'
import { ApiError } from '@/api/client'
import { onboarding, type OnboardingStatus } from '@/api/onboarding'
import { runtimeNodes } from '@/api/runtimeNodes'
import { i18n } from '@/i18n'
import { useAuthStore } from '@/stores/auth'
import SetupView from '@/views/SetupView.vue'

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

// 扫码框各有自己的用例，这里只看打开哪一个、扫完交回什么。
const scanDialog = (name: string) => defineComponent({
  name, props: { visible: Boolean, busy: Boolean }, emits: ['succeeded', 'update:visible'], template: '<div />',
})
const FeishuStub = scanDialog('FeishuRegistrationDialog')
const WecomStub = scanDialog('WecomProvisionDialog')

const t = i18n.global.t
const ready = { claude: { installed: true, login: 'ready' as const } }
const status: OnboardingStatus = {
  completed_at: null, public_base_url: window.location.origin, deployment: 'quickstart',
  steps: {
    runtime: { done: true, nodes: [{ id: 'n1', name: 'My Mac', online: true, providers: ready }] },
    bot: { done: false, bot: null },
    first_message: { done: false, last: null },
  },
}

let wrapper: VueWrapper
let error: ReturnType<typeof vi.spyOn>
let warning: ReturnType<typeof vi.spyOn>

const shown = (stub: typeof FeishuStub) => {
  const dialog = wrapper.findComponent(stub)
  return dialog.exists() && dialog.props('visible')
}
const scanButton = () => wrapper.get('[data-test="scan-create"]')
const wecomOption = () => wrapper.get<HTMLInputElement>('input[type="radio"][value="wecom"]')
const skipButton = () => wrapper.get('.setup-header button')
async function render() {
  wrapper = mount(SetupView, {
    global: {
      plugins: [ElementPlus, i18n],
      stubs: { FeishuRegistrationDialog: FeishuStub, WecomProvisionDialog: WecomStub, RouterLink: { template: '<a><slot /></a>' } },
    },
  })
  await flushPromises()
}
async function scan(name = 'Weekly Bot') {
  await wrapper.get('[data-test="bot-name"]').setValue(name)
  await scanButton().trigger('click')
  await flushPromises()
}

beforeEach(() => {
  setActivePinia(createPinia())
  vi.resetAllMocks()
  vi.restoreAllMocks()
  useAuthStore().user = { id: 'u', role: 'platform_admin', display_name: 'Admin', team_id: null } as never
  vi.mocked(onboarding.status).mockResolvedValue(status)
  vi.mocked(onboarding.complete).mockResolvedValue({ completed_at: 'x' })
  vi.mocked(settings.defaults).mockResolvedValue({ wecom_qr_provisioning_enabled: true } as never)
  vi.mocked(runtimeNodes.list).mockResolvedValue([{ id: 'n1', online: true, workspace_root: '/home/demo/CoreMan', capabilities: ready }] as never)
  vi.mocked(relays.list).mockResolvedValue({ items: [{ id: 'r1', runtime_node_id: 'n1', unavailable_reason: null, effective_models: ['sonnet'] }] } as never)
  vi.mocked(relays.models).mockResolvedValue({ models: ['sonnet'], default: 'sonnet' } as never)
  vi.mocked(catalog.list).mockResolvedValue([] as never)
  vi.mocked(bots.validate).mockResolvedValue({ valid: true })
  vi.mocked(bots.create).mockResolvedValue({ id: 'b1' } as never)
  error = vi.spyOn(ElMessage, 'error').mockReturnValue({ close: () => {} })
  warning = vi.spyOn(ElMessage, 'warning').mockReturnValue({ close: () => {} })
})
afterEach(() => { wrapper.unmount() })

it('stays in the guide when skipping is cancelled', async () => {
  const confirm = vi.spyOn(ElMessageBox, 'confirm').mockRejectedValue('cancel')
  await render()
  expect(skipButton().text()).toBe(t('onboarding.skip'))
  await skipButton().trigger('click')
  await flushPromises()
  expect(confirm.mock.calls[0][0]).toBe(t('onboarding.skipConfirm'))
  expect(onboarding.complete).not.toHaveBeenCalled()
  expect(push).not.toHaveBeenCalled()
})

it('finishes the guide and goes home once skipping is confirmed', async () => {
  vi.spyOn(ElMessageBox, 'confirm').mockResolvedValue('confirm' as never)
  await render()
  await skipButton().trigger('click')
  await flushPromises()
  expect(onboarding.complete).toHaveBeenCalledTimes(1)
  expect(push).toHaveBeenCalledWith({ name: 'home' })
})

it('creates the first employee through a WeCom scan', async () => {
  await render()
  expect(wecomOption().element.disabled).toBe(false)
  await wecomOption().setValue()
  await scan()
  expect(vi.mocked(bots.validate).mock.calls[0][0]).toMatchObject({ platform: 'wecom', name: 'Weekly Bot' })
  expect(shown(WecomStub)).toBe(true)
  expect(shown(FeishuStub)).toBe(false)
  expect(wrapper.text()).not.toContain(t('onboarding.bot.wecomHint'))
  wrapper.findComponent(WecomStub).vm.$emit('succeeded', { id: 'prov-1' })
  await flushPromises()
  const created = vi.mocked(bots.create).mock.calls[0][0]
  expect(created).toMatchObject({ platform: 'wecom', name: 'Weekly Bot', credentials: {}, wecom_provision_id: 'prov-1' })
  expect(created).not.toHaveProperty('feishu_registration_id')
  expect(shown(WecomStub)).toBe(false)
  // 扫码建出的机器人默认只有本人能用，建好后要说明怎么开放。
  expect(wrapper.text()).toContain(t('onboarding.bot.wecomHint'))
})

it('does not open the scan when the configuration is rejected', async () => {
  vi.mocked(bots.validate).mockRejectedValueOnce(new ApiError(422, 422, '工作目录不可用'))
  await render()
  await scan()
  expect(error).toHaveBeenCalledWith('工作目录不可用')
  expect(bots.validate).toHaveBeenCalledTimes(1)
  expect(shown(FeishuStub)).toBe(false)
  expect(bots.create).not.toHaveBeenCalled()
  // 问题解决后可以原地再点。
  await scanButton().trigger('click')
  await flushPromises()
  expect(shown(FeishuStub)).toBe(true)
})

it.each([
  ['feishu', () => FeishuStub],
  ['wecom', () => WecomStub],
] as const)('says why the employee could not be created and lets the member scan again (%s)', async (platform, dialog) => {
  const stub = dialog()
  vi.mocked(bots.create).mockRejectedValueOnce(new ApiError(422, 422, '应用凭证校验失败'))
  await render()
  if (platform === 'wecom') await wecomOption().setValue()
  await scan()
  wrapper.findComponent(stub).vm.$emit('succeeded', { id: 'reg-1' })
  await flushPromises()
  expect(error).toHaveBeenCalledWith('应用凭证校验失败')
  expect(shown(stub)).toBe(false)
  expect(wrapper.text()).not.toContain(t('onboarding.bot.connecting'))
  expect(wrapper.text()).not.toContain(t('onboarding.bot.wecomHint'))
  expect(scanButton().attributes('disabled')).toBeUndefined()
  await scanButton().trigger('click')
  await flushPromises()
  expect(shown(stub)).toBe(true)
})

it('asks for a name before doing anything', async () => {
  await render()
  await scan('   ')
  expect(error).toHaveBeenCalledWith(t('login.required', { field: t('onboarding.bot.name') }))
  expect(bots.validate).not.toHaveBeenCalled()
  expect(shown(FeishuStub)).toBe(false)
})

it.each([
  ['no online node has a signed-in CLI', () => vi.mocked(runtimeNodes.list).mockResolvedValue([
    { id: 'n1', online: true, workspace_root: '/home/demo/CoreMan', capabilities: { claude: { installed: true, login: 'required' } } },
  ] as never)],
  ['the signed-in node is offline', () => vi.mocked(runtimeNodes.list).mockResolvedValue([
    { id: 'n1', online: false, workspace_root: '/home/demo/CoreMan', capabilities: ready },
  ] as never)],
  ['the only backend belongs to another node', () => vi.mocked(relays.list).mockResolvedValue({ items: [
    { id: 'r1', runtime_node_id: 'n2', unavailable_reason: null, effective_models: ['sonnet'] },
  ] } as never)],
  ['the backend offers no model', () => vi.mocked(relays.list).mockResolvedValue({ items: [
    { id: 'r1', runtime_node_id: 'n1', unavailable_reason: null, effective_models: [] },
  ] } as never)],
  ['the node has no usable backend', () => vi.mocked(relays.list).mockResolvedValue({ items: [
    { id: 'r1', runtime_node_id: 'n1', unavailable_reason: 'not_installed', effective_models: ['sonnet'] },
  ] } as never)],
])('says there is no usable runtime when %s', async (_why, arrange) => {
  arrange()
  await render()
  await scan()
  expect(warning).toHaveBeenCalledWith(t('onboarding.bot.noRuntime'))
  expect(bots.validate).not.toHaveBeenCalled()
  expect(shown(FeishuStub)).toBe(false)
})

it('offers only Feishu when the platform settings cannot be read', async () => {
  vi.mocked(settings.defaults).mockRejectedValue(new Error('Network Error'))
  await render()
  expect(wecomOption().element.disabled).toBe(true)
  await scan()
  expect(shown(FeishuStub)).toBe(true)
})
