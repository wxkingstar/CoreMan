import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import ElementPlus, { ElDatePicker, ElMessage, ElMessageBox, ElSwitch } from 'element-plus'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { ApiError, api } from '@/api/client'
import type { CronOut } from '@/api/cron'

vi.mock('@/api/cron', () => ({ cron: { notificationChats: vi.fn(), create: vi.fn(), update: vi.fn(), precheck: vi.fn() } }))
vi.mock('@/api/admin', () => ({ users: { get: vi.fn(), list: vi.fn() } }))
import { users } from '@/api/admin'
import { cron } from '@/api/cron'
import { i18n } from '@/i18n'
import CronEditorDialog from '@/components/cron/CronEditorDialog.vue'
import UserPicker from '@/components/UserPicker.vue'

const t = i18n.global.t
const now = new Date('2030-01-01T00:00:00Z')
const past = '2029-12-31T23:00:00.000Z', future = '2030-01-02T01:30:00.000Z'
const botOptions = [{ id: 'b1', name: '甲员工', platform: 'feishu' }, { id: 'b2', name: '乙员工', platform: 'wecom' }]
const saved = {
  id: 'j1', version: 3, bot_id: 'b1', name: '日报', prompt: 'check', system_prompt: null, precheck_script: null, precheck_timeout_seconds: 30,
  target_users: [], target_chats: [], notify_emails: [], notify_webhook: false, has_webhook_url: false, schedule_kind: 'recurring', run_at: null, expires_at: null,
  cron_expression: '0 9 * * *', timezone: 'Asia/Shanghai', enabled: true, created_by: 'creator',
} as unknown as CronOut
const once = { ...saved, schedule_kind: 'once', run_at: future, cron_expression: '' } as CronOut

type Editor = { open: (row?: CronOut) => Promise<void> }
let wrapper: VueWrapper
async function open(row?: Partial<CronOut>) {
  wrapper = mount(CronEditorDialog, { props: { botOptions: botOptions as never }, global: { plugins: [ElementPlus, i18n] }, attachTo: document.body })
  await (wrapper.vm as unknown as Editor).open(row as CronOut | undefined)
  await flushPromises()
}
const field = (label: string) => wrapper.findAll('.el-form-item').find((f) => f.find('.el-form-item__label').exists() && f.get('.el-form-item__label').text() === label)!
const type = async (label: string, value: string) => { await field(label).get('input, textarea').setValue(value); await flushPromises() }
const name = () => field(t('cron.name')).get('input').element as HTMLInputElement
/** 点开某一栏的下拉框，返回里面的选项；选项渲染在 body 里。 */
async function expand(label: string, index = 0) {
  const select = field(label).findAllComponents({ name: 'ElSelect' })[index]!
  await select.get('.el-select__wrapper').trigger('click')
  await flushPromises()
  const list = document.getElementById(select.get('[role="combobox"]').attributes('aria-controls')!)!
  return Array.from(list.querySelectorAll<HTMLElement>('.el-select-dropdown__item'))
}
async function choose(label: string, option: string, index = 0) {
  (await expand(label, index)).find((o) => o.textContent!.trim() === option)!.click()
  await flushPromises()
}
const button = (text: string) => wrapper.findAll('button').find((b) => b.text() === text)
async function save() {
  await wrapper.get('[data-test="save-cron"]').trigger('click')
  await flushPromises()
}
const created = () => { expect(cron.create).toHaveBeenCalled(); return vi.mocked(cron.create).mock.lastCall![0] }
const updated = () => { expect(cron.update).toHaveBeenCalled(); return vi.mocked(cron.update).mock.lastCall![1] }
const sent = () => vi.mocked(cron.create).mock.calls.length + vi.mocked(cron.update).mock.calls.length
const visible = () => wrapper.getComponent({ name: 'ElDialog' }).props('modelValue') as boolean
const messages = () => Array.from(document.querySelectorAll('.el-message')).map((m) => m.textContent)
const pickDate = async (label: string, value: string | null) => {
  field(label).getComponent(ElDatePicker).vm.$emit('update:modelValue', value && new Date(value))
  await flushPromises()
}

beforeEach(() => {
  // 只固定日期：到期、未来时间的判断不随运行当天变化，定时器照常走。
  vi.useFakeTimers({ toFake: ['Date'], now })
  vi.resetAllMocks()
  vi.mocked(cron.notificationChats).mockImplementation(async (id) => [{ id: `chat-${id}`, name: id === 'b1' ? '甲员工的群' : '乙员工的群' }])
  vi.mocked(cron.create).mockResolvedValue(saved)
  vi.mocked(cron.update).mockResolvedValue(saved)
  vi.mocked(users.get).mockImplementation(async (id) => ({ id, display_name: `姓名-${id}`, login_name: null }) as never)
})
afterEach(() => {
  wrapper.unmount()
  ElMessage.closeAll()
  document.body.innerHTML = ''
  vi.useRealTimers()
  vi.restoreAllMocks()
})

describe('CronEditorDialog creating a task', () => {
  async function fill() {
    await type(t('cron.name'), '晨报')
    await choose(t('cron.bot'), '甲员工')
    await type(t('cron.prompt'), '汇总昨天的数据')
  }

  it('creates the task from an empty form', async () => {
    await open()
    expect(name().value).toBe('')
    await fill()
    await save()
    expect(cron.create).toHaveBeenCalledTimes(1)
    expect(cron.update).not.toHaveBeenCalled()
    expect(created()).toEqual({
      schedule_kind: 'recurring', run_at: null, bot_id: 'b1', name: '晨报', cron_expression: '0 9 * * 1-5', timezone: 'Asia/Shanghai', prompt: '汇总昨天的数据',
      system_prompt: null, precheck_script: null, precheck_timeout_seconds: 30, enabled: true, expires_at: null,
      target_users: [], target_chats: [], notify_emails: [], notify_webhook: false, notify_webhook_url: null,
    })
    expect(wrapper.emitted('saved')).toHaveLength(1)
    expect(messages()).toEqual([t('common.saved')])
    expect(visible()).toBe(false)
  })

  it.each([
    ['name', () => type(t('cron.name'), '  ')],
    ['content', () => type(t('cron.prompt'), ' \n ')],
  ])('asks for the %s instead of sending a blank one', async (_name, blank) => {
    await open()
    await fill()
    await blank()
    await save()
    expect(messages()).toEqual([t('cron.required')])
    expect(sent()).toBe(0)
    expect(visible()).toBe(true)
  })

  it('asks for the AI employee when none was chosen', async () => {
    await open()
    await type(t('cron.name'), '晨报')
    await type(t('cron.prompt'), '汇总昨天的数据')
    await save()
    expect(messages()).toEqual([t('cron.required')])
    expect(sent()).toBe(0)
  })

  it('keeps the form open with its content when the platform rejects it', async () => {
    vi.mocked(cron.create).mockRejectedValueOnce(new ApiError(422, 422, '时区无效'))
    await open()
    await fill()
    await save()
    expect(messages()).toEqual(['时区无效'])
    expect(wrapper.emitted('saved')).toBeUndefined()
    expect(visible()).toBe(true)
    expect(name().value).toBe('晨报')
    await save()
    expect(cron.create).toHaveBeenCalledTimes(2)
    expect(visible()).toBe(false)
  })

  it('saves on Enter, and only once while the request is still running', async () => {
    let done!: (value: CronOut) => void
    vi.mocked(cron.create).mockImplementationOnce(() => new Promise((resolve) => { done = resolve }))
    await open()
    await fill()
    await wrapper.get('form').trigger('submit')
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(cron.create).toHaveBeenCalledTimes(1)
    expect(visible()).toBe(true)
    done(saved)
    await flushPromises()
    expect(visible()).toBe(false)
  })

  it('starts empty again after an existing task was opened', async () => {
    await open({ ...saved, target_chats: ['chat-b1'], notify_emails: ['a@example.com'], expires_at: future, cron_expression: '30 8 1 * *' })
    expect(name().value).toBe('日报')
    await button(t('common.cancel'))!.trigger('click')
    await flushPromises()
    await (wrapper.vm as unknown as Editor).open()
    await flushPromises()
    expect(name().value).toBe('')
    await fill()
    await save()
    expect(cron.update).not.toHaveBeenCalled()
    expect(created()).toMatchObject({ cron_expression: '0 9 * * 1-5', expires_at: null, target_chats: [], notify_emails: [] })
  })
})

describe('CronEditorDialog quick schedule picker', () => {
  /** 同一栏里依次是：周期、第一个单位、第二个单位。 */
  const pick = (index: number, option: string) => choose(t('cron.schedule'), option, index)
  const preset = (key: string) => pick(0, t(`cronSchedule.presets.${key}`))
  const summary = () => wrapper.get('.schedule-summary strong').text()
  const setTime = async (value: string) => {
    const input = wrapper.get('.schedule-row .time input')
    await input.setValue(value)
    await input.trigger('change')
    await flushPromises()
  }
  /** 界面上的说明与真正提交的表达式要一致。 */
  async function expectSchedule(text: string, expression: string) {
    expect(summary()).toBe(text)
    expect(wrapper.get('.schedule-summary code').text()).toBe(expression)
    const before = vi.mocked(cron.update).mock.calls.length
    await save()
    expect(cron.update).toHaveBeenCalledTimes(before + 1)
    expect(updated().cron_expression).toBe(expression)
  }

  it('runs at the chosen hour and minute', async () => {
    await open(saved)
    await setTime('18:05')
    await expectSchedule('每天 18:05', '5 18 * * *')
  })

  it('runs on the chosen weekdays and never on none', async () => {
    await open(saved)
    await preset('weekly')
    const day = async (n: number) => {
      const box = wrapper.findAll('.schedule-days label').find((l) => l.text() === t(`cronSchedule.days.${n}`))!
      await box.get('input').setValue(!(box.get('input').element as HTMLInputElement).checked)
      await flushPromises()
    }
    await day(3)
    await day(0)
    expect(summary()).toBe('每周一、周三、周日 09:00')
    await day(1)
    expect(summary()).toBe('每周三、周日 09:00')
    await day(3)
    // 最后一天取消不掉，否则表达式会悄悄退回周一。
    await day(0)
    await expectSchedule('每周日 09:00', '0 9 * * 0')
  })

  it('runs on the chosen days of the month', async () => {
    await open(saved)
    await preset('monthly')
    expect(wrapper.text()).not.toContain(t('cronSchedule.monthEnd'))
    await pick(1, t('cronSchedule.dayOfMonth', { n: 31 }))
    await pick(1, t('cronSchedule.dayOfMonth', { n: 15 }))
    expect(wrapper.text()).toContain(t('cronSchedule.monthEnd'))
    await expectSchedule('每月 1、15、31 日 09:00', '0 9 1,15,31 * *')
  })

  it('keeps the last day of the month selected', async () => {
    await open({ ...saved, cron_expression: '0 9 20 * *' })
    await pick(1, t('cronSchedule.dayOfMonth', { n: 20 }))
    expect(summary()).toBe('每月 20 日 09:00')
  })

  it('runs every few hours at the chosen minute', async () => {
    await open(saved)
    await preset('hourly')
    expect(summary()).toBe('每小时的第 00 分')
    await pick(1, t('cronSchedule.everyHours', { n: 6 }))
    await pick(2, t('cronSchedule.atMinute', { n: '20' }))
    await expectSchedule('每 6 小时，于第 20 分', '20 */6 * * *')
  })

  it('runs every few minutes and warns only when that is frequent', async () => {
    await open(saved)
    await preset('minutes')
    await pick(1, t('cronSchedule.everyMinutes', { n: 30 }))
    expect(wrapper.text()).not.toContain(t('cronSchedule.frequent'))
    await pick(1, t('cronSchedule.everyMinutes', { n: 10 }))
    expect(wrapper.text()).toContain(t('cronSchedule.frequent'))
    await expectSchedule('每 10 分钟', '*/10 * * * *')
  })

  it('submits a hand-written expression as typed', async () => {
    await open(saved)
    await preset('custom')
    expect(wrapper.text()).toContain(t('cronSchedule.customHint'))
    await wrapper.get('input[data-test="cron-expression"]').setValue('0 8-18 * * 1-5')
    await expectSchedule(t('cronSchedule.summary.custom'), '0 8-18 * * 1-5')
  })
})

describe('CronEditorDialog switching the AI employee', () => {
  const pickBot = (label: string) => choose(t('cron.bot'), label)
  const chatNames = async () => (await expand(t('cron.groups'))).map((o) => o.textContent!.trim())
  const recipients = () => ({ users: wrapper.getComponent(UserPicker).props('modelValue'), chats: field(t('cron.groups')).getComponent({ name: 'ElSelect' }).props('modelValue') })

  it('drops the previous employee’s recipients while creating', async () => {
    await open()
    await type(t('cron.name'), '晨报')
    await type(t('cron.prompt'), 'check')
    await pickBot('甲员工')
    await choose(t('cron.groups'), '甲员工的群')
    wrapper.getComponent(UserPicker).vm.$emit('update:modelValue', ['u1'])
    await flushPromises()
    expect(recipients()).toEqual({ users: ['u1'], chats: ['chat-b1'] })
    await pickBot('乙员工')
    expect(recipients()).toEqual({ users: [], chats: [] })
    expect(cron.notificationChats).toHaveBeenLastCalledWith('b2')
    expect(await chatNames()).toEqual(['乙员工的群'])
    await save()
    expect(created()).toMatchObject({ bot_id: 'b2', target_users: [], target_chats: [] })
  })

  it('keeps people who were picked before the first employee was chosen', async () => {
    await open()
    wrapper.getComponent(UserPicker).vm.$emit('update:modelValue', ['u1'])
    await flushPromises()
    await pickBot('甲员工')
    expect(recipients()).toEqual({ users: ['u1'], chats: [] })
  })

  it('ignores group options that arrive after another employee was chosen', async () => {
    let late!: (value: { id: string; name: string }[]) => void
    vi.mocked(cron.notificationChats).mockImplementationOnce(() => new Promise((resolve) => { late = resolve }))
    await open()
    await pickBot('甲员工')
    await pickBot('乙员工')
    late([{ id: 'chat-b1', name: '甲员工的群' }])
    await flushPromises()
    expect(await chatNames()).toEqual(['乙员工的群'])
  })

  it('keeps the saved recipients when another employee’s task is opened next', async () => {
    await open({ ...saved, target_chats: ['chat-b1'], target_users: ['u1'] })
    expect(recipients()).toEqual({ users: ['u1'], chats: ['chat-b1'] })
    await button(t('common.cancel'))!.trigger('click')
    await flushPromises()
    await (wrapper.vm as unknown as Editor).open({ ...saved, id: 'j2', bot_id: 'b2', target_chats: ['chat-b2'], target_users: ['u2'] })
    await flushPromises()
    expect(recipients()).toEqual({ users: ['u2'], chats: ['chat-b2'] })
    expect(wrapper.getComponent(UserPicker).text()).toContain('姓名-u2')
    await save()
    expect(updated()).toMatchObject({ bot_id: 'b2', target_users: ['u2'], target_chats: ['chat-b2'] })
  })

  it('says so when the employee’s groups cannot be loaded', async () => {
    vi.mocked(cron.notificationChats).mockRejectedValueOnce(new ApiError(502, 502, '群列表读取失败'))
    await open()
    await pickBot('甲员工')
    expect(messages()).toEqual(['群列表读取失败'])
  })
})

// 后端约定：null 保留已存的地址，空串清除，其余为新地址；地址本身从不返回给页面。
describe('CronEditorDialog webhook address', () => {
  const row = { ...saved, notify_webhook: true, has_webhook_url: true, notify_webhook_url: undefined }
  const address = () => wrapper.get<HTMLInputElement>('input[data-test="cron-webhook"]')

  it('keeps the stored address when only the name changes', async () => {
    await open(row)
    expect(address().element.value).toBe('')
    expect(address().attributes('placeholder')).toBe(t('notification.keepAddress'))
    await type(t('cron.name'), '新名称')
    await save()
    expect(updated()).toMatchObject({ name: '新名称', notify_webhook: true, notify_webhook_url: null })
  })

  it('replaces the address with a newly typed one, and keeps the old one if that is erased again', async () => {
    await open(row)
    await address().setValue('https://hooks.example.com/new')
    await save()
    expect(updated()).toMatchObject({ notify_webhook: true, notify_webhook_url: 'https://hooks.example.com/new' })
    await (wrapper.vm as unknown as Editor).open(row as CronOut)
    await flushPromises()
    expect(address().element.value).toBe('')
    await address().setValue('https://hooks.example.com/new')
    await address().setValue('')
    await save()
    expect(updated()).toMatchObject({ notify_webhook: true, notify_webhook_url: null })
  })

  it('removes the address and turns the notification off', async () => {
    await open(row)
    await button(t('notification.clearAddress'))!.trigger('click')
    await flushPromises()
    expect(wrapper.find('input[data-test="cron-webhook"]').exists()).toBe(false)
    await save()
    expect(updated()).toMatchObject({ notify_webhook: false, notify_webhook_url: '' })
  })

  it('offers removal only when an address is stored', async () => {
    await open({ ...row, has_webhook_url: false })
    expect(address().attributes('placeholder')).toContain('https://')
    expect(button(t('notification.clearAddress'))).toBeUndefined()
  })
})

describe('CronEditorDialog confirming a one-time task', () => {
  it.each(['cancel', 'close'])('saves nothing when the confirmation is dismissed with %s', async (action) => {
    const confirm = vi.spyOn(ElMessageBox, 'confirm').mockRejectedValueOnce(action)
    await open(once)
    await save()
    expect(confirm).toHaveBeenCalledTimes(1)
    expect(sent()).toBe(0)
    expect(visible()).toBe(true)
    expect(messages()).toEqual([])
    expect(wrapper.emitted('saved')).toBeUndefined()
    // 看清楚之后仍可以再保存一次。
    confirm.mockResolvedValueOnce('confirm' as never)
    await save()
    expect(cron.update).toHaveBeenCalledTimes(1)
    expect(visible()).toBe(false)
  })

  it('drops the one-time date when the task is changed to repeat', async () => {
    const confirm = vi.spyOn(ElMessageBox, 'confirm')
    await open({ ...once, cron_expression: '0 9 * * *' })
    await wrapper.get('.kind input[value="recurring"]').setValue(true)
    await save()
    expect(confirm).not.toHaveBeenCalled()
    expect(updated()).toMatchObject({ schedule_kind: 'recurring', run_at: null, cron_expression: '0 9 * * *' })
  })

  it('waits for the answer before sending anything', async () => {
    let answer!: (value: never) => void
    vi.spyOn(ElMessageBox, 'confirm').mockImplementationOnce(() => new Promise<never>((resolve) => { answer = resolve }))
    await open()
    await type(t('cron.name'), '提醒')
    await choose(t('cron.bot'), '甲员工')
    await type(t('cron.prompt'), 'check')
    await type(t('cron.emails'), 'a@example.com')
    await wrapper.get('.kind input[value="once"]').setValue(true)
    await pickDate(t('cronOnce.time'), future)
    await save()
    expect(sent()).toBe(0)
    answer('confirm' as never)
    await flushPromises()
    expect(created()).toMatchObject({ schedule_kind: 'once', run_at: future })
  })

  it('names every person, group and mailbox that will be notified', async () => {
    const confirm = vi.spyOn(ElMessageBox, 'confirm').mockResolvedValue('confirm' as never)
    vi.mocked(users.get).mockImplementation(async (id) => { if (id === 'gone') throw new ApiError(404, 404, '用户不存在'); return { id, display_name: `姓名-${id}`, login_name: null } as never })
    await open({ ...once, target_users: ['u1', 'gone'], target_chats: ['chat-b1', 'typed-id'], notify_emails: ['a@example.com'], notify_webhook: true, has_webhook_url: true })
    await save()
    expect(String(confirm.mock.calls[0]![0]).split('\n')[1]).toBe(`${t('cron.recipients')}: 姓名-u1、gone、甲员工的群、typed-id、a@example.com、${t('notification.webhook')}`)
  })

  it('names the creator when nobody else will be notified', async () => {
    const confirm = vi.spyOn(ElMessageBox, 'confirm').mockResolvedValue('confirm' as never)
    await open(once)
    await save()
    expect(confirm).toHaveBeenCalledWith(expect.stringContaining(`${t('cron.recipients')}: 姓名-creator · ${t('cronOnce.creator')}`), expect.anything())
  })

  it('names the signed-in user as the creator of a new task', async () => {
    const confirm = vi.spyOn(ElMessageBox, 'confirm').mockResolvedValue('confirm' as never)
    vi.spyOn(api, 'me').mockResolvedValue({ id: 'me', display_name: '本人' } as never)
    await open()
    await type(t('cron.name'), '提醒')
    await choose(t('cron.bot'), '甲员工')
    await type(t('cron.prompt'), 'check')
    await wrapper.get('.kind input[value="once"]').setValue(true)
    await pickDate(t('cronOnce.time'), future)
    await save()
    expect(confirm).toHaveBeenCalledWith(expect.stringContaining(`${t('cron.recipients')}: 本人 · ${t('cronOnce.creator')}`), expect.anything())
  })
})

describe('CronEditorDialog checks before saving', () => {
  it.each([[past, 0], [now.toISOString(), 0], [future, 1]])('an enabled task expiring at %s is sent %i times', async (expires, times) => {
    await open(saved)
    await pickDate(t('cron.expires'), expires)
    await save()
    expect(cron.update).toHaveBeenCalledTimes(times)
    expect(messages()).toEqual([t(times ? 'common.saved' : 'cron.expired')])
    if (times) expect(updated().expires_at).toBe(expires)
  })

  it('lets an expired task be saved while it is disabled', async () => {
    await open({ ...saved, expires_at: past })
    await save()
    expect(messages()).toEqual([t('cron.expired')])
    field(t('common.enable')).getComponent(ElSwitch).vm.$emit('update:modelValue', false)
    await flushPromises()
    await save()
    expect(updated()).toMatchObject({ enabled: false, expires_at: past })
  })

  it.each([past, now.toISOString(), null])('refuses to run once at %s', async (time) => {
    const confirm = vi.spyOn(ElMessageBox, 'confirm').mockResolvedValue('confirm' as never)
    await open(once)
    await pickDate(t('cronOnce.time'), time)
    await save()
    expect(messages()).toEqual([t('cronOnce.future')])
    expect(confirm).not.toHaveBeenCalled()
    expect(sent()).toBe(0)
  })

  it('still lets a one-time task that already ran be renamed', async () => {
    vi.spyOn(ElMessageBox, 'confirm').mockResolvedValue('confirm' as never)
    await open({ ...once, run_at: past, consumed_at: past })
    expect(wrapper.text()).toContain(t('cronOnce.consumed'))
    await type(t('cron.name'), '新名称')
    await save()
    expect(updated()).toMatchObject({ name: '新名称', run_at: past })
  })

  it('accepts mailboxes split by commas or lines and sends each one once', async () => {
    await open({ ...saved, notify_emails: ['a@example.com', 'b@example.com'] })
    expect(field(t('cron.emails')).get('textarea').element.value).toBe('a@example.com\nb@example.com')
    await type(t('cron.emails'), 'a@example.com, b@example.com\n a@example.com \n\nc@example.com,')
    await save()
    expect(updated().notify_emails).toEqual(['a@example.com', 'b@example.com', 'c@example.com'])
  })
})

describe('CronEditorDialog trying the precheck script', () => {
  const result = () => wrapper.find('.precheck-actions [role="status"]')
  const script = () => wrapper.get<HTMLTextAreaElement>('.precheck textarea')
  const expanded = () => wrapper.get('.precheck .el-collapse-item__header').attributes('aria-expanded')
  const tryIt = async () => { await button(t('cron.test'))!.trigger('click'); await flushPromises() }

  it('says whether the task would run, be skipped, or why the script failed', async () => {
    await open({ ...saved, precheck_script: 'def should_trigger(ctx):\n    return ctx' })
    // 已有脚本的任务打开就能看到脚本，没有的收着。
    expect(expanded()).toBe('true')
    expect(result().exists()).toBe(false)
    vi.mocked(cron.precheck).mockResolvedValueOnce({ status: 'ok', trigger: true, reason: '有新数据' })
    await tryIt()
    expect(cron.precheck).toHaveBeenLastCalledWith('def should_trigger(ctx):\n    return ctx')
    expect(result().text()).toBe(`${t('cron.willRun')} · 有新数据`)
    vi.mocked(cron.precheck).mockResolvedValueOnce({ status: 'ok', trigger: false, reason: '没有新数据' })
    await tryIt()
    expect(result().text()).toBe(`${t('cron.willSkip')} · 没有新数据`)
    vi.mocked(cron.precheck).mockResolvedValueOnce({ status: 'error', error: '第 2 行语法错误' })
    await tryIt()
    expect(result().text()).toBe('第 2 行语法错误')
    expect(sent()).toBe(0)
  })

  it('tries the sample script when none was written, without filling it in', async () => {
    vi.mocked(cron.precheck).mockResolvedValue({ status: 'ok', trigger: true, reason: 'ready' })
    await open(saved)
    expect(expanded()).toBe('false')
    await tryIt()
    const sample = script().attributes('placeholder')!
    expect(sample).toContain('def should_trigger(ctx):')
    expect(cron.precheck).toHaveBeenCalledWith(sample)
    expect(script().element.value).toBe('')
    await button(t('cron.template'))!.trigger('click')
    expect(script().element.value).toBe(sample)
    await save()
    expect(updated().precheck_script).toBe(sample)
  })

  it('reports a trial that could not be made', async () => {
    vi.mocked(cron.precheck).mockRejectedValueOnce(new ApiError(502, 502, '检查服务不可用'))
    await open(saved)
    await tryIt()
    expect(messages()).toEqual(['检查服务不可用'])
    expect(result().exists()).toBe(false)
  })

  it('does not carry a result over to the next task', async () => {
    vi.mocked(cron.precheck).mockResolvedValue({ status: 'ok', trigger: true, reason: 'ready' })
    await open(saved)
    await tryIt()
    expect(result().exists()).toBe(true)
    await button(t('common.cancel'))!.trigger('click')
    await flushPromises()
    await (wrapper.vm as unknown as Editor).open({ ...saved, id: 'j2' })
    await flushPromises()
    expect(result().exists()).toBe(false)
  })
})
