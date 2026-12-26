import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import ElementPlus, { ElMessage } from 'element-plus'
import { createPinia, setActivePinia } from 'pinia'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { PROMPT_SEGMENTS, type AssistantPlatformSettings, type SettingsOut } from '@/api/types'

vi.mock('@/api/admin', () => ({ settings: { get: vi.fn(), update: vi.fn() }, bots: { list: vi.fn() } }))
vi.mock('@/components/AlertSettings.vue', () => ({ default: { template: '<div />' } }))
vi.mock('@/components/NotificationSettings.vue', () => ({ default: { template: '<div />' } }))
vi.mock('@/components/AssistantPlatformSettings.vue', () => ({ default: { template: '<div />' } }))

import { bots, settings } from '@/api/admin'
import { i18n } from '@/i18n'
import { useAuthStore } from '@/stores/auth'
import SettingsView from '@/views/SettingsView.vue'
import { pickOption } from './elementSelect'

type PageSettings = Omit<SettingsOut, keyof AssistantPlatformSettings>

const saved: PageSettings = {
  bootstrap_admin_enabled: true, feishu_login_enabled: true, wecom_login_enabled: true, default_model: 'demo/model',
  default_verbosity_level: 4, default_effort_level: null, session_ttl_hours: 72, jwt_issuer: 'coreman',
  max_concurrent_tasks: 31, fast_lane_slots: 2, card_icon_url: '', wecom_qr_provisioning_enabled: true,
  group_observe_threshold: 0.3, group_observe_quiet_seconds: 15, group_observe_max_wait_seconds: 60,
  group_observe_bot_streak_limit: 3, busy_confirm_minutes: 10, auto_switch_mode: 'observe', work_task_tier_mode: 'observe', work_task_notifier_bot_id: '',
  prompt_org_context: '', prompt_security_policy: '', prompt_codex_contract: '', prompt_runtime_mode: '',
  prompt_cron_mode: '', prompt_runtime_tail: '', prompt_verbosity_1: '', prompt_verbosity_2: '', prompt_verbosity_3: '',
}

// 每一项都和 saved 不同。类型要求列全：设置页新增一项而这里没补，类型检查就过不去。
const edited: Omit<PageSettings, 'default_model'> = {
  bootstrap_admin_enabled: false, feishu_login_enabled: false, wecom_login_enabled: false,
  default_verbosity_level: 2, default_effort_level: 'high', session_ttl_hours: 24, jwt_issuer: 'demo-issuer',
  max_concurrent_tasks: 40, fast_lane_slots: 5, card_icon_url: 'https://cdn.example.com/i.png', wecom_qr_provisioning_enabled: false,
  group_observe_threshold: 0.5, group_observe_quiet_seconds: 20, group_observe_max_wait_seconds: 90,
  group_observe_bot_streak_limit: 6, busy_confirm_minutes: 0, auto_switch_mode: 'on', work_task_tier_mode: 'off', work_task_notifier_bot_id: 'b1',
  prompt_org_context: '背景', prompt_security_policy: '策略', prompt_codex_contract: '契约', prompt_runtime_mode: '模式',
  prompt_cron_mode: '定时', prompt_runtime_tail: '尾部', prompt_verbosity_1: '一', prompt_verbosity_2: '二', prompt_verbosity_3: '三',
}

const NUMBER_FIELDS: [string, keyof PageSettings, number][] = [
  ['settings.sessionTtl', 'session_ttl_hours', 24],
  ['settings.maxConcurrent', 'max_concurrent_tasks', 40],
  ['settings.fastLaneSlots', 'fast_lane_slots', 5],
  ['settings.observeThreshold', 'group_observe_threshold', 0.5],
  ['settings.observeQuiet', 'group_observe_quiet_seconds', 20],
  ['settings.observeMaxWait', 'group_observe_max_wait_seconds', 90],
  ['settings.observeStreak', 'group_observe_bot_streak_limit', 6],
  ['settings.busyConfirmMinutes', 'busy_confirm_minutes', 0],
]

let wrapper: VueWrapper
const info = vi.spyOn(ElMessage, 'info')
const error = vi.spyOn(ElMessage, 'error')

const formOf = () => (wrapper.vm as unknown as { form: SettingsOut }).form

/** 按旁边的文字找数字框：旁听的四个挤在同一行，文字在框的前面；其余用表单项的标题。 */
function numberInput(labelKey: string) {
  const label = i18n.global.t(labelKey)
  const field = wrapper.findAllComponents({ name: 'ElInputNumber' }).find(({ element }) =>
    (element.previousElementSibling ?? element.closest('.el-form-item')?.querySelector('.el-form-item__label'))?.textContent?.trim() === label)
  if (!field) throw new Error(`没找到数字框：${label}`)
  return field.get('input')
}

const formItem = (labelKey: string) =>
  wrapper.findAllComponents({ name: 'ElFormItem' }).find((i) => i.props('label') === i18n.global.t(labelKey))!
const pick = (labelKey: string, value: unknown) => pickOption(formItem(labelKey).getComponent({ name: 'ElSelect' }), value)

async function typeNumber(labelKey: string, value: string) {
  await numberInput(labelKey).setValue(value)
  await numberInput(labelKey).trigger('change')
}

async function open() {
  wrapper = mount(SettingsView, { global: { plugins: [ElementPlus, i18n] } })
  await flushPromises()
}

async function click(button: string) {
  await wrapper.get(`[data-test="${button}"]`).trigger('click')
  await flushPromises()
}

beforeEach(() => {
  setActivePinia(createPinia())
  useAuthStore().user = { id: 'me', login_name: 'ops', display_name: 'Ops', role: 'platform_admin', locale: 'zh', email: null, avatar_url: null, source: 'sync', team_id: null }
  vi.mocked(settings.get).mockReset().mockResolvedValue({ ...saved })
  vi.mocked(settings.update).mockReset().mockImplementation(async (body) => ({ ...saved, ...body }))
  info.mockReset().mockReturnValue({ close: () => {} })
  error.mockReset().mockReturnValue({ close: () => {} })
})
afterEach(() => wrapper.unmount())

describe('SettingsView editing', () => {
  // 每一项都从页面上的控件改：控件接错了设置项，或名单里漏了这一项，提交内容都会对不上。
  it('submits every editable setting changed on the page', async () => {
    vi.mocked(bots.list).mockResolvedValue({ items: [{ id: 'b1', name: 'demo-bot' }], total: 1, page: 1, per_page: 50 } as never)
    await open()
    for (const label of ['settings.bootstrapEnabled', 'settings.feishuLoginEnabled', 'settings.wecomLoginEnabled', 'settings.wecomQr']) {
      await formItem(label).getComponent({ name: 'ElSwitch' }).trigger('click')
    }
    await pick('settings.defaultVerbosity', edited.default_verbosity_level)
    await pick('settings.defaultEffort', edited.default_effort_level)
    await pick('settings.autoSwitchMode', edited.auto_switch_mode)
    await pick('settings.tierMode', edited.work_task_tier_mode)
    await pick('settings.workTaskNotifier', edited.work_task_notifier_bot_id)
    await formItem('settings.jwtIssuer').get('input').setValue(edited.jwt_issuer)
    await formItem('settings.cardIconUrl').get('input').setValue(edited.card_icon_url)
    for (const [label, key] of NUMBER_FIELDS) await typeNumber(label, String(edited[key as keyof typeof edited]))
    for (const seg of PROMPT_SEGMENTS) await formItem(`settings.prompt.${seg}`).get('textarea').setValue(edited[`prompt_${seg}`])
    await click('save')
    expect(settings.update).toHaveBeenCalledTimes(1)
    expect(settings.update).toHaveBeenCalledWith(edited)
  })

  it.each(NUMBER_FIELDS)('submits what is typed into the number box %s as %s', async (label, key, value) => {
    await open()
    await typeNumber(label, String(value))
    await click('save')
    expect(settings.update).toHaveBeenCalledWith({ [key]: value })
  })

  // 这些设置后端不接受空值：清空等于没改，不能带着空值提交。
  it('keeps the saved number when the box is cleared', async () => {
    await open()
    await typeNumber('settings.maxConcurrent', '')
    await click('save')
    expect(settings.update).not.toHaveBeenCalled()
    expect(info).toHaveBeenCalledWith(i18n.global.t('settings.nothingChanged'))
    expect(formOf().max_concurrent_tasks).toBe(31)
  })

  it('saves only the prompts and keeps the unsaved configuration for later', async () => {
    await open()
    formOf().session_ttl_hours = 24
    formOf().prompt_runtime_tail = '新的尾部提醒'
    await click('save-prompts')
    expect(vi.mocked(settings.update).mock.calls).toEqual([[{ prompt_runtime_tail: '新的尾部提醒' }]])
    expect((numberInput('settings.sessionTtl').element as HTMLInputElement).value).toBe('24')
    await click('save-runtime')
    expect(settings.update).toHaveBeenLastCalledWith({ session_ttl_hours: 24 })
  })

  // 没取到真实设置时页面上是出厂默认值，不能让人照着它改。
  it('explains a failed load, locks the form and unlocks it after a successful retry', async () => {
    vi.mocked(settings.get).mockRejectedValueOnce(new Error('设置服务暂不可用'))
    await open()
    expect(wrapper.get('.cm-state').text()).toContain('设置服务暂不可用')
    const box = numberInput('settings.maxConcurrent').element as HTMLInputElement
    expect(box.disabled).toBe(true)
    await wrapper.get('.cm-state button').trigger('click')
    await flushPromises()
    expect(wrapper.get('.cm-state').text()).toBe('')
    expect(box.disabled).toBe(false)
    expect(box.value).toBe('31')
  })
})
