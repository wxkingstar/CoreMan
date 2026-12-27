import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import ElementPlus, { ElMessage } from 'element-plus'
import { createPinia, setActivePinia } from 'pinia'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { createMemoryHistory, createRouter } from 'vue-router'

vi.mock('@/api/admin', () => ({ bots: { list: vi.fn() }, users: { list: vi.fn() } }))
vi.mock('@/api/workTasks', () => ({
  workTasks: { get: vi.fn(), create: vi.fn(), assign: vi.fn(), start: vi.fn(), attachments: vi.fn(), writes: vi.fn() },
}))

import { bots, users } from '@/api/admin'
import { workTasks } from '@/api/workTasks'
import AssigneePicker from '@/components/workTasks/AssigneePicker.vue'
import WorkTaskCreateDialog from '@/components/workTasks/WorkTaskCreateDialog.vue'
import { i18n } from '@/i18n'
import WorkTaskDetailView from '@/views/WorkTaskDetailView.vue'

const t = i18n.global.t
const PEOPLE = [{ id: 'u1', display_name: '李雷', login_name: 'lilei' }, { id: 'u2', display_name: '', login_name: 'hanmeimei' }]
const BOTS = [{ id: 'b1', name: '数据助手' }]

function detail(extra: Record<string, unknown> = {}) {
  return {
    id: 7, code: 'T-7', title: '查上周退货率', summary: '', status: 'todo', source: 'web', mirror: false, platform: null, chat_id: null,
    requester_name: '李雷', requester: { type: 'human', id: 'u1', name: '李雷' }, principal: { type: 'human', id: 'u1', name: '李雷' },
    assignee: { type: 'bot', id: 'b1', name: '数据助手' }, reviewer: null, dispatcher: null, review_required: true, priority: 'normal',
    due_at: null, start_mode: 'manual', claimed_at: null, needs_drive: false, can_wake: false, now: '等数据助手', ask: null, can_manage: true,
    related_codes: [], linked: {}, artifacts: [], watching: false, watchers: [], parent: null, children: [], events: [],
    created_at: '2026-01-05T00:00:00Z', updated_at: '2026-01-05T00:00:00Z', closed_at: null,
    overview: {
      state: 'running', steps_done: 0, steps_total: 0, asks: [], doing: [], plan: [], done: [], aftercare: [], decisions: [], stalled: null, latest: null,
    },
    agent: { brief: '', digest: '', report: '', waiting_on: null, runs: [], decision: null },
    ...extra,
  }
}

let wrapper: VueWrapper
const toasts = () => [...document.querySelectorAll('.el-message')].map(m => m.textContent)
const picker = () => wrapper.getComponent(AssigneePicker)
const options = () => picker().findAllComponents({ name: 'ElOption' })

/** 像人一样点「同事 / AI 员工」。 */
async function switchTo(kind: 'human' | 'bot') {
  await picker().get(`input[value="${kind}"]`).setValue(true)
  await flushPromises()
}
async function pick(id: string) {
  await picker().get('.el-select__wrapper').trigger('click')
  await flushPromises()
  await options().find(o => o.props('value') === id)!.trigger('click')
  await flushPromises()
}

beforeEach(() => {
  vi.resetAllMocks()
  setActivePinia(createPinia())
  vi.mocked(users.list).mockResolvedValue({ items: PEOPLE } as never)
  vi.mocked(bots.list).mockResolvedValue({ items: BOTS } as never)
  vi.mocked(workTasks.writes).mockResolvedValue([])
  vi.mocked(workTasks.attachments).mockResolvedValue([])
})
afterEach(() => {
  wrapper.unmount()
  ElMessage.closeAll()
  document.body.innerHTML = ''
  vi.useRealTimers()
})

describe('AssigneePicker', () => {
  function open(props: Record<string, unknown> = {}) {
    wrapper = mount(AssigneePicker, {
      props: { modelValue: null, 'onUpdate:modelValue': (v: unknown) => wrapper.setProps({ modelValue: v } as never), ...props } as never,
      global: { plugins: [ElementPlus, i18n] }, attachTo: document.body,
    })
    return flushPromises()
  }
  const emitted = () => wrapper.emitted('update:modelValue')?.map(e => e[0])
  /** 输入停下来才去搜，时钟拨过这段等待。 */
  async function type(keyword: string) {
    await wrapper.get('.el-select__wrapper').trigger('click')
    await wrapper.get('input.el-select__input').setValue(keyword)
    await vi.advanceTimersByTimeAsync(1000)
    await flushPromises()
  }

  it('looks up active people by what was typed and hands back the one picked', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'Date'] })
    await open()
    expect(options().map(o => o.props('label'))).toEqual(['李雷', 'hanmeimei'])
    await type('韩')
    expect(users.list).toHaveBeenLastCalledWith(expect.objectContaining({ keyword: '韩', status: 'active' }))
    expect(bots.list).not.toHaveBeenCalled()
    await options().find(o => o.props('value') === 'u2')!.trigger('click')
    expect(emitted()).toEqual([{ type: 'human', id: 'u2' }])
  })

  it('looks up enabled Feishu AI employees after switching, and drops the person picked before', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'Date'] })
    await open({ modelValue: { type: 'human', id: 'u1' } })
    await switchTo('bot')
    expect(emitted()).toEqual([null])
    expect(options().map(o => [o.props('value'), o.props('label')])).toEqual([['b1', '数据助手']])
    await type('数据')
    expect(bots.list).toHaveBeenLastCalledWith(expect.objectContaining({ keyword: '数据', scope: 'all', platform: 'feishu', enabled: true }))
    await options()[0].trigger('click')
    expect(emitted()).toEqual([null, { type: 'bot', id: 'b1' }])
  })

  it('opens on what was picked before, and can be cleared to nobody', async () => {
    await open({ modelValue: { type: 'bot', id: 'b1' } })
    expect(users.list).not.toHaveBeenCalled()
    expect(wrapper.get('.el-select').text()).toContain('数据助手')
    await wrapper.get('.el-select').trigger('mouseenter')
    await wrapper.get('.el-select__clear').trigger('click')
    expect(emitted()).toEqual([null])
  })

  it('offers AI employees only when locked to them', async () => {
    await open({ kind: 'bot', lockKind: true })
    expect(options().map(o => o.props('value'))).toEqual(['b1'])
    expect(wrapper.find('input[value="human"]').exists()).toBe(false)
    await pick('b1')
    expect(emitted()).toEqual([{ type: 'bot', id: 'b1' }])
  })

  it('offers nobody when the lookup fails', async () => {
    await open()
    vi.mocked(bots.list).mockRejectedValue(new Error('network down'))
    await switchTo('bot')
    expect(options()).toHaveLength(0)
    expect(wrapper.get('.el-select__wrapper').classes()).not.toContain('is-disabled')
    // 切回同事照样能选。
    await switchTo('human')
    expect(options()).toHaveLength(2)
  })
})

describe('creating a task', () => {
  const el = <T extends HTMLElement>(name: string) => document.querySelector<T>(`[data-test="${name}"]`)!
  const title = () => document.querySelector<HTMLInputElement>('input[data-test="create-title"], [data-test="create-title"] input')!
  const summary = () => document.querySelector<HTMLInputElement>(`input[placeholder="${t('workTasks.oneLinePlaceholder')}"]`)!
  const brief = () => document.querySelector<HTMLTextAreaElement>('[data-test="work-task-create"] textarea, .el-dialog textarea')!
  async function write(field: HTMLInputElement | HTMLTextAreaElement, text: string) {
    field.value = text
    field.dispatchEvent(new Event('input'))
    await flushPromises()
  }
  async function press(name: string) {
    el(name).click()
    await flushPromises()
  }
  async function open() {
    wrapper = mount(WorkTaskCreateDialog, { props: { modelValue: true }, global: { plugins: [ElementPlus, i18n] }, attachTo: document.body })
    await flushPromises()
    await write(title(), '查上周退货率')
  }

  it('leaves the AI employee waiting when "start now" is switched off', async () => {
    vi.mocked(workTasks.create).mockResolvedValue(detail() as never)
    await open()
    await switchTo('bot')
    await pick('b1')
    await press('create-start')
    expect(document.querySelector('.create-hint')?.textContent).toContain(t('workTasks.manualStartHint'))
    await press('create-submit')
    expect(workTasks.create).toHaveBeenCalledExactlyOnceWith(
      expect.objectContaining({ assignee: { type: 'bot', id: 'b1' }, start: false, review_required: true }),
    )
    // 建下一件时一切从头：没有执行人，AI 员工又是默认开工。
    await write(title(), '整理退货原因')
    await press('create-submit')
    expect(workTasks.create).toHaveBeenLastCalledWith(expect.objectContaining({ assignee: null, start: false, review_required: null }))
    await write(title(), '整理退货原因')
    await pick('b1')
    await press('create-submit')
    expect(workTasks.create).toHaveBeenLastCalledWith(expect.objectContaining({ assignee: { type: 'bot', id: 'b1' }, start: true }))
  })

  it('does not ask for review when that is switched off', async () => {
    vi.mocked(workTasks.create).mockResolvedValue(detail() as never)
    await open()
    await switchTo('bot')
    await pick('b1')
    const row = [...document.querySelectorAll('.el-form-item')].find(item => item.textContent?.includes(t('workTasks.reviewRequired')))
    row!.querySelector<HTMLElement>('.el-switch')!.click()
    await flushPromises()
    await press('create-submit')
    expect(workTasks.create).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({ start: true, review_required: false }))
  })

  it('sends neither start nor review when a person takes it', async () => {
    vi.mocked(workTasks.create).mockResolvedValue(detail() as never)
    await open()
    await pick('u1')
    expect(el('create-start')).toBeNull()
    await press('create-submit')
    expect(workTasks.create).toHaveBeenCalledExactlyOnceWith(
      expect.objectContaining({ assignee: { type: 'human', id: 'u1' }, start: false, review_required: null }),
    )
  })

  it('keeps the form open with everything typed when creating fails, and clears it only once it is created', async () => {
    const created = detail()
    vi.mocked(workTasks.create).mockRejectedValueOnce(new Error('network down')).mockResolvedValueOnce(created as never)
    await open()
    await write(summary(), '看看是不是变多了')
    await write(brief(), '口径按退货单数除以签收单数，和前一周比较')
    await switchTo('bot')
    await pick('b1')
    await press('create-submit')
    expect(toasts()).toEqual(['network down'])
    expect(wrapper.emitted('update:modelValue')).toBeUndefined()
    expect(wrapper.emitted('created')).toBeUndefined()
    expect(title().value).toBe('查上周退货率')
    expect(brief().value).toBe('口径按退货单数除以签收单数，和前一周比较')
    expect(summary().value).toBe('看看是不是变多了')
    await press('create-submit')
    const [first, second] = vi.mocked(workTasks.create).mock.calls.map(c => c[0])
    expect(second).toEqual(first)
    expect(second).toMatchObject({ brief: '口径按退货单数除以签收单数，和前一周比较', assignee: { type: 'bot', id: 'b1' } })
    expect(wrapper.emitted('created')).toEqual([[created]])
    expect(wrapper.emitted('update:modelValue')).toEqual([[false]])
    expect(title().value).toBe('')
    expect(summary().value).toBe('')
    expect(brief().value).toBe('')
  })
})

describe('on the task page', () => {
  async function open(extra: Record<string, unknown> = {}) {
    vi.mocked(workTasks.get).mockResolvedValue(detail(extra) as never)
    const router = createRouter({
      history: createMemoryHistory(),
      routes: [{ path: '/work-tasks', name: 'work-tasks', component: { template: '<div />' } }, { path: '/work-tasks/:code', name: 'work-task', component: WorkTaskDetailView }],
    })
    await router.push('/work-tasks/T-7')
    // 操作按钮会挪到全貌下面，要挂在文档里才找得到。
    wrapper = mount(WorkTaskDetailView, { global: { plugins: [ElementPlus, i18n, router] }, attachTo: document.body })
    await flushPromises()
  }
  async function press(name: string) {
    await wrapper.get(`[data-test="${name}"]`).trigger('click')
    await flushPromises()
  }

  it('assigns to an AI employee without starting it when "start now" is switched off', async () => {
    vi.mocked(workTasks.assign).mockResolvedValue(detail() as never)
    await open()
    await press('assign')
    await switchTo('bot')
    await pick('b1')
    await press('assign-start')
    expect(wrapper.get('[data-test="assign-box"]').text()).toContain(t('workTasks.manualStartHint'))
    await press('assign-submit')
    expect(workTasks.assign).toHaveBeenCalledExactlyOnceWith('T-7', { assignee: { type: 'bot', id: 'b1' }, note: '', start: false })
    // 上次关掉的不带到下一次：再打开又是默认开工。
    await press('assign')
    await switchTo('bot')
    await pick('b1')
    await press('assign-submit')
    expect(workTasks.assign).toHaveBeenLastCalledWith('T-7', { assignee: { type: 'bot', id: 'b1' }, note: '', start: true })
  })

  it('never starts anything when a person takes it', async () => {
    vi.mocked(workTasks.assign).mockResolvedValue(detail() as never)
    await open()
    await press('assign')
    await pick('u2')
    expect(wrapper.find('[data-test="assign-start"]').exists()).toBe(false)
    await press('assign-submit')
    expect(workTasks.assign).toHaveBeenCalledExactlyOnceWith('T-7', { assignee: { type: 'human', id: 'u2' }, note: '', start: false })
  })

  it('says whose question it is only when answering for someone else', async () => {
    const asked = (id: string, name: string, mine: boolean) => ({
      id, code: 'T-7', kind: 'question', to: { type: 'human', id, name }, question: `问${name}`, why: '', context: '',
      options: [{ key: 'ok', label: '同意' }], other: true, needs_text: ['other'], mine, can_answer: true,
    })
    await open({ overview: { ...detail().overview, asks: [asked('u1', '李雷', true), asked('u2', '韩梅梅', false)] } })
    const cards = wrapper.findAll('[data-test="work-task-ask"]').map(card => card.text())
    expect(cards).toHaveLength(2)
    expect(cards[0]).not.toContain(t('workTasks.onBehalf', { name: '李雷' }))
    expect(cards[1]).toContain(t('workTasks.onBehalf', { name: '韩梅梅' }))
  })

  it('wakes an AI employee that is waiting for something', async () => {
    vi.mocked(workTasks.start).mockResolvedValue(detail({ now: '数据助手接着做了' }) as never)
    await open({ status: 'waiting', can_wake: true })
    expect(wrapper.find('[data-test="start-task"]').exists()).toBe(false)
    expect(wrapper.get('[data-test="wake-task"]').text()).toBe(t('workTasks.wake'))
    await press('wake-task')
    expect(workTasks.start).toHaveBeenCalledExactlyOnceWith('T-7')
    expect(wrapper.text()).toContain('数据助手接着做了')
    expect(wrapper.find('[data-test="wake-task"]').exists()).toBe(false)
  })

  it('offers only one way to get it going', async () => {
    await open({ needs_drive: true, can_wake: true })
    expect(wrapper.find('[data-test="start-task"]').exists()).toBe(true)
    expect(wrapper.find('[data-test="wake-task"]').exists()).toBe(false)
  })
})
