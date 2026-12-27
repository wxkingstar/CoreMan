import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import ElementPlus, { ElMessage, ElMessageBox } from 'element-plus'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

vi.mock('@/api/myAssistant', async (original) => ({
  ...(await original<typeof import('@/api/myAssistant')>()),
  myAssistant: { settings: vi.fn(), saveSettings: vi.fn(), changeMessageRange: vi.fn(), chatChoices: vi.fn() },
}))

import { myAssistant, type AssistantPrefs, type AssistantPrefsPatch, type ChatChoice } from '@/api/myAssistant'
import AssistantChatPicker from '@/components/assistant/AssistantChatPicker.vue'
import AssistantSettings from '@/components/assistant/AssistantSettings.vue'
import { i18n } from '@/i18n'

const t = i18n.global.t
const prefs: AssistantPrefs = {
  timezone: 'Asia/Shanghai', always_on: false, work_start: '09:30', work_end: '19:00', workdays: [1, 2, 3, 4, 5],
  focus_chats: [], chat_scope: 'all', ignored_chats: [], managed_chats: [],
  digest_times: ['09:00', '18:00'], quiet_enabled: true, quiet_start: '22:00', quiet_end: '08:00',
  daily_turn_budget: null, platform_daily_turn_budget: 200, effective_daily_turn_budget: 200,
  limits: { focus_chats: 5, ignored_chats: 200, managed_chats: 200, budget_min: 10 }, locked: false,
  authorization: { message_range: 'all', status: 'connected', enforced: true },
  on_shift: true, shift_override: null, shift_override_until: null, cold_start: 'done', today: '2026-11-13',
  quiet_now: false,
}
const GROUP: ChatChoice = { chat_id: 'oc_g1', name: '项目群', kind: 'group' }
const PERSON: ChatChoice = { chat_id: 'oc_p1', name: '张三', kind: 'p2p' }

/** 屏幕上的选项文字：下拉挂在 body 下，只看当前显示的那一个。 */
const options = () => [...document.querySelectorAll<HTMLElement>('.el-select__popper')]
  .filter((popper) => popper.style.display !== 'none')
  .flatMap((popper) => [...popper.querySelectorAll<HTMLElement>('.el-select-dropdown__item')])
const names = () => options().map((option) => option.textContent!.trim())
/** 点开一个下拉框，选中文字里带 text 的那一项。 */
async function choose(select: { trigger: (event: string) => Promise<void> }, text: string) {
  await select.trigger('click'); await flushPromises()
  const option = options().find((item) => item.textContent!.includes(text))
  if (!option) throw new Error(`下拉里没有「${text}」：${names().join('、')}`)
  option.click(); await flushPromises()
}

let wrapper: VueWrapper
afterEach(() => { wrapper.unmount(); vi.useRealTimers(); document.body.innerHTML = '' })
beforeEach(() => {
  vi.restoreAllMocks()
  vi.mocked(myAssistant.settings).mockReset().mockResolvedValue(prefs)
  vi.mocked(myAssistant.saveSettings).mockReset().mockImplementation(async (patch) => ({ ...prefs, ...patch }) as AssistantPrefs)
  vi.mocked(myAssistant.changeMessageRange).mockReset().mockResolvedValue({ authorization_url: 'https://accounts.example.com/x', message_range: 'group' })
  vi.mocked(myAssistant.chatChoices).mockReset().mockResolvedValue({ items: [GROUP, PERSON] })
  vi.spyOn(ElMessage, 'success').mockReturnValue({ close: () => {} })
})

describe('assistant settings controls', () => {
  async function render(over: Partial<AssistantPrefs> = {}) {
    vi.mocked(myAssistant.settings).mockResolvedValue({ ...prefs, ...over })
    wrapper = mount(AssistantSettings, {
      props: { name: '个人助理', runtime: 'pool-1' }, attachTo: document.body,
      global: { plugins: [ElementPlus, i18n], stubs: { AssistantAccessLog: true } },
    })
    await flushPromises()
  }
  const save = async () => { await wrapper.get('[data-test="save-settings"]').trigger('click'); await flushPromises() }
  const field = (label: string) => wrapper.findAll('.el-form-item').find((item) => item.get('.el-form-item__label').text() === t('assistant.settings.' + label))!
  const type = (selector: string, value: string) => wrapper.get(selector).setValue(value)

  // 每一行只动一个控件：存下去的必须只有它对应的那一项，值也是刚选的。
  const CASES: [string, Partial<AssistantPrefs>, () => unknown, AssistantPrefsPatch][] = [
    ['time zone', {}, () => choose(wrapper.get('[data-test="timezone"] .el-select__wrapper'), 'America/New_York'), { timezone: 'America/New_York' }],
    ['around the clock', {}, () => wrapper.get('[data-test="always-on"]').trigger('click'), { always_on: true }],
    ['start of work', {}, () => type('input[placeholder="09:30"]', '08:15'), { work_start: '08:15' }],
    ['end of work', {}, () => type('input[placeholder="19:00"]', '20:45'), { work_end: '20:45' }],
    ['workdays', {}, () => field('workdays').findAll('input')[5].setValue(true), { workdays: [1, 2, 3, 4, 5, 6] }],
    ['digest times', {}, () => type('[data-test="digest-times"]', '10:00, 16:00'), { digest_times: ['10:00', '16:00'] }],
    ['quiet hours switch', {}, () => wrapper.get('[data-test="quiet-enabled"]').trigger('click'), { quiet_enabled: false }],
    ['quiet hours start', {}, () => type('[data-test="quiet-start"]', '23:10'), { quiet_start: '23:10' }],
    ['quiet hours end', {}, () => type('[data-test="quiet-end"]', '07:20'), { quiet_end: '07:20' }],
    ['focus groups', {}, () => choose(field('focusChats').get('.el-select__wrapper'), '项目群'), { focus_chats: ['oc_g1'] }],
    ['which chats it covers', {}, () => wrapper.get('[data-test="chat-scope"] input[value="listed"]').setValue(true), { chat_scope: 'listed' }],
    ['ignored chats', {}, () => choose(field('chatScope').get('.el-select__wrapper'), '张三'), { ignored_chats: ['oc_p1'] }],
    ['managed chats', { chat_scope: 'listed' }, () => choose(field('chatScope').get('.el-select__wrapper'), '张三'), { managed_chats: ['oc_p1'] }],
    ['following the platform budget', { daily_turn_budget: 120 }, () => field('budget').get('input[type="checkbox"]').setValue(true), { daily_turn_budget: null }],
    ['own budget', { daily_turn_budget: 120 }, () => field('budget').get('input[type="number"]').setValue('80'), { daily_turn_budget: 80 }],
  ]
  it.each(CASES)('saves only the setting behind the control: %s', async (_name, over, operate, patch) => {
    await render(over)
    await operate(); await flushPromises()
    await save()
    expect(vi.mocked(myAssistant.saveSettings).mock.calls).toEqual([[patch]])
  })

  it('keeps the previous budget when the number is cleared', async () => {
    const info = vi.spyOn(ElMessage, 'info').mockReturnValue({ close: () => {} })
    await render({ daily_turn_budget: 120 })
    await field('budget').get('input[type="number"]').setValue('')
    await save()
    expect(wrapper.find('[data-test="error-daily_turn_budget"]').exists()).toBe(false)
    expect(info).toHaveBeenCalledWith(t('assistant.settings.nothingChanged'))
    expect(myAssistant.saveSettings).not.toHaveBeenCalled()
  })

  // 改范围会当场作废旧授权：看了警告点取消，授权必须原样留着；确认了才按选中的范围重新授权。
  it('leaves the current authorization alone when changing the message range is cancelled', async () => {
    const confirm = vi.spyOn(ElMessageBox, 'confirm').mockRejectedValueOnce('cancel').mockRejectedValueOnce('close').mockResolvedValueOnce('confirm' as never)
    await render()
    const range = wrapper.get('[data-test="message-range"]')
    await range.get('input[value="group"]').setValue(true)
    // 一次点取消，一次点右上角关掉。
    for (let i = 0; i < 2; i++) { await range.get('[data-test="change-range"]').trigger('click'); await flushPromises() }
    expect(confirm).toHaveBeenCalledTimes(2)
    expect(myAssistant.changeMessageRange).not.toHaveBeenCalled()
    expect(range.find('[data-test="range-link"]').exists()).toBe(false)
    expect(range.find('[data-test="range-not-connected"]').exists()).toBe(false)

    await range.get('[data-test="change-range"]').trigger('click'); await flushPromises()
    expect(vi.mocked(myAssistant.changeMessageRange).mock.calls).toEqual([['group']])
    expect(range.get('[data-test="range-link"]').attributes('href')).toBe('https://accounts.example.com/x')
    expect(range.find('[data-test="range-not-connected"]').exists()).toBe(true)
  })
})

describe('assistant chat picker', () => {
  function render(modelValue: string[] = []) {
    wrapper = mount(AssistantChatPicker, { props: { modelValue }, attachTo: document.body, global: { plugins: [ElementPlus, i18n] } })
  }
  const open = async () => { await wrapper.get('.el-select__wrapper').trigger('click'); await flushPromises() }
  /** 在下拉框里打字：停下来一会儿才发起搜索，用假时钟越过这段等待。 */
  async function search(query: string) {
    await wrapper.get('input').setValue(query)
    await vi.advanceTimersByTimeAsync(1000)
  }
  const calls = () => vi.mocked(myAssistant.chatChoices).mock.calls.map(([query]) => query)
  const emptyText = () => document.querySelector('.el-select-dropdown__empty')?.textContent?.trim()
  const group = t('assistant.settings.chatGroup') + ' · 项目群', person = t('assistant.settings.chatP2p') + ' · 张三'
  /** 接口什么时候返回、按什么顺序返回，由用例决定。 */
  function pending() {
    let resolve!: (items: ChatChoice[]) => void, reject!: (e: Error) => void
    const answer = new Promise<{ items: ChatChoice[] }>((ok, no) => { resolve = (items) => ok({ items }); reject = no })
    vi.mocked(myAssistant.chatChoices).mockReturnValueOnce(answer)
    return { resolve, reject }
  }

  it('lists the recent chats when opened with nothing selected yet', async () => {
    render(); await flushPromises()
    expect(calls()).toEqual([])
    await open()
    expect(calls()).toEqual([''])
    expect(names()).toEqual([group, person])
  })

  it('shows selected chats by name before the list is ever opened', async () => {
    render(['oc_p1']); await flushPromises()
    expect(calls()).toEqual([''])
    expect(wrapper.get('.el-select__selection').text()).toContain('张三')
  })

  it('ignores answers to earlier searches, whether they arrive before or after the latest one', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
    render()
    const opened = pending(), earlier = pending(), latest = pending()
    await open()
    await search('张')
    await search('项目')
    expect(calls()).toEqual(['', '张', '项目'])
    // 正在搜「项目」：先前两次的结果到了也不摆出来，也不能说成没找到。
    opened.resolve([PERSON]); await flushPromises()
    expect(names()).toEqual([])
    expect(emptyText()).not.toBe(t('assistant.settings.chatPickerEmpty'))
    latest.resolve([GROUP]); await flushPromises()
    expect(names()).toEqual([group])
    earlier.resolve([PERSON]); await flushPromises()
    expect(names()).toEqual([group])
  })

  it('does not blame the latest search for the failure of an earlier one', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
    vi.mocked(myAssistant.chatChoices).mockResolvedValue({ items: [] })
    render()
    await open()
    const earlier = pending(), latest = pending()
    await search('张')
    await search('项目')
    latest.resolve([]); await flushPromises()
    earlier.reject(new Error('读不到会话清单')); await flushPromises()
    expect(emptyText()).toBe(t('assistant.settings.chatPickerEmpty'))
    vi.mocked(myAssistant.chatChoices).mockRejectedValueOnce(new Error('读不到会话清单'))
    await search('李')
    await flushPromises()
    expect(emptyText()).toBe('读不到会话清单')
    await search('王')
    await flushPromises()
    expect(emptyText()).toBe(t('assistant.settings.chatPickerEmpty'))
  })
})
