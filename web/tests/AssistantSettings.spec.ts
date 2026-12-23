import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus, { ElMessage, ElMessageBox } from 'element-plus'
import { beforeEach, describe, expect, it, vi } from 'vitest'

vi.mock('@/api/myAssistant', async (original) => ({
  ...(await original<typeof import('@/api/myAssistant')>()),
  myAssistant: { settings: vi.fn(), saveSettings: vi.fn(), deprovision: vi.fn(), changeMessageRange: vi.fn(), chatChoices: vi.fn() },
}))

import { myAssistant, type AssistantPrefs } from '@/api/myAssistant'
import AssistantChatPicker from '@/components/assistant/AssistantChatPicker.vue'
import AssistantSettings from '@/components/assistant/AssistantSettings.vue'
import { i18n } from '@/i18n'
import { toForm, toPatch, validate, validTimezone, type PrefsField, type PrefsForm } from '@/utils/assistantSettings'

const t = i18n.global.t
const prefs: AssistantPrefs = {
  timezone: 'Asia/Shanghai', always_on: false, work_start: '09:30', work_end: '19:00', workdays: [1, 2, 3, 4, 5],
  focus_chats: ['oc_a'], chat_scope: 'all', ignored_chats: [], managed_chats: [],
  digest_times: ['09:00', '13:30', '18:00'], quiet_enabled: true, quiet_start: '22:00', quiet_end: '08:00',
  daily_turn_budget: null, platform_daily_turn_budget: 200, effective_daily_turn_budget: 200,
  limits: { focus_chats: 5, ignored_chats: 200, managed_chats: 200, budget_min: 10 }, locked: false,
  authorization: { message_range: 'all', status: 'connected', enforced: true },
  on_shift: true, shift_override: null, shift_override_until: null, cold_start: 'done', today: '2026-11-13',
  quiet_now: false,
}
const CASES: [Partial<PrefsForm>, Partial<Record<PrefsField, string>>][] = [
  [{}, {}],
  [{ timezone: 'America/New_York' }, {}],
  [{ timezone: 'Asia/Nowhere' }, { timezone: 'timezone' }],
  [{ timezone: '  ' }, { timezone: 'timezone' }],
  [{ work_start: '9:30' }, { work_start: 'time' }],
  [{ work_end: '25:00' }, { work_end: 'time' }],
  [{ work_start: '20:00' }, { work_end: 'hours' }],
  [{ work_start: '19:00' }, { work_end: 'hours' }],
  [{ workdays: [] }, { workdays: 'workdays' }],
  // 全天候时工作时段与工作日置灰，不校验。
  [{ always_on: true, work_start: '20:00', workdays: [] }, {}],
  [{ focus_chats: ['oc_a', 'not-a-chat'] }, { focus_chats: 'chatId' }],
  [{ focus_chats: ['oc_1', 'oc_2', 'oc_3', 'oc_4', 'oc_5', 'oc_6'] }, { focus_chats: 'focusTooMany' }],
  [{ ignored_chats: ['oc_b', 'oc_a'] }, { ignored_chats: 'chatInBoth' }],
  [{ ignored_chats: Array.from({ length: 201 }, (_, i) => `oc_${i}`) }, { ignored_chats: 'ignoredTooMany' }],
  // 只托管名单时：重点群必须在名单里；不托管的名单不再校验（切回去时还在）。
  [{ chat_scope: 'listed', managed_chats: ['oc_b'] }, { managed_chats: 'focusNotManaged' }],
  [{ chat_scope: 'listed', managed_chats: ['oc_a'], ignored_chats: ['oc_a'] }, {}],
  [{ chat_scope: 'listed', managed_chats: Array.from({ length: 201 }, (_, i) => `oc_${i}`) }, { managed_chats: 'managedTooMany' }],
  [{ digest_times: '18:00,09:00' }, {}],
  [{ digest_times: '' }, { digest_times: 'digestTimes' }],
  [{ digest_times: '9:00' }, { digest_times: 'digestTimes' }],
  [{ digest_times: '09:00, 09:00' }, { digest_times: 'digestTimes' }],
  [{ digest_times: '01:00 02:00 03:00 04:00 05:00 06:00 07:00' }, { digest_times: 'digestTimes' }],
  [{ quiet_start: '08:00' }, { quiet_hours: 'quietHours' }],
  [{ quiet_end: '8:00' }, { quiet_hours: 'quietHours' }],
  [{ follow_platform: false, daily_turn_budget: 9 }, { daily_turn_budget: 'budget' }],
  [{ follow_platform: false, daily_turn_budget: 201 }, { daily_turn_budget: 'budget' }],
  [{ follow_platform: false, daily_turn_budget: 20.5 }, { daily_turn_budget: 'budget' }],
  [{ follow_platform: false, daily_turn_budget: 200 }, {}],
  // 跟随平台默认时，输入框里留着什么数都不校验。
  [{ follow_platform: true, daily_turn_budget: 9999 }, {}],
]

describe('settings form rules', () => {
  it.each(CASES)('validate %j gives %j', (change, expected) => {
    expect(validate({ ...toForm(prefs), ...change }, prefs)).toEqual(expected)
  })

  it('knows time zones and copies chat lists', () => {
    expect(validTimezone('UTC')).toBe(true)
    expect(validTimezone('Mars/Olympus')).toBe(false)
    expect(toForm({ ...prefs, daily_turn_budget: 80 })).toMatchObject({ follow_platform: false, daily_turn_budget: 80, focus_chats: ['oc_a'] })
    expect(toForm(prefs)).toMatchObject({ follow_platform: true, daily_turn_budget: 200 })
  })

  it('lets a personal budget above a lowered platform default stand, but not be raised', () => {
    // 管理员把平台默认调到了个人值以下：个人值留着（生效的是较小的），不挡住改别的项。
    const lowered = { ...prefs, daily_turn_budget: 150, platform_daily_turn_budget: 80, effective_daily_turn_budget: 80 }
    expect(validate(toForm(lowered), lowered)).toEqual({})
    expect(validate({ ...toForm(lowered), timezone: 'UTC' }, lowered)).toEqual({})
    expect(validate({ ...toForm(lowered), daily_turn_budget: 160 }, lowered)).toEqual({ daily_turn_budget: 'budget' })
    expect(validate({ ...toForm(lowered), daily_turn_budget: 81 }, lowered)).toEqual({ daily_turn_budget: 'budget' })
    expect(validate({ ...toForm(lowered), daily_turn_budget: 60 }, lowered)).toEqual({})
    expect(toPatch({ ...toForm(lowered), timezone: 'UTC' }, lowered)).toEqual({ timezone: 'UTC' })
  })

  it('builds a patch with only what changed', () => {
    expect(toPatch(toForm(prefs), prefs)).toEqual({})
    expect(toPatch({ ...toForm(prefs), timezone: 'UTC', workdays: [5, 1], focus_chats: ['oc_a', 'oc_b', 'oc_a'] }, prefs)).toEqual({
      timezone: 'UTC', workdays: [1, 5], focus_chats: ['oc_a', 'oc_b'],
    })
    expect(toPatch({ ...toForm(prefs), follow_platform: false, daily_turn_budget: 120 }, prefs)).toEqual({ daily_turn_budget: 120 })
    const own = { ...prefs, daily_turn_budget: 120 }
    expect(toPatch({ ...toForm(own), follow_platform: true }, own)).toEqual({ daily_turn_budget: null })
    expect(toPatch({ ...toForm(prefs), always_on: true }, prefs)).toEqual({ always_on: true })
    expect(toForm(prefs)).toMatchObject({ digest_times: '09:00, 13:30, 18:00', quiet_enabled: true })
    expect(toPatch({ ...toForm(prefs), digest_times: '18:00、 08:30', quiet_enabled: false, quiet_start: '23:00' }, prefs)).toEqual({
      digest_times: ['08:30', '18:00'], quiet_enabled: false, quiet_start: '23:00',
    })
    expect(toForm({ ...prefs, always_on: true })).toMatchObject({ always_on: true, work_start: '09:30', workdays: [1, 2, 3, 4, 5] })
    expect(toPatch({ ...toForm(prefs), chat_scope: 'listed', managed_chats: ['oc_a', 'oc_a', 'oc_b'] }, prefs)).toEqual({
      chat_scope: 'listed', managed_chats: ['oc_a', 'oc_b'],
    })
  })
})

const render = () => mount(AssistantSettings, {
  props: { name: '个人助理', runtime: 'pool-1' },
  global: { plugins: [ElementPlus, i18n], stubs: { AssistantAccessLog: true } },
})
const form = (wrapper: ReturnType<typeof render>) => (wrapper.vm as unknown as { form: PrefsForm }).form

describe('settings section', () => {
  it('shows the access log under the form', async () => {
    const wrapper = render(); await flushPromises()
    expect(wrapper.find('assistant-access-log-stub').exists()).toBe(true)
    wrapper.unmount()
  })

  beforeEach(() => {
    vi.restoreAllMocks()
    vi.mocked(myAssistant.settings).mockReset().mockResolvedValue(prefs)
    vi.mocked(myAssistant.saveSettings).mockReset().mockImplementation(async (patch) => ({ ...prefs, ...patch }) as AssistantPrefs)
    vi.mocked(myAssistant.deprovision).mockReset().mockResolvedValue({ state: 'deprovisioning' })
    vi.spyOn(ElMessage, 'success').mockReturnValue({ close: () => {} })
  })

  it('offers three time zones and keeps a saved one that is not among them', async () => {
    const wrapper = render(); await flushPromises()
    const zones = (wrapper.vm as unknown as { zones: string[] }).zones
    expect(zones).toEqual(['Asia/Singapore', 'America/New_York', 'America/Los_Angeles', 'Asia/Shanghai'])
    expect((wrapper.vm as unknown as { zoneLabel: (z: string) => string }).zoneLabel('America/Los_Angeles')).toBe('洛杉矶（America/Los_Angeles）')
    wrapper.unmount()
  })

  it('picks focus groups by name, lists groups only and caps the count', async () => {
    vi.mocked(myAssistant.chatChoices).mockReset().mockResolvedValue({ items: [
      { chat_id: 'oc_g1', name: '项目群', kind: 'group' }, { chat_id: 'oc_p1', name: '张三', kind: 'p2p' },
    ] })
    const wrapper = render(); await flushPromises()
    const focus = wrapper.findAllComponents(AssistantChatPicker).find((picker) => picker.props('groupsOnly'))!
    expect(focus.props('modelValue')).toEqual(['oc_a'])
    expect(focus.props('limit')).toBe(5)
    await (focus.vm as unknown as { search: (q: string) => Promise<void> }).search('')
    const shown = (focus.vm as unknown as { shown: { chat_id: string }[] }).shown.map((c) => c.chat_id)
    expect(shown).toEqual(['oc_a', 'oc_g1'])
    wrapper.unmount()
  })

  it('loads the current values and shows the runtime', async () => {
    const wrapper = render(); await flushPromises()
    expect(form(wrapper)).toMatchObject({ timezone: 'Asia/Shanghai', work_start: '09:30', follow_platform: true })
    expect(wrapper.get('[data-test="settings-runtime"]').text()).toContain('pool-1')
    expect(wrapper.text()).toContain(t('assistant.settings.budgetFollow', { value: 200 }))
    wrapper.unmount()
  })

  it('blocks saving and shows the reason when a rule is broken', async () => {
    const wrapper = render(); await flushPromises()
    form(wrapper).work_start = '20:00'
    await wrapper.get('[data-test="save-settings"]').trigger('click'); await flushPromises()
    expect(myAssistant.saveSettings).not.toHaveBeenCalled()
    expect(wrapper.text()).toContain(t('assistant.settings.errors.hours'))
    form(wrapper).work_start = '08:00'
    await wrapper.get('[data-test="save-settings"]').trigger('click'); await flushPromises()
    expect(myAssistant.saveSettings).toHaveBeenCalledWith({ work_start: '08:00' })
    expect(wrapper.text()).not.toContain(t('assistant.settings.errors.hours'))
    wrapper.unmount()
  })

  it('sends only the changed keys', async () => {
    const wrapper = render(); await flushPromises()
    Object.assign(form(wrapper), { timezone: 'UTC', follow_platform: false, daily_turn_budget: 120, ignored_chats: ['oc_noise'] })
    await wrapper.get('[data-test="save-settings"]').trigger('click'); await flushPromises()
    expect(myAssistant.saveSettings).toHaveBeenCalledWith({ timezone: 'UTC', ignored_chats: ['oc_noise'], daily_turn_budget: 120 })
    wrapper.unmount()
  })

  it('changes the message range only after confirming, and shows the authorization link', async () => {
    const confirm = vi.spyOn(ElMessageBox, 'confirm').mockResolvedValue('confirm' as never)
    vi.mocked(myAssistant.changeMessageRange).mockReset().mockResolvedValue({ authorization_url: 'https://accounts.feishu.cn/x', message_range: 'group' })
    const wrapper = render(); await flushPromises()
    expect(wrapper.find('[data-test="change-range"]').exists()).toBe(false)
    ;(wrapper.vm as unknown as { range: string }).range = 'group'
    await flushPromises()
    await wrapper.get('[data-test="change-range"]').trigger('click'); await flushPromises()
    expect(confirm).toHaveBeenCalled()
    expect(myAssistant.changeMessageRange).toHaveBeenCalledWith('group')
    expect(wrapper.get('[data-test="range-link"]').attributes('href')).toBe('https://accounts.feishu.cn/x')
    wrapper.unmount()
  })

  it('reauthorizes with the current range when the authorization is not in effect', async () => {
    const confirm = vi.spyOn(ElMessageBox, 'confirm').mockResolvedValue('confirm' as never)
    confirm.mockClear()
    vi.mocked(myAssistant.settings).mockResolvedValue({ ...prefs, authorization: { message_range: 'none', status: 'expired', enforced: null } })
    vi.mocked(myAssistant.changeMessageRange).mockReset().mockResolvedValue({ authorization_url: 'https://accounts.feishu.cn/z', message_range: 'none' })
    const wrapper = render(); await flushPromises()
    expect(wrapper.find('[data-test="range-not-connected"]').exists()).toBe(true)
    const button = wrapper.get('[data-test="change-range"]')
    expect(button.text()).toBe(t('assistant.settings.rangeReauthorize'))
    await button.trigger('click'); await flushPromises()
    expect(confirm).not.toHaveBeenCalled()
    expect(myAssistant.changeMessageRange).toHaveBeenCalledWith('none')
    expect(wrapper.get('[data-test="range-link"]').attributes('href')).toBe('https://accounts.feishu.cn/z')
    vi.mocked(myAssistant.settings).mockResolvedValue(prefs)
    wrapper.unmount()
  })

  it('offers a range without messages, and turning messages on from it', async () => {
    vi.spyOn(ElMessageBox, 'confirm').mockResolvedValue('confirm' as never)
    vi.mocked(myAssistant.settings).mockResolvedValue({ ...prefs, authorization: { message_range: 'none', status: 'connected', enforced: true } })
    vi.mocked(myAssistant.changeMessageRange).mockReset().mockResolvedValue({ authorization_url: 'https://accounts.feishu.cn/y', message_range: 'all' })
    const wrapper = render(); await flushPromises()
    expect(wrapper.findAll('.el-radio').length).toBeGreaterThanOrEqual(4)
    expect((wrapper.vm as unknown as { range: string }).range).toBe('none')
    expect(wrapper.find('[data-test="change-range"]').exists()).toBe(false)
    ;(wrapper.vm as unknown as { range: string }).range = 'all'
    await flushPromises()
    await wrapper.get('[data-test="change-range"]').trigger('click'); await flushPromises()
    expect(myAssistant.changeMessageRange).toHaveBeenCalledWith('all')
    vi.mocked(myAssistant.settings).mockResolvedValue(prefs)
    wrapper.unmount()
  })

  it('warns when Feishu still grants the other kind of chat', async () => {
    vi.mocked(myAssistant.settings).mockResolvedValue({ ...prefs, authorization: { message_range: 'group', status: 'connected', enforced: false } })
    const wrapper = render(); await flushPromises()
    expect(wrapper.find('[data-test="range-not-enforced"]').exists()).toBe(true)
    wrapper.unmount()
  })

  it('says which budget applies when the platform default dropped below the personal one', async () => {
    const wrapper = render(); await flushPromises()
    expect(wrapper.find('[data-test="budget-effective"]').exists()).toBe(false)
    wrapper.unmount()
    vi.mocked(myAssistant.settings).mockResolvedValue({ ...prefs, daily_turn_budget: 150, platform_daily_turn_budget: 80, effective_daily_turn_budget: 80 })
    const lowered = render(); await flushPromises()
    expect(lowered.get('[data-test="budget-effective"]').text()).toBe(t('assistant.settings.budgetEffective', { value: 80 }))
    lowered.unmount()
  })

  it('greys out the working hours around the clock and keeps their values', async () => {
    vi.mocked(myAssistant.settings).mockResolvedValue({ ...prefs, always_on: true })
    const wrapper = render(); await flushPromises()
    expect(form(wrapper)).toMatchObject({ always_on: true, work_start: '09:30', work_end: '19:00' })
    expect(wrapper.text()).toContain(t('assistant.settings.alwaysOn'))
    const inputs = wrapper.findAll('input[placeholder="09:30"], input[placeholder="19:00"]')
    expect(inputs).toHaveLength(2)
    for (const input of inputs) expect(input.attributes('disabled')).toBeDefined()
    form(wrapper).always_on = false
    await flushPromises()
    for (const input of wrapper.findAll('input[placeholder="09:30"], input[placeholder="19:00"]')) expect(input.attributes('disabled')).toBeUndefined()
    await wrapper.get('[data-test="save-settings"]').trigger('click'); await flushPromises()
    expect(myAssistant.saveSettings).toHaveBeenCalledWith({ always_on: false })
    wrapper.unmount()
  })

  it('does not call the API when nothing changed', async () => {
    const info = vi.spyOn(ElMessage, 'info').mockReturnValue({ close: () => {} })
    const wrapper = render(); await flushPromises()
    await wrapper.get('[data-test="save-settings"]').trigger('click'); await flushPromises()
    expect(myAssistant.saveSettings).not.toHaveBeenCalled()
    expect(info).toHaveBeenCalledWith(t('assistant.settings.nothingChanged'))
    wrapper.unmount()
  })

  it('shows the backend message when the change is refused', async () => {
    const error = vi.spyOn(ElMessage, 'error').mockReturnValue({ close: () => {} })
    vi.mocked(myAssistant.saveSettings).mockRejectedValueOnce(new Error('每日轮次预算不能超过平台默认值'))
    const wrapper = render(); await flushPromises()
    form(wrapper).timezone = 'UTC'
    await wrapper.get('[data-test="save-settings"]').trigger('click'); await flushPromises()
    expect(error).toHaveBeenCalledWith('每日轮次预算不能超过平台默认值')
    wrapper.unmount()
  })

  it('shuts the assistant down only after its name is typed', async () => {
    const prompt = vi.spyOn(ElMessageBox, 'prompt').mockResolvedValue({ value: '个人助理', action: 'confirm' } as never)
    const wrapper = render(); await flushPromises()
    await wrapper.get('[data-test="deprovision"]').trigger('click'); await flushPromises()
    expect(prompt.mock.calls[0][0]).toBe(t('assistant.settings.deprovisionPrompt', { name: '个人助理' }))
    // 停用前提示可以先导出。
    expect(prompt.mock.calls[0][0]).toContain('导出')
    const options = prompt.mock.calls[0][2] as { inputValidator: (value: string) => boolean | string }
    expect(options.inputValidator('个人助理')).toBe(true)
    expect(options.inputValidator('个人')).toBe(t('assistant.settings.deprovisionMismatch'))
    expect(options.inputValidator('')).toBe(t('assistant.settings.deprovisionMismatch'))
    expect(myAssistant.deprovision).toHaveBeenCalledTimes(1)
    expect(wrapper.emitted('deprovisioned')).toHaveLength(1)
    wrapper.unmount()
  })

  it('does not shut down when the confirmation is dismissed', async () => {
    vi.spyOn(ElMessageBox, 'prompt').mockRejectedValue('cancel')
    const wrapper = render(); await flushPromises()
    await wrapper.get('[data-test="deprovision"]').trigger('click'); await flushPromises()
    expect(myAssistant.deprovision).not.toHaveBeenCalled()
    expect(wrapper.emitted('deprovisioned')).toBeUndefined()
    wrapper.unmount()
  })
})
