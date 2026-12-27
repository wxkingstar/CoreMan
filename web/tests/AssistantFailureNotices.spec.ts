import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import ElementPlus, { ElMessage, ElMessageBox } from 'element-plus'
import { createPinia, setActivePinia } from 'pinia'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type { Component } from 'vue'

vi.mock('@/api/myAssistant', async (original) => ({
  ...(await original<typeof import('@/api/myAssistant')>()),
  myAssistant: {
    overview: vi.fn(), shift: vi.fn(), setWatch: vi.fn(), pause: vi.fn(), reset: vi.fn(), purge: vi.fn(),
    settings: vi.fn(), changeMessageRange: vi.fn(), deprovision: vi.fn(), importArchive: vi.fn(), exportArchive: vi.fn(),
  },
}))
vi.mock('@/api/assistantsAdmin', () => ({
  assistantsAdmin: { list: vi.fn(), deprovision: vi.fn(), extensions: vi.fn(), prepare: vi.fn(), publish: vi.fn(), revoke: vi.fn() },
}))
vi.mock('@/utils/download', () => ({ saveBlob: vi.fn() }))
// 分区有自己的用例，这里只看页头和各自的失败提示。
vi.mock('@/components/assistant/AssistantBoard.vue', () => ({ default: { template: '<div />' } }))

import { assistantsAdmin, type AssistantRow, type ExtensionTarget } from '@/api/assistantsAdmin'
import { ApiError } from '@/api/client'
import { myAssistant, type AssistantOverview, type AssistantPrefs, type ImportPlan } from '@/api/myAssistant'
import AssistantExtensions from '@/components/AssistantExtensions.vue'
import AssistantSettings from '@/components/assistant/AssistantSettings.vue'
import AssistantTransfer from '@/components/assistant/AssistantTransfer.vue'
import { i18n } from '@/i18n'
import { saveBlob } from '@/utils/download'
import AssistantsView from '@/views/AssistantsView.vue'
import MyAssistantView from '@/views/MyAssistantView.vue'

const REASON = '助理正在换运行时，稍后再试'
const failure = () => new ApiError(409, 409, REASON)
let wrapper: VueWrapper
async function render(component: Component, props = {}) {
  wrapper = mount(component, { props, attachTo: document.body, global: { plugins: [ElementPlus, i18n], stubs: { AssistantAccessLog: true } } })
  await flushPromises()
}
const at = (name: string) => document.body.querySelector<HTMLElement>(`[data-test="${name}"]`)
async function press(name: string) { at(name)!.click(); await flushPromises() }
/** 失败时只有后端给的原因，不能同时冒出「已完成」。 */
function onlyTheReason() {
  expect(vi.mocked(ElMessage.error).mock.calls).toEqual([[REASON]])
  expect(ElMessage.success).not.toHaveBeenCalled()
}

beforeEach(() => {
  setActivePinia(createPinia())
  window.history.replaceState(null, '', '/my-assistant')
  for (const api of [...Object.values(myAssistant), ...Object.values(assistantsAdmin)]) vi.mocked(api as () => unknown).mockReset()
  vi.mocked(saveBlob).mockReset()
  for (const kind of ['success', 'warning', 'error'] as const) vi.spyOn(ElMessage, kind).mockReturnValue({ close: () => {} })
})
afterEach(() => { wrapper.unmount(); document.body.innerHTML = ''; vi.restoreAllMocks() })

describe('my assistant', () => {
  const overview: AssistantOverview = {
    exists: true, bot_id: 'b1', name: '个人助理', state: 'active', runtime: { name: 'pool-1', online: true }, paused: false, paused_reason: null,
    on_shift: true, always_on: false, shift_override: null, shift_override_until: null, cold_start: { state: 'done', step: null, outcome: null }, turns: { today: 3, budget: 50 },
    watch_enabled: true, watch: { state: 'polling', last_ok_at: null, last_error: null },
    lifecycle: null, content_locked: false, approval_system: { name: null, url: null },
  }
  beforeEach(() => { vi.mocked(myAssistant.overview).mockResolvedValue(overview) })

  // 没停成却以为停了，助理其实还在看消息：要说原因，开关也得留在原来的位置，并且能马上再试。
  it.each([
    { api: 'pause', button: 'assistant-pause', sent: [true] },
    { api: 'setWatch', button: 'assistant-watch', sent: [false] },
    { api: 'shift', button: 'shift-off', sent: ['off'] },
  ] as const)('says why it did not work and stays as it was: $api', async ({ api, button, sent }) => {
    vi.mocked(myAssistant[api]).mockRejectedValue(failure())
    await render(MyAssistantView)
    await press(button)
    expect(vi.mocked(myAssistant[api]).mock.calls).toEqual([sent])
    onlyTheReason()
    expect(at('assistant-state')!.textContent?.trim()).toBe('可用')
    expect(at('assistant-pause')!.classList).toContain('is-checked')
    expect(at('assistant-watch')!.classList).toContain('is-checked')
    expect(at('shift-state')!.textContent?.trim()).toBe('在班')
    await press(button)
    expect(myAssistant[api]).toHaveBeenCalledTimes(2)
  })

  it.each([
    { api: 'reset', button: 'reset-confirm' },
    { api: 'purge', button: 'assistant-purge' },
  ] as const)('keeps the dialog open and says why when clearing fails: $api', async ({ api, button }) => {
    vi.spyOn(ElMessageBox, 'prompt').mockResolvedValue({ value: '个人助理', action: 'confirm' } as never)
    vi.mocked(myAssistant[api]).mockRejectedValue(failure())
    await render(MyAssistantView)
    await press('assistant-reset')
    await press(button)
    expect(myAssistant[api]).toHaveBeenCalledTimes(1)
    onlyTheReason()
    expect(at('reset-dialog')!.closest<HTMLElement>('.el-overlay')!.style.display).not.toBe('none')
    expect(myAssistant.overview).toHaveBeenCalledTimes(1)
    await press(button)
    expect(myAssistant[api]).toHaveBeenCalledTimes(2)
  })
})

describe('assistant settings', () => {
  const prefs: AssistantPrefs = {
    timezone: 'Asia/Shanghai', always_on: true, work_start: '09:30', work_end: '19:00', workdays: [1, 2, 3, 4, 5],
    focus_chats: [], chat_scope: 'all', ignored_chats: [], managed_chats: [],
    digest_times: ['09:00'], quiet_enabled: true, quiet_start: '22:00', quiet_end: '08:00',
    daily_turn_budget: null, platform_daily_turn_budget: 200, effective_daily_turn_budget: 200,
    limits: { focus_chats: 5, ignored_chats: 200, managed_chats: 200, budget_min: 10 }, locked: false,
    authorization: { message_range: 'all', status: 'connected', enforced: true },
    on_shift: true, shift_override: null, shift_override_until: null, cold_start: 'done', today: '2026-11-13', quiet_now: false,
  }
  beforeEach(async () => {
    vi.mocked(myAssistant.settings).mockResolvedValue(prefs)
    await render(AssistantSettings, { name: '个人助理', runtime: 'pool-1' })
  })

  it('says why the message range could not be changed and offers no authorization link', async () => {
    vi.spyOn(ElMessageBox, 'confirm').mockResolvedValue('confirm' as never)
    vi.mocked(myAssistant.changeMessageRange).mockRejectedValue(failure())
    await wrapper.get('[data-test="message-range"] input[value="p2p"]').setValue(true)
    await press('change-range')
    expect(myAssistant.changeMessageRange).toHaveBeenCalledWith('p2p')
    onlyTheReason()
    expect(at('range-link')).toBeNull()
    // 旧授权还在用，不能显示成没连上。
    expect(at('range-not-connected')).toBeNull()
    await press('change-range')
    expect(myAssistant.changeMessageRange).toHaveBeenCalledTimes(2)
  })

  it('says why it could not be shut down and does not report it as gone', async () => {
    vi.spyOn(ElMessageBox, 'prompt').mockResolvedValue({ value: '个人助理', action: 'confirm' } as never)
    vi.mocked(myAssistant.deprovision).mockRejectedValue(failure())
    await press('deprovision')
    expect(myAssistant.deprovision).toHaveBeenCalledTimes(1)
    onlyTheReason()
    expect(wrapper.emitted('deprovisioned')).toBeUndefined()
  })
})

describe('assistant extensions', () => {
  const candidate = { id: 'candidate', files: ['SKILL.md'], digest: 'a'.repeat(64), size: 123, tools: [], background: false }
  const target: ExtensionTarget = {
    skill_id: 'skill', system_key: null, kind: 'git', name: 'demo-skill', revision: 4, problem: null, release: { ...candidate, id: 'old', valid: true },
  }
  beforeEach(() => {
    vi.mocked(assistantsAdmin.extensions).mockResolvedValue({ targets: [target] })
    vi.mocked(assistantsAdmin.prepare).mockResolvedValue(candidate)
  })

  it('shows why the list could not be loaded and loads it on retry', async () => {
    vi.mocked(assistantsAdmin.extensions).mockRejectedValueOnce(failure())
    await render(AssistantExtensions)
    expect(document.body.textContent).toContain(REASON)
    expect(document.body.textContent).not.toContain('demo-skill')
    const retry = [...document.body.querySelectorAll<HTMLElement>('button')].find(el => el.textContent?.trim() === i18n.global.t('workspace.retry'))
    retry!.click(); await flushPromises()
    expect(document.body.textContent).toContain('demo-skill')
    expect(document.body.textContent).not.toContain(REASON)
  })

  it('says why a version could not be prepared and stays on the form', async () => {
    vi.mocked(assistantsAdmin.prepare).mockRejectedValueOnce(failure())
    await render(AssistantExtensions)
    await press('select'); await press('prepare')
    onlyTheReason()
    expect(at('publish')).toBeNull()
    await press('prepare')
    expect(at('publish')).not.toBeNull()
  })

  it('says why a version could not be published and keeps it ready to publish', async () => {
    vi.mocked(assistantsAdmin.publish).mockRejectedValue(failure())
    await render(AssistantExtensions)
    await press('select'); await press('prepare'); await press('publish')
    expect(assistantsAdmin.publish).toHaveBeenCalledTimes(1)
    onlyTheReason()
    expect(document.body.textContent).toContain(candidate.digest)
    await press('publish')
    expect(assistantsAdmin.publish).toHaveBeenCalledTimes(2)
  })

  it('says why a release could not be revoked and keeps it listed', async () => {
    vi.spyOn(ElMessageBox, 'confirm').mockResolvedValue('confirm' as never)
    vi.mocked(assistantsAdmin.revoke).mockRejectedValue(failure())
    await render(AssistantExtensions)
    await press('revoke')
    expect(assistantsAdmin.revoke).toHaveBeenCalledWith('old')
    onlyTheReason()
    expect(assistantsAdmin.extensions).toHaveBeenCalledTimes(1)
    await press('revoke')
    expect(assistantsAdmin.revoke).toHaveBeenCalledTimes(2)
  })
})

describe('importing and exporting', () => {
  const plan: ImportPlan = { dry_run: true, digest: 'd'.repeat(64), ignored: 0, create: [{ path: '人/李四' }], overwrite: [], skip: [], followups: { create: 0, skip: [] } }

  it('says why a file could not be previewed and drops the earlier plan', async () => {
    vi.mocked(myAssistant.importArchive).mockResolvedValueOnce(plan).mockRejectedValue(failure())
    await render(AssistantTransfer)
    await press('import-open')
    const input = at('import-file') as HTMLInputElement
    Object.defineProperty(input, 'files', { configurable: true, value: [new File(['zip'], 'notes.zip')] })
    input.dispatchEvent(new Event('change')); await flushPromises()
    await press('import-preview')
    expect(at('import-plan')).not.toBeNull()
    await press('import-preview')
    onlyTheReason()
    // 清单作废后不能还留着「确认导入」。
    expect(at('import-confirm')).toBeNull()
  })

  it('says why the export failed and saves nothing', async () => {
    vi.mocked(myAssistant.exportArchive).mockRejectedValue(failure())
    await render(AssistantTransfer)
    await press('export')
    onlyTheReason()
    expect(saveBlob).not.toHaveBeenCalled()
    await press('export')
    expect(myAssistant.exportArchive).toHaveBeenCalledTimes(2)
  })
})

describe('assistants of everyone', () => {
  const row = {
    bot_id: 'b1', state: 'active', enabled: true, created_at: '2026-11-10T00:00:00Z', owner: { id: 'u1', login_name: 'demo', display_name: '张三' },
    relay: null, node: null, lifecycle: null, on_shift: true, cold_start: null, directories_pending_removal: 0, watch: null, turns: null,
    inbox_pending: 0, jobs_active: 0, last_non_owner_access_at: null,
  } as AssistantRow

  it('shows why the list could not be loaded instead of claiming nobody has one', async () => {
    vi.mocked(assistantsAdmin.list).mockRejectedValue(failure())
    await render(AssistantsView)
    expect(wrapper.text()).toContain(REASON)
    expect(wrapper.text()).not.toContain(i18n.global.t('assistant.admin.empty'))
  })

  it('says why an assistant could not be shut down and leaves it in the list', async () => {
    vi.mocked(assistantsAdmin.list).mockResolvedValue({ items: [row] })
    vi.mocked(assistantsAdmin.deprovision).mockRejectedValue(failure())
    vi.spyOn(ElMessageBox, 'prompt').mockResolvedValue({ value: 'demo', action: 'confirm' } as never)
    await render(AssistantsView)
    await press('deprovision-b1')
    expect(assistantsAdmin.deprovision).toHaveBeenCalledWith('b1')
    onlyTheReason()
    expect(wrapper.text()).toContain('张三 (demo)')
    expect(at('deprovision-b1')).not.toBeNull()
  })
})
