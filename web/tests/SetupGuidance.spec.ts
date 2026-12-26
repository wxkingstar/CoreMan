import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import ElementPlus, { ElMessage } from 'element-plus'
import { createPinia, setActivePinia } from 'pinia'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { bots, catalog, relays, settings } from '@/api/admin'
import { ApiError } from '@/api/client'
import { onboarding, type OnboardingStatus } from '@/api/onboarding'
import { runtimeNodes } from '@/api/runtimeNodes'
import { i18n } from '@/i18n'
import { useAuthStore } from '@/stores/auth'
import SetupView from '@/views/SetupView.vue'

vi.mock('vue-router', () => ({ useRouter: () => ({ push: vi.fn() }) }))
vi.mock('@/api/onboarding', () => ({ onboarding: { status: vi.fn(), complete: vi.fn() } }))
vi.mock('@/api/runtimeNodes', () => ({ runtimeNodes: { createLink: vi.fn(), list: vi.fn() } }))
vi.mock('@/api/admin', () => ({
  bots: { validate: vi.fn(), create: vi.fn() },
  relays: { list: vi.fn(), models: vi.fn() },
  catalog: { list: vi.fn() },
  settings: { defaults: vi.fn() },
}))

const t = i18n.global.t
const MINUTE = 60 * 1000
const COMMAND = "curl -fsSL 'https://coreman.example.com/install/demo' | sh"
const NODE = { id: 'n1', name: 'My Mac', online: true, providers: { claude: { installed: true, login: 'ready' as const } } }

function fresh(): OnboardingStatus {
  return {
    completed_at: null, public_base_url: window.location.origin, deployment: 'standard',
    steps: { runtime: { done: false, nodes: [] }, bot: { done: false, bot: null }, first_message: { done: false, last: null } },
  }
}
function connectedBot(state = 'connected') {
  return { id: 'b1', name: 'Weekly bot', platform: 'feishu' as const, connection_state: state, heartbeat_at: null }
}

let page: VueWrapper | undefined
/** 后端当前返回的引导进度；用例直接改它，下一次轮询就读到。 */
let current: OnboardingStatus

async function open(): Promise<VueWrapper> {
  page = mount(SetupView, {
    global: {
      plugins: [ElementPlus, i18n],
      stubs: {
        FeishuRegistrationDialog: { name: 'FeishuRegistrationDialog', emits: ['succeeded'], template: '<div />' },
        WecomProvisionDialog: true,
        RouterLink: { template: '<a><slot /></a>' },
      },
    },
  })
  await flushPromises()
  return page
}

/** 时钟直接拨过去，再等下一次轮询（每 3 秒）把页面刷新。 */
async function pass(ms: number): Promise<void> {
  vi.setSystemTime(Date.now() + ms - 3000)
  await vi.advanceTimersByTimeAsync(3000)
  await flushPromises()
}

const alerts = (wrapper: VueWrapper) => wrapper.findAll('.el-alert').map(a => a.text())
const toasts = () => [...document.querySelectorAll('.el-message')].map(m => m.textContent)

beforeEach(() => {
  setActivePinia(createPinia())
  vi.resetAllMocks()
  useAuthStore().user = { id: 'u', role: 'platform_admin', display_name: 'Admin', team_id: null } as never
  vi.mocked(settings.defaults).mockResolvedValue({ wecom_qr_provisioning_enabled: false } as never)
  current = fresh()
  vi.mocked(onboarding.status).mockImplementation(async () => structuredClone(current))
  vi.mocked(runtimeNodes.createLink).mockResolvedValue({ command: COMMAND } as never)
})
afterEach(() => {
  page?.unmount()
  page = undefined
  ElMessage.closeAll()
  document.body.innerHTML = ''
  vi.useRealTimers()
  vi.unstubAllGlobals()
  Reflect.deleteProperty(navigator, 'clipboard')
})

describe('access address', () => {
  it('warns when the browser address differs from the configured one, and says how to fix a quickstart', async () => {
    current.public_base_url = 'https://coreman.example.com/'
    current.deployment = 'quickstart'
    const wrapper = await open()
    const step = wrapper.findAll('.step')[0]
    expect(alerts(wrapper)).toEqual([
      t('onboarding.address.mismatch', { browser: window.location.origin, url: 'https://coreman.example.com' }),
    ])
    expect(step.text()).toContain(t('onboarding.address.quickstartFix'))
    expect(step.find('.el-tag').text()).toBe(t('onboarding.pending'))
    expect(step.text()).not.toContain(t('onboarding.address.ok', { url: 'https://coreman.example.com' }))
  })

  it('leaves the quickstart command out for a standard deployment', async () => {
    current.public_base_url = 'https://coreman.example.com'
    const wrapper = await open()
    expect(alerts(wrapper)).toHaveLength(1)
    expect(wrapper.text()).not.toContain(t('onboarding.address.quickstartFix'))
  })

  it('accepts the same address written with a trailing slash', async () => {
    current.public_base_url = `${window.location.origin}/`
    const wrapper = await open()
    const step = wrapper.findAll('.step')[0]
    expect(alerts(wrapper)).toEqual([])
    expect(step.text()).toContain(t('onboarding.address.ok', { url: window.location.origin }))
    expect(step.find('.el-tag').text()).toBe(t('onboarding.done'))
  })

  it.each([
    ['http://localhost:8080', true], ['http://127.0.0.1:8080', true], ['https://coreman.example.com', false],
  ])('explains that %s only reaches this machine: %s', async (address, shown) => {
    vi.stubGlobal('location', new URL(address))
    current.public_base_url = address
    const wrapper = await open()
    expect(wrapper.findAll('.step')[0].text().includes(t('onboarding.address.localhost'))).toBe(shown)
  })
})

describe('steps that got stuck', () => {
  beforeEach(() => { vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval', 'Date'] }) })

  it('says what to check when no runtime reports within five minutes of generating the command', async () => {
    const wrapper = await open()
    // 还没生成命令：等再久也不算没装上。
    await pass(10 * MINUTE)
    expect(alerts(wrapper)).toEqual([])
    await wrapper.get('[data-test="create-install-link"]').trigger('click')
    await flushPromises()
    await pass(5 * MINUTE)
    expect(alerts(wrapper)).toEqual([])
    expect(wrapper.text()).toContain(t('onboarding.runtime.waiting'))
    await pass(3000)
    expect(alerts(wrapper)).toEqual([t('onboarding.runtime.noHeartbeat')])
    // 晚到的上报一样算数，提醒随即收起。
    current.steps.runtime.nodes = [{ ...NODE, providers: { claude: { installed: true, login: 'required' } } }]
    await pass(3000)
    expect(alerts(wrapper)).toEqual([])
    expect(wrapper.text()).toContain('My Mac')
  })

  it('does not wait for a runtime when the command was never generated', async () => {
    vi.mocked(runtimeNodes.createLink).mockRejectedValueOnce(new ApiError(500, 500, '生成失败'))
    const wrapper = await open()
    await wrapper.get('[data-test="create-install-link"]').trigger('click')
    await flushPromises()
    await pass(10 * MINUTE)
    expect(alerts(wrapper)).toEqual([])
  })

  it('shows the connection state when the new employee is not connected within a minute', async () => {
    current.steps.runtime = { done: true, nodes: [NODE] }
    vi.mocked(runtimeNodes.list).mockResolvedValue([{
      id: 'n1', online: true, workspace_root: '/home/demo/CoreMan', capabilities: { claude: { installed: true, login: 'ready' } },
    }] as never)
    vi.mocked(relays.list).mockResolvedValue({ items: [{ id: 'r1', runtime_node_id: 'n1', unavailable_reason: null, effective_models: ['m1'] }] } as never)
    vi.mocked(relays.models).mockResolvedValue({ models: ['m1'], default: 'm1' } as never)
    vi.mocked(catalog.list).mockResolvedValue([])
    vi.mocked(bots.validate).mockResolvedValue({ valid: true })
    vi.mocked(bots.create).mockResolvedValue({ id: 'b1' } as never)
    const wrapper = await open()
    await wrapper.get('[data-test="bot-name"]').setValue('Weekly bot')
    await wrapper.get('[data-test="scan-create"]').trigger('click')
    await flushPromises()
    // 只扫了码、员工还没建出来：不开始计时。
    await pass(10 * MINUTE)
    expect(alerts(wrapper)).toEqual([])
    wrapper.getComponent({ name: 'FeishuRegistrationDialog' }).vm.$emit('succeeded', { id: 'reg-1' })
    await flushPromises()
    current.steps.bot.bot = connectedBot('auth_failed')
    await pass(MINUTE)
    expect(alerts(wrapper)).toEqual([])
    expect(wrapper.text()).toContain(t('onboarding.bot.connecting'))
    await pass(3000)
    expect(alerts(wrapper)).toEqual([t('onboarding.bot.connectFailed', { state: 'auth_failed' })])
    expect(wrapper.text()).not.toContain(t('onboarding.bot.connecting'))
    current.steps.bot = { done: true, bot: connectedBot() }
    await pass(3000)
    expect(alerts(wrapper)).toEqual([])
  })

  it('suggests checking who can see the employee when nobody writes to it for five minutes', async () => {
    current.steps.runtime = { done: true, nodes: [NODE] }
    current.steps.bot = { done: true, bot: connectedBot() }
    const wrapper = await open()
    await pass(5 * MINUTE)
    expect(alerts(wrapper)).toEqual([])
    expect(wrapper.text()).toContain(t('onboarding.message.waiting'))
    await pass(3000)
    expect(alerts(wrapper)).toEqual([t('onboarding.message.noMessage')])
    // 消息已经收到、还在回答：不再说没收到。
    current.steps.first_message.last = { status: 'running', error_code: null, error_message: null, request_at: null }
    await pass(3000)
    expect(alerts(wrapper)).toEqual([])
  })
})

describe('install command', () => {
  function clipboard(value: unknown) {
    Object.defineProperty(navigator, 'clipboard', { configurable: true, value })
  }
  async function generated(): Promise<VueWrapper> {
    const wrapper = await open()
    await wrapper.get('[data-test="create-install-link"]').trigger('click')
    await flushPromises()
    return wrapper
  }
  async function copy(wrapper: VueWrapper) {
    await wrapper.findAll('button').find(b => b.text() === t('onboarding.runtime.copy'))!.trigger('click')
    await flushPromises()
  }

  it('copies exactly the command on screen, reinstall flag included', async () => {
    const written: string[] = []
    clipboard({ writeText: async (text: string) => { written.push(text) } })
    await copy(await generated())
    expect(written).toEqual([`${COMMAND} -s -- --replace`])
    expect(toasts()).toEqual([t('common.copied')])
  })

  // 用 http 打开管理台时浏览器不给剪贴板；给了也可能被拒绝。
  it.each([
    ['refuses', { writeText: async () => { throw new Error('denied') } }],
    ['is missing', undefined],
  ])('asks to copy by hand when the clipboard %s', async (_, value) => {
    clipboard(value)
    const wrapper = await generated()
    await copy(wrapper)
    expect(toasts()).toEqual([t('runtimeNodes.copyManually')])
    expect(wrapper.get('[data-test="install-command"]').element).toHaveProperty('value', `${COMMAND} -s -- --replace`)
  })

  it.each([['name', 0], ['root', 1]] as const)('asks for the %s before generating', async (field, index) => {
    const wrapper = await open()
    await wrapper.findAll('.step')[1].findAll('input')[index].setValue('   ')
    await wrapper.get('[data-test="create-install-link"]').trigger('click')
    await flushPromises()
    expect(runtimeNodes.createLink).not.toHaveBeenCalled()
    expect(toasts()).toEqual([t('login.required', { field: t(`onboarding.runtime.${field}`) })])
    expect(wrapper.find('[data-test="install-command"]').exists()).toBe(false)
  })

  it('says why the link was not generated and lets the person try again', async () => {
    vi.mocked(runtimeNodes.createLink).mockRejectedValueOnce(new ApiError(409, 409, '同名节点已存在'))
    const wrapper = await generated()
    expect(toasts()).toEqual(['同名节点已存在'])
    expect(wrapper.find('[data-test="install-command"]').exists()).toBe(false)
    await wrapper.get('[data-test="create-install-link"]').trigger('click')
    await flushPromises()
    expect(wrapper.get('[data-test="install-command"]').element).toHaveProperty('value', `${COMMAND} -s -- --replace`)
  })
})
