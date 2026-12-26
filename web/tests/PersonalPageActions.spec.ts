import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import ElementPlus, { ElMessage, ElMessageBox } from 'element-plus'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

vi.mock('qrcode', () => ({ default: { toDataURL: vi.fn() } }))
vi.mock('@/api/personalCredentials', () => ({
  personalCredentials: { items: vi.fn(), bots: vi.fn(), updateItem: vi.fn(), setBots: vi.fn(), removeItem: vi.fn(), rename: vi.fn() },
}))
vi.mock('@/api/wecomBinding', () => ({
  wecomBinding: { get: vi.fn(), startScan: vi.fn(), pollScan: vi.fn(), cancelScan: vi.fn(), update: vi.fn(), check: vi.fn(), renewed: vi.fn(), unbind: vi.fn() },
}))
vi.mock('@/api/myAssistant', async (original) => ({
  ...(await original<typeof import('@/api/myAssistant')>()),
  myAssistant: { overview: vi.fn(), reset: vi.fn() },
}))
// 分区换成挂载时取一次数的替身：看「从现在开始」之后有没有重新取。
const fetched = vi.hoisted(() => vi.fn())
const pane = vi.hoisted(() => (name: string) => ({ default: { template: '<div />', mounted: () => fetched(name) } }))
vi.mock('@/components/assistant/AssistantBoard.vue', () => pane('board'))
vi.mock('@/components/assistant/AssistantFollowups.vue', () => pane('followups'))
vi.mock('@/components/assistant/AssistantJobs.vue', () => pane('jobs'))
vi.mock('@/components/assistant/AssistantNotes.vue', () => pane('notes'))
vi.mock('@/components/assistant/AssistantRecent.vue', () => pane('recent'))
vi.mock('@/components/assistant/AssistantSettings.vue', () => pane('settings'))

import QRCode from 'qrcode'
import { ApiError } from '@/api/client'
import { myAssistant, type AssistantOverview } from '@/api/myAssistant'
import { personalCredentials, type CredentialItem } from '@/api/personalCredentials'
import { wecomBinding, type ScanSession, type WecomBinding } from '@/api/wecomBinding'
import { i18n } from '@/i18n'
import MyAssistantView from '@/views/MyAssistantView.vue'
import MyCredentialsView from '@/views/MyCredentialsView.vue'
import MyWecomView from '@/views/MyWecomView.vue'

const t = i18n.global.t
let wrapper: VueWrapper
let error: ReturnType<typeof vi.spyOn>
let success: ReturnType<typeof vi.spyOn>
const el = (name: string) => document.querySelector<HTMLElement>(`[data-test="${name}"]`)
const click = async (name: string) => { el(name)!.click(); await flushPromises() }
async function render(view: typeof MyCredentialsView | typeof MyWecomView | typeof MyAssistantView) {
  wrapper = mount(view, { global: { plugins: [ElementPlus, i18n] }, attachTo: document.body })
  await flushPromises()
}

beforeEach(() => {
  vi.restoreAllMocks()
  error = vi.spyOn(ElMessage, 'error').mockReturnValue({ close: () => {} })
  success = vi.spyOn(ElMessage, 'success').mockReturnValue({ close: () => {} })
})
afterEach(() => { wrapper.unmount(); vi.useRealTimers(); document.body.innerHTML = '' })

describe('my credentials', () => {
  const api = vi.mocked(personalCredentials)
  const at = '2026-10-03T01:00:00Z'
  const binding = (id: string, name: string, key = 'DEMO_PIN') => ({ bot_id: id, bot_name: name, env_key: key, last_used_at: null })
  const shared: CredentialItem = {
    id: 'c1', env_key: 'DEMO_PIN', label: '公用 PIN', secret: true, value: null, updated_at: at, last_used_at: null,
    bindings: [binding('b1', '周报助手'), binding('b2', '运营助手', 'OPS_PIN')],
  }
  const single: CredentialItem = { ...shared, id: 'c2', env_key: 'DEMO_USER', label: '账号', bindings: [binding('b1', '周报助手', 'DEMO_USER')] }
  const picker = (id: string) => wrapper.findAllComponents({ name: 'ElSelect' }).find((c) => c.attributes('data-test') === `bots-${id}`)!

  beforeEach(() => {
    api.items.mockReset().mockResolvedValue([shared, single])
    api.bots.mockReset().mockResolvedValue([{ id: 'b1', name: '周报助手', platform: 'feishu' }, { id: 'b2', name: '运营助手', platform: 'feishu' }, { id: 'b3', name: '没绑的助手', platform: 'feishu' }] as never)
    api.removeItem.mockReset().mockResolvedValue(null)
    for (const fn of [api.updateItem, api.setBots, api.rename]) fn.mockReset()
  })

  it.each(['cancel', 'close'])('keeps the credential when the deletion is cancelled (%s)', async (reason) => {
    const confirm = vi.spyOn(ElMessageBox, 'confirm').mockRejectedValue(reason)
    await render(MyCredentialsView)
    await click('delete-c1')
    // 删掉就取不回来：确认框要写清删的是哪一条。
    expect(confirm.mock.calls[0][0]).toBe(t('myCredentials.confirmDelete', { label: '公用 PIN', key: 'DEMO_PIN' }))
    expect(api.removeItem).not.toHaveBeenCalled()
    expect(error).not.toHaveBeenCalled()
    expect(success).not.toHaveBeenCalled()
  })

  it('names every AI employee affected by updating a shared credential', async () => {
    const prompt = vi.spyOn(ElMessageBox, 'prompt').mockRejectedValue('cancel')
    await render(MyCredentialsView)
    await click('update-c1')
    expect(prompt.mock.calls[0][0]).toBe(t('myCredentials.updatePrompt') + t('myCredentials.updateShared', { bots: '周报助手、运营助手' }))
    await click('update-c2')
    expect(prompt.mock.calls[1][0]).toBe(t('myCredentials.updatePrompt'))
    expect(api.updateItem).not.toHaveBeenCalled()
  })

  it('shows the variable name only where an AI employee uses a different one', async () => {
    await render(MyCredentialsView)
    expect(wrapper.findAll('.alias').map((line) => line.text())).toEqual([t('myCredentials.alias', { bot: '运营助手', key: 'OPS_PIN' })])
  })

  it('accepts a new name of 1 to 50 characters only', async () => {
    const prompt = vi.spyOn(ElMessageBox, 'prompt').mockRejectedValue('cancel')
    await render(MyCredentialsView)
    await click('rename-c1')
    const options = prompt.mock.calls[0][2] as { inputValidator: (value: string) => boolean; inputErrorMessage: string }
    expect(options.inputErrorMessage).toBe(t('myCredentials.renameInvalid'))
    expect(['', '   ', '名'.repeat(51)].map((v) => options.inputValidator(v))).toEqual([false, false, false])
    expect(['名', ` ${'名'.repeat(50)} `].map((v) => options.inputValidator(v))).toEqual([true, true])
  })

  it('shows why updating, renaming or deleting failed', async () => {
    vi.spyOn(ElMessageBox, 'confirm').mockResolvedValue('confirm' as never)
    vi.spyOn(ElMessageBox, 'prompt').mockResolvedValue({ value: 'x', action: 'confirm' } as never)
    api.updateItem.mockRejectedValue(new ApiError(422, 422, '内容太长'))
    api.rename.mockRejectedValue(new ApiError(409, 409, '名称重复'))
    api.removeItem.mockRejectedValue(new ApiError(404, 404, '凭证不存在'))
    await render(MyCredentialsView)
    for (const name of ['update-c1', 'rename-c1', 'delete-c1']) await click(name)
    expect(error.mock.calls.map((call: unknown[]) => call[0])).toEqual(['内容太长', '名称重复', '凭证不存在'])
    expect(success).not.toHaveBeenCalled()
  })

  it('shows why the AI employees could not be changed and keeps the previous selection', async () => {
    api.setBots.mockRejectedValue(new ApiError(403, 403, '你不能使用这个 AI 员工'))
    await render(MyCredentialsView)
    ;(picker('c2') as unknown as { vm: { $emit: (event: string, ids: string[]) => void } }).vm.$emit('update:modelValue', ['b1', 'b2'])
    await flushPromises()
    expect(api.setBots).toHaveBeenCalledWith('c2', ['b1', 'b2'])
    expect(error).toHaveBeenCalledWith('你不能使用这个 AI 员工')
    expect(success).not.toHaveBeenCalled()
    expect(picker('c2').props('modelValue')).toEqual(['b1'])
  })
})

describe('my WeCom', () => {
  const api = vi.mocked(wecomBinding)
  const scan = (over: Partial<ScanSession> = {}): ScanSession => ({
    status: 'pending', url: 'https://example.com/scan?s=demo', upstream_status: 'init', expires_at: '2026-09-19T08:05:00Z', error: null, retry_after: 3, ...over,
  })
  const unbound = (over: Partial<WecomBinding> = {}): WecomBinding => ({
    status: 'unbound', enabled: false, authorization_level: 'readonly', wecom_bot_id: null, bot_name: null, authorizer_name: null,
    bound_at: null, verified_at: null, next_expiry: null, error: null, capabilities: [], retention_notice: '', scan: null,
    identity_linked: true, auth_ttl_days: 7, ...over,
  })
  const bound = (over: Partial<WecomBinding> = {}) => unbound({
    status: 'bound', enabled: true, wecom_bot_id: 'demo-bot', bot_name: '示例助理', bound_at: '2026-09-10T02:00:00Z', ...over,
  })

  beforeEach(() => {
    // 轮询由用例推进，不等真实时间。
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
    for (const fn of Object.values(api)) vi.mocked(fn).mockReset()
    vi.mocked(QRCode.toDataURL).mockReset().mockResolvedValue('data:image/png;base64,qr' as never)
  })

  it('does not start a new scan when rebinding is cancelled', async () => {
    const confirm = vi.spyOn(ElMessageBox, 'confirm').mockRejectedValue('cancel')
    api.get.mockResolvedValue(bound())
    api.startScan.mockResolvedValue(bound({ scan: scan() }))
    await render(MyWecomView)
    await click('rebind')
    expect(confirm).toHaveBeenCalledTimes(1)
    expect(api.startScan).not.toHaveBeenCalled()
    expect(el('bind-qr')).toBeNull()
  })

  it('reports the binding that completed just as the dialog was closed', async () => {
    api.get.mockResolvedValue(unbound())
    api.startScan.mockResolvedValue(unbound({ scan: scan() }))
    api.cancelScan.mockResolvedValue(bound({ scan: scan({ status: 'succeeded', url: null, upstream_status: null }) }))
    await render(MyWecomView)
    await click('scan')
    expect(el('bind-qr')).not.toBeNull()
    wrapper.findComponent({ name: 'ElDialog' }).vm.$emit('close')
    await flushPromises()
    expect(api.cancelScan).toHaveBeenCalledTimes(1)
    expect(wrapper.get('[data-test="bot-name"]').text()).toBe('示例助理')
    expect(success).toHaveBeenCalledTimes(1)
    expect(success).toHaveBeenCalledWith(t('myWecom.boundSuccess'))
  })

  it('does not claim success when closing the dialog really cancels the scan', async () => {
    api.get.mockResolvedValue(unbound())
    api.startScan.mockResolvedValue(unbound({ scan: scan() }))
    api.cancelScan.mockResolvedValue(unbound({ scan: scan({ status: 'cancelled', url: null, upstream_status: null }) }))
    await render(MyWecomView)
    await click('scan')
    wrapper.findComponent({ name: 'ElDialog' }).vm.$emit('close')
    await flushPromises()
    expect(api.cancelScan).toHaveBeenCalledTimes(1)
    expect(success).not.toHaveBeenCalled()
    expect(el('scan')).not.toBeNull()
  })

  it('says the identity is being verified after the phone confirmation', async () => {
    api.get.mockResolvedValue(unbound())
    api.startScan.mockResolvedValue(unbound({ scan: scan() }))
    api.pollScan.mockResolvedValue(unbound({ scan: scan({ upstream_status: 'success' }) }))
    await render(MyWecomView)
    await click('scan')
    await vi.advanceTimersByTimeAsync(3000)
    await flushPromises()
    expect(el('bind-progress')?.textContent?.trim()).toBe(t('myWecom.scan.verifying'))
  })
})

describe('my assistant', () => {
  const overview: AssistantOverview = {
    exists: true, bot_id: 'b1', name: '个人助理', state: 'active', runtime: { name: 'pool-1', online: true }, paused: false, paused_reason: null,
    on_shift: true, always_on: false, shift_override: null, shift_override_until: null, cold_start: { state: 'done', step: null, outcome: null },
    turns: { today: 3, budget: 50 }, watch_enabled: true, watch: null, lifecycle: null, content_locked: false, approval_system: { name: null, url: null },
  } as AssistantOverview

  it('loads the open section again after starting fresh', async () => {
    window.history.replaceState(null, '', '/my-assistant?tab=followups')
    vi.mocked(myAssistant.overview).mockReset().mockResolvedValue(overview)
    vi.mocked(myAssistant.reset).mockReset().mockResolvedValue({ followups: 5, jobs: 2, approvals: 1, inbox: 7, reports: 0, gaps: 3 })
    fetched.mockClear()
    await render(MyAssistantView)
    expect(fetched.mock.calls).toEqual([['followups']])
    await click('assistant-reset')
    await click('reset-confirm')
    expect(myAssistant.reset).toHaveBeenCalledTimes(1)
    // 清掉的事项不能还留在眼前：当前分区重新取一次，也还停在这个分区。
    expect(fetched.mock.calls).toEqual([['followups'], ['followups']])
  })
})
