import { DOMWrapper, flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import ElementPlus, { ElMessage } from 'element-plus'
import { createPinia, setActivePinia } from 'pinia'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

vi.mock('@/api/admin', () => ({ bots: { list: vi.fn() }, users: { list: vi.fn() }, runtime: { queue: vi.fn(), tasks: vi.fn() } }))
vi.mock('@/api/workTasks', () => ({ workTasks: { create: vi.fn() } }))
vi.mock('@/api/apiAccess', () => ({ apiTokens: { list: vi.fn(), bots: vi.fn(), create: vi.fn() }, oauthGrants: { list: vi.fn() } }))
vi.mock('@/api/myAssistant', async (original) => ({
  ...(await original<typeof import('@/api/myAssistant')>()),
  myAssistant: { notes: vi.fn(), page: vi.fn(), savePage: vi.fn(), rescheduleFollowup: vi.fn() },
}))
vi.mock('@/api/runtimeNodes', () => ({ runtimeNodes: { list: vi.fn() } }))
vi.mock('@/api/workspace', () => ({ workspaceFleet: { usage: vi.fn() } }))
vi.mock('@/api/onboarding', () => ({ onboarding: { status: vi.fn() } }))
vi.mock('@/api/statistics', async (original) => ({ ...(await original<typeof import('@/api/statistics')>()), statistics: { get: vi.fn() } }))

import { bots, users } from '@/api/admin'
import { apiTokens, oauthGrants } from '@/api/apiAccess'
import { myAssistant, type NotePage } from '@/api/myAssistant'
import { runtimeNodes } from '@/api/runtimeNodes'
import { statistics } from '@/api/statistics'
import { workTasks } from '@/api/workTasks'
import AssistantNotes from '@/components/assistant/AssistantNotes.vue'
import FollowupActionDialog from '@/components/assistant/FollowupActionDialog.vue'
import WorkTaskCreateDialog from '@/components/workTasks/WorkTaskCreateDialog.vue'
import { i18n } from '@/i18n'
import { useAuthStore } from '@/stores/auth'
import HomeView from '@/views/HomeView.vue'
import MyApiTokensView from '@/views/MyApiTokensView.vue'
import { choose, flip, item, pickRadio, press, pressRepeatedly, type, typeAndLeave } from './helpers/formControls'

const t = i18n.global.t
const never = () => new Promise<never>(() => {})

let wrapper: VueWrapper
async function show(component: unknown, props: Record<string, unknown> = {}) {
  wrapper = mount(component as typeof AssistantNotes, {
    props: props as never, attachTo: document.body,
    global: { plugins: [ElementPlus, i18n], stubs: { AssistantTransfer: true, RouterLink: { template: '<a><slot /></a>' } } },
  }) as unknown as VueWrapper
  await flushPromises()
}

beforeEach(() => {
  setActivePinia(createPinia())
  useAuthStore().user = { id: 'me', role: 'member', display_name: 'Test', locale: 'zh' } as never
  for (const kind of ['success', 'info', 'warning', 'error'] as const) vi.spyOn(ElMessage, kind).mockReturnValue({ close: () => {} })
})
afterEach(() => {
  wrapper.unmount()
  document.body.innerHTML = ''
  vi.useRealTimers()
  vi.restoreAllMocks()
})

describe('new task form', () => {
  beforeEach(async () => {
    vi.mocked(users.list).mockReset().mockResolvedValue({ items: [], total: 0 } as never)
    vi.mocked(bots.list).mockReset().mockResolvedValue({ items: [{ id: 'b1', name: '数据助手' }], total: 1 } as never)
    vi.mocked(workTasks.create).mockReset().mockResolvedValue({ code: 'T-1' } as never)
    await show(WorkTaskCreateDialog, { modelValue: true })
    await type(item(wrapper, t('workTasks.taskTitle')), ' 查退货率 ')
  })

  it('hands the task over with the background, priority, deadline and assignee that were filled in', async () => {
    await type(item(wrapper, t('workTasks.oneLine')), '和上周比较')
    await type(item(wrapper, t('workTasks.briefInput')), '口径按退货单数除以签收单数')
    await pickRadio(item(wrapper, t('workTasks.assignee')), t('workTasks.aiEmployee'))
    await choose(item(wrapper, t('workTasks.assignee')), '数据助手')
    await choose(item(wrapper, t('workTasks.priority')), t('workTasks.priorities.urgent'))
    await typeAndLeave(item(wrapper, t('workTasks.due')), '2030-01-05 18:30:00')
    await flip(item(wrapper, t('workTasks.reviewRequired')))
    await press(wrapper, 'create-submit')
    expect(vi.mocked(workTasks.create).mock.calls).toEqual([[{
      title: '查退货率', summary: '和上周比较', brief: '口径按退货单数除以签收单数', assignee: { type: 'bot', id: 'b1' }, priority: 'urgent',
      due_at: expect.stringMatching(/^2030-01-05T18:30:00[+-]\d{2}:\d{2}$/), review_required: false, start: true,
    }]])
  })

  it('leaves a task without an assignee unstarted and does not decide its review', async () => {
    await press(wrapper, 'create-submit')
    expect(vi.mocked(workTasks.create).mock.calls).toEqual([[{
      title: '查退货率', summary: '', brief: '', assignee: null, priority: 'normal', due_at: null, review_required: null, start: false,
    }]])
  })

  it('creates one task however often create is pressed', async () => {
    vi.mocked(workTasks.create).mockImplementation(never)
    await pressRepeatedly(wrapper, 'create-submit')
    expect(workTasks.create).toHaveBeenCalledTimes(1)
  })
})

describe('personal token form', () => {
  beforeEach(async () => {
    vi.mocked(apiTokens.list).mockReset().mockResolvedValue([])
    vi.mocked(oauthGrants.list).mockReset().mockResolvedValue([])
    vi.mocked(apiTokens.bots).mockReset().mockResolvedValue([{ id: 'b1', name: '数据助手', bot_key: 'data', api_access: true }])
    vi.mocked(apiTokens.create).mockReset().mockResolvedValue({ token: 'demo-plaintext' } as never)
    await show(MyApiTokensView)
    await press(wrapper, 'create-token')
    await type(item(wrapper, t('apiAccess.tokens.name')), '工单系统')
    await choose(item(wrapper, t('apiAccess.tokens.bots')), '数据助手')
    await typeAndLeave(item(wrapper, t('apiAccess.tokens.days')), '30')
  })

  it('creates the token from its button and shows it once', async () => {
    await press(wrapper, 'submit-token')
    expect(vi.mocked(apiTokens.create).mock.calls).toEqual([['工单系统', ['b1'], 30]])
    expect(wrapper.get('[data-test="token-plaintext"]').text()).toBe('demo-plaintext')
  })

  it('creates one token however often confirm is pressed', async () => {
    vi.mocked(apiTokens.create).mockImplementation(never)
    await pressRepeatedly(wrapper, 'submit-token')
    expect(apiTokens.create).toHaveBeenCalledTimes(1)
  })
})

it('saves the typed title and summary of a note each in its own field', async () => {
  const note: NotePage = { path: '人/李四', title: '李四', summary: '采购', pinned: false, version: 3, size: 10, updated_by: 'owner', updated_at: '2026-11-12T08:00:00Z', body: '周一开会。' }
  vi.mocked(myAssistant.notes).mockReset().mockResolvedValue({ items: [note], locked: false })
  vi.mocked(myAssistant.page).mockReset().mockResolvedValue(note)
  vi.mocked(myAssistant.savePage).mockReset().mockResolvedValue(note)
  await show(AssistantNotes)
  await press(wrapper, t('assistant.notes.edit'))
  await type(item(wrapper, t('assistant.notes.title')), '李四（供应商）')
  await type(item(wrapper, t('assistant.notes.summary')), '采购负责人')
  await press(wrapper, t('assistant.notes.save'))
  expect(vi.mocked(myAssistant.savePage).mock.calls).toEqual([[{ path: '人/李四', title: '李四（供应商）', summary: '采购负责人', body: '周一开会。', pinned: false, version: 3 }]])
})

describe('rescheduling a follow-up', () => {
  const body = (selector: string) => new DOMWrapper(document.body.querySelector<HTMLElement>(selector)!)
  beforeEach(async () => {
    // 日历默认打开当月：把日期定在 2026-11，不随运行当天变化。
    vi.useFakeTimers({ toFake: ['Date'], now: new Date(2026, 10, 13, 12) })
    vi.mocked(myAssistant.rescheduleFollowup).mockReset().mockResolvedValue({} as never)
    await show(FollowupActionDialog, { today: '2026-11-13' })
    ;(wrapper.vm as unknown as { open: (action: string, row: { id: string }) => void }).open('reschedule', { id: 'F001' })
    await flushPromises()
  })
  async function submit() {
    await body('[data-test="action-submit"]').trigger('click')
    await flushPromises()
    return vi.mocked(myAssistant.rescheduleFollowup).mock.calls
  }

  it.each([['tomorrow', '2026-11-14'], ['nextWeek', '2026-11-20']])('moves it to the day the %s shortcut says', async (key, day) => {
    await body(`[data-test="quick-${key}"]`).trigger('click')
    expect(await submit()).toEqual([['F001', day, undefined]])
  })

  it('moves it to a day picked in the calendar, where today and earlier cannot be picked', async () => {
    await body('.fa-quick .el-date-editor input').trigger('mousedown')
    await body('.fa-quick .el-date-editor input').trigger('focus')
    await flushPromises()
    const days = Array.from(document.querySelectorAll('.el-date-table td')).filter((td) => !/prev-month|next-month/.test(td.className))
    const day = (n: number) => days.find((td) => td.textContent!.trim() === String(n))!
    expect([12, 13, 14, 18].map((n) => day(n).classList.contains('disabled'))).toEqual([true, true, false, false])
    await new DOMWrapper(day(18)).trigger('click')
    await flushPromises()
    expect(await submit()).toEqual([['F001', '2026-11-18', undefined]])
  })
})

it('tells exhausted, tight, normal and unknown accounts apart on the home page', async () => {
  const backend = (id: string, used: number | null) => ({
    id, model_provider: 'claude', is_active: true, unavailable_reason: null, account: id, bot_count: 1, health_status: 'healthy',
    rate_limit_5h_used_pct: used, rate_limit_5h_resets_at: null, rate_limit_7d_used_pct: used, rate_limit_7d_resets_at: null, rate_limit_probed_at: null,
  })
  // 恢复时间还没到的算已用完；已经过去的不算。
  const seat = (account: string, hours: number) => ({ id: 's1', label: '', active: true, login: 'ready', account, quota: { rate_limit_5h_used_pct: 10, exhausted_until: new Date(Date.now() + hours * 3600_000).toISOString() } })
  const node = (id: string, backends: unknown[], capabilities = {}) => ({ id, name: id, online: true, is_active: true, draining: false, active_calls: 0, max_concurrent: 4, capabilities, backends })
  vi.mocked(runtimeNodes.list).mockReset().mockResolvedValue([
    node('n1', [backend('full', 100), backend('hot', 85), backend('calm', 20), backend('blank', null)]),
    node('n2', [backend('waiting', 10)], { claude: { installed: true, login: 'ready', seats: [seat('waiting', 1)] } }),
    node('n3', [backend('recovered', 10)], { claude: { installed: true, login: 'ready', seats: [seat('recovered', -1)] } }),
  ] as never)
  vi.mocked(statistics.get).mockReset().mockResolvedValue({
    start: '2026-09-01', end: '2026-09-01', timezone: 'UTC', total: { cost_usd: null, cost_usd_measured: 0, messages: 0, input_tokens: 0, output_tokens: 0 }, daily: [],
  } as never)
  await show(HomeView)
  const rows = wrapper.findAll('[data-test="home-runtime-quota"] .quota-row:not(.head)')
  const shown = Object.fromEntries(rows.map((row) => {
    const tag = row.get('.el-tag')
    return [row.get('.account').text(), [tag.text(), tag.classes().find((name) => /^el-tag--(danger|warning|success|info)$/.test(name))]]
  }))
  expect(shown).toEqual({
    full: ['已用完', 'el-tag--danger'], waiting: ['已用完', 'el-tag--danger'], hot: ['紧张', 'el-tag--warning'], calm: ['正常', 'el-tag--success'], recovered: ['正常', 'el-tag--success'], blank: ['没读到', 'el-tag--info'],
  })
})
