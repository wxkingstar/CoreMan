import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { createPinia, setActivePinia } from 'pinia'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { createMemoryHistory, createRouter } from 'vue-router'

const task = vi.hoisted(() => ({
  id: 7, code: 'T-7', title: '查上周退货率', summary: '算出上周退货率并和前一周比较', status: 'todo', source: 'web', mirror: false,
  platform: null, chat_id: null, requester_name: '李雷',
  requester: { type: 'human', id: 'u1', name: '李雷' }, principal: { type: 'human', id: 'u1', name: '李雷' },
  assignee: { type: 'bot', id: 'b1', name: '数据助手' }, reviewer: { type: 'human', id: 'u1', name: '李雷' },
  dispatcher: null, review_required: true, priority: 'normal', due_at: null,
  start_mode: 'manual', claimed_at: null, needs_drive: true,
  now: '数据助手还没开工。在飞书里对它说「做 T-7」，或给它配定时领取。',
  ask: null, can_manage: true, related_codes: [], artifacts: [],
  created_at: '2026-11-02T00:00:00Z', updated_at: '2026-11-02T00:00:00Z', closed_at: null,
}))
const asked = vi.hoisted(() => ({
  id: 8, code: 'T-8', title: '订团建场地', summary: '', status: 'todo', source: 'web', mirror: false,
  platform: null, chat_id: null, requester_name: '李雷',
  requester: { type: 'human', id: 'u1', name: '李雷' }, principal: { type: 'human', id: 'u1', name: '李雷' },
  assignee: { type: 'human', id: 'u2', name: '韩梅梅' }, reviewer: null,
  dispatcher: null, review_required: false, priority: 'urgent', due_at: null,
  start_mode: 'manual', claimed_at: null, needs_drive: false,
  now: '等韩梅梅回答：李雷把「订团建场地」交给你，接不接？',
  ask: {
    id: 'a1', kind: 'accept', to: { type: 'human', id: 'u2', name: '韩梅梅' },
    question: '李雷把「订团建场地」交给你，接不接？', why: '',
    options: [{ key: 'accept', label: '接受' }, { key: 'decline', label: '拒绝' }],
    other: true, needs_text: ['decline', 'other', 'reject'], mine: true, can_answer: true,
  },
  can_manage: true, related_codes: [], artifacts: [],
  created_at: '2026-11-02T00:00:00Z', updated_at: '2026-11-02T00:00:00Z', closed_at: null,
}))
vi.mock('@/api/workTasks', () => ({
  workTasks: {
    writes: vi.fn().mockResolvedValue([]),
    list: vi.fn().mockResolvedValue({ items: [task, asked], counts: { todo: 2 }, needs_me: 2 }),
    get: vi.fn().mockResolvedValue({
      ...task,
      related_codes: ['T-5'],
      linked: { 'T-5': { title: '算上上周退货率', status: 'done' }, 'T-9': { title: '拉退货明细', status: 'in_progress' } },
      watching: false, watchers: [], parent: null,
      children: [{ ...task, code: 'T-9', title: '拉退货明细', status: 'in_progress', now: '数据助手在拉明细' }],
      overview: {
        state: 'need_human', steps_done: 1, steps_total: 3,
        asks: [{ ...asked.ask, code: 'T-7-Q1', title: '问：退货率按单数还是按金额算？', question: '退货率按单数还是按金额算？', options: [{ key: 'o1', label: '按单数' }], mine: true, can_answer: true }],
        doing: [{
          code: 'T-9', title: '拉退货明细', status: 'in_progress', kind: 'running', question: false,
          assignee: { type: 'bot', id: 'b1', name: '数据助手' }, since: '2026-11-02T00:00:00Z', closed_at: null,
          note: '明细拉了一半', note_at: '2026-11-02T00:05:00Z',
        }],
        plan: ['和前一周比较'],
        done: [{
          code: 'T-6', title: '确认口径', status: 'done', kind: 'done', question: false,
          assignee: { type: 'bot', id: 'b1', name: '数据助手' }, since: '2026-11-02T00:00:00Z', closed_at: '2026-11-02T00:04:00Z',
          note: '口径按退货单数除以签收单数', note_at: null,
        }],
        aftercare: [], decisions: [], stalled: null,
        latest: { text: '口径已定，正在拉明细', at: '2026-11-02T00:06:00Z', actor_name: '数据助手' },
      },
      events: [
        { id: 1, kind: 'created', actor_type: 'human', actor_name: '李雷', human_text: '李雷建了任务', agent_detail: { brief: '口径按退货单数除以签收单数' }, created_at: '2026-11-02T00:00:00Z', milestone: true },
        { id: 3, kind: 'subtask', actor_type: 'bot', actor_name: '数据助手', human_text: '拆出 T-9：拉退货明细', agent_detail: {}, created_at: '2026-11-02T00:00:00Z', milestone: false },
        { id: 2, kind: 'started', actor_type: 'bot', actor_name: '数据助手', human_text: '', agent_detail: { tool: 'query' }, created_at: '2026-11-02T00:00:00Z', milestone: false },
      ],
      agent: { brief: '统计上周退货率，口径按退货单数除以签收单数', digest: '', report: '总结论：退货率 4.2%', waiting_on: null, runs: [], decision: null },
    }),
    events: vi.fn(),
    markdown: vi.fn().mockResolvedValue('# T-7 查上周退货率\n\n- 状态：待开始\n'),
    answer: vi.fn().mockResolvedValue({ ...asked, ask: null, status: 'in_progress' }),
    start: vi.fn(),
    startFollowUps: vi.fn(),
    comment: vi.fn(),
    assign: vi.fn(),
    complete: vi.fn(),
    cancel: vi.fn(),
    reopen: vi.fn(),
    create: vi.fn(),
    stats: vi.fn().mockResolvedValue({
      days: 30, handoffs_per_task: 1.5, agent_first_pass_rate: 0.8, agent_reviewed: 5,
      by_source: [
        { source: 'web', record: false, created: 4, done: 3, avg_hours: 2.5 },
        { source: 'api', record: true, created: 3, done: 2, avg_hours: 1.2 },
      ],
      backlog: [{ assignee: { type: 'human', id: 'u2', name: '韩梅梅' }, open: 4, overdue: 1 }],
    }),
  },
}))

import { workTasks } from '@/api/workTasks'
import { installPageMemory } from '@/composables/usePageMemory'
import { i18n } from '@/i18n'
import { useAuthStore } from '@/stores/auth'
import WorkTaskCreateDialog from '@/components/workTasks/WorkTaskCreateDialog.vue'
import WorkTaskDetailView from '@/views/WorkTaskDetailView.vue'
import WorkTasksView from '@/views/WorkTasksView.vue'

function makeRouter() {
  return createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: '/work-tasks', name: 'work-tasks', component: WorkTasksView },
      { path: '/work-tasks/:code', name: 'work-task', component: WorkTaskDetailView },
      { path: '/my-credentials', name: 'my-credentials', component: { template: '<div />' } },
    ],
  })
}

describe('WorkTasksView', () => {
  beforeEach(() => setActivePinia(createPinia()))

  it('opens on "needs me" and shows who has it, the start mode and the choice inline', async () => {
    const router = makeRouter()
    await router.push('/work-tasks')
    const wrapper = mount(WorkTasksView, { global: { plugins: [ElementPlus, i18n, router] } })
    await flushPromises()
    expect(workTasks.list).toHaveBeenCalledWith(expect.objectContaining({ view: 'needs_me' }))
    expect(wrapper.text()).toContain('T-7')
    expect(wrapper.text()).toContain(i18n.global.t('workTasks.needsDrive'))
    expect(wrapper.text()).toContain('还没开工')
    // AI 员工名字后面是小图标（指上去提示是 AI），不再写「（AI）」。
    expect(wrapper.text()).toContain('数据助手')
    expect(wrapper.text()).not.toContain('（AI）')
    expect(wrapper.find('[data-test="ai-mark"]').attributes('aria-label')).toBe(i18n.global.t('workTasks.aiHint'))
    // 问我的事项直接在行里点。
    const ask = wrapper.find('[data-test="work-task-ask"]')
    expect(ask.text()).toContain('接不接')
    expect(ask.text()).toContain(i18n.global.t('workTasks.other'))
    await ask.find('[data-test="ask-option-accept"]').trigger('click')
    await flushPromises()
    expect(workTasks.answer).toHaveBeenCalledWith('T-8', { ask_id: 'a1', option: 'accept', text: '' })
    expect(workTasks.get).not.toHaveBeenCalled()
  })

  it('says that several tasks wait for the same GitHub token', async () => {
    vi.mocked(workTasks.list).mockResolvedValue({
      items: [task, asked], counts: { todo: 2 }, needs_me: 1,
      same_cause: [{ kind: 'github_token', repo: '', tasks: [{ code: 'T-7', title: '甲', repos: ['o/a'] }, { code: 'T-8', title: '乙', repos: ['o/a', 'o/b'] }] }],
    } as never)
    const router = makeRouter()
    await router.push('/work-tasks')
    const wrapper = mount(WorkTasksView, { global: { plugins: [ElementPlus, i18n, router] } })
    await flushPromises()
    const shared = wrapper.get('[data-test="same-cause"]')
    expect(shared.text()).toContain(i18n.global.t('workTasks.sameToken.missing', { n: 2 }))
    expect(shared.text()).toContain('o/a、o/b')
    expect(shared.findAll('a').map(a => a.attributes('href'))).toEqual(['/work-tasks/T-7', '/work-tasks/T-8', '/my-credentials'])
    // 换到别的栏不显示。
    await wrapper.findAll('[data-test="work-task-views"] input')[3].setValue(true)
    await flushPromises()
    expect(wrapper.find('[data-test="same-cause"]').exists()).toBe(false)
  })

  it('shows what I started under what needs me, and keeps automatic records out unless asked', async () => {
    const going = { ...task, id: 12, code: 'T-12', title: '对接仓储系统', status: 'in_progress', needs_drive: false, now: '数据助手处理中' }
    // 「待我处理」一次、「我发起且还在进行的」一次：后一次里已经在上面列过的不再重复。
    vi.mocked(workTasks.list).mockImplementation(async (params = {}) => (
      params.unfinished
        ? { items: [task, going], counts: {}, needs_me: 2 }
        : { items: [task, asked], counts: { todo: 2 }, needs_me: 2, upcoming: [{ code: 'T-12', title: '对接仓储系统', step: '请李雷同意合并' }] }
    ) as never)
    const router = makeRouter()
    await router.push('/work-tasks')
    const wrapper = mount(WorkTasksView, { global: { plugins: [ElementPlus, i18n, router] } })
    await flushPromises()
    expect(workTasks.list).toHaveBeenCalledWith(expect.objectContaining({ view: 'created', unfinished: true }))
    const mine = wrapper.find('[data-test="tasks-mine"]')
    expect(mine.find('h4').text()).toBe(i18n.global.t('workTasks.myOpen'))
    expect(mine.text()).toContain('对接仓储系统')
    expect(mine.text()).not.toContain('查上周退货率')
    // 后面的步骤点到我名字的事：提前列出来，点了进那件事。
    const coming = wrapper.find('[data-test="tasks-upcoming"]')
    expect(coming.text()).toContain('请李雷同意合并')
    expect(coming.text()).toContain('对接仓储系统')
    // 换到「全部」：只剩一张表，默认不带自动记录，勾上才带，并记在地址里。
    const tabs = wrapper.findAll('[data-test="work-task-views"] input')
    await tabs[3].setValue(true)
    await flushPromises()
    expect(wrapper.find('[data-test="tasks-mine"]').exists()).toBe(false)
    expect(wrapper.find('[data-test="tasks-upcoming"]').exists()).toBe(false)
    expect(vi.mocked(workTasks.list).mock.lastCall?.[0]).toMatchObject({ view: 'all', records: undefined })
    await wrapper.find('[data-test="show-records"] input').setValue(true)
    await flushPromises()
    expect(vi.mocked(workTasks.list).mock.lastCall?.[0]).toMatchObject({ view: 'all', records: true })
    expect(router.currentRoute.value.query.records).toBe('1')
    vi.mocked(workTasks.list).mockResolvedValue({ items: [task, asked], counts: { todo: 2 }, needs_me: 2 } as never)
  })

  it('asks for a reason before declining', async () => {
    const router = makeRouter()
    await router.push('/work-tasks')
    const wrapper = mount(WorkTasksView, { global: { plugins: [ElementPlus, i18n, router] } })
    await flushPromises()
    vi.mocked(workTasks.answer).mockClear()
    const ask = wrapper.find('[data-test="work-task-ask"]')
    await ask.find('[data-test="ask-option-decline"]').trigger('click')
    await flushPromises()
    expect(workTasks.answer).not.toHaveBeenCalled()
    expect(ask.find('[data-test="ask-submit"]').attributes('disabled')).toBeDefined()
    await ask.find('textarea[data-test="ask-text"]').setValue('这周没空')
    await ask.find('[data-test="ask-submit"]').trigger('click')
    await flushPromises()
    expect(workTasks.answer).toHaveBeenCalledWith('T-8', { ask_id: 'a1', option: 'decline', text: '这周没空' })
  })

  it('opens a task on the whole picture, with the human history and the folded agent layer below', async () => {
    const router = makeRouter()
    await router.push('/work-tasks/T-7')
    const wrapper = mount(WorkTaskDetailView, { global: { plugins: [ElementPlus, i18n, router] }, attachTo: document.body })
    await flushPromises()
    expect(workTasks.get).toHaveBeenCalledWith('T-7', undefined, 100)
    const drawer = wrapper.element
    expect(drawer.querySelector('[data-test="back-to-list"]')).not.toBeNull()
    // 首屏是全貌：状态与进度、最新一句、目标、要你定的、正在做、接下来、已完成。
    const overview = wrapper.find('[data-test="work-task-overview"]')
    expect(overview.find('[data-test="overview-state"]').text()).toBe(i18n.global.t('workTasks.overview.states.need_human'))
    expect(overview.find('[data-test="overview-progress"]').text()).toBe(i18n.global.t('workTasks.overview.progress', { done: 1, total: 3 }))
    expect(overview.find('[data-test="overview-latest"]').text()).toContain('口径已定，正在拉明细')
    expect(overview.find('[data-test="overview-goal"]').text()).toContain('算出上周退货率并和前一周比较')
    expect(overview.find('[data-test="overview-asks"]').text()).toContain(i18n.global.t('workTasks.overview.needYou'))
    expect(overview.find('[data-test="overview-plan"]').text()).toContain('和前一周比较')
    expect(overview.find('[data-test="overview-done"]').text()).toContain('口径按退货单数除以签收单数')
    expect(overview.find('[data-test="overview-done"]').text()).toContain(i18n.global.t('workTasks.overview.took', { d: i18n.global.t('workTasks.overview.durMin', { m: 4 }) }))
    // 有问题要定时，「现在」那句只是重复，不再写；标题下面一行写谁在做、谁要的。
    expect(drawer.querySelector('[data-test="work-task-now"]')).toBeNull()
    expect(wrapper.find('[data-test="work-task-meta"]').text()).toContain('数据助手')
    expect(wrapper.find('[data-test="work-task-meta"]').text()).toContain(i18n.global.t('workTasks.needsDrive'))
    // 下面某一步的问题在这一页就能答，答完重新取这一页。
    vi.mocked(workTasks.get).mockClear()
    await overview.find('[data-test="ask-option-o1"]').trigger('click')
    await flushPromises()
    expect(workTasks.answer).toHaveBeenCalledWith('T-7-Q1', { ask_id: 'a1', option: 'o1', text: '' })
    expect(workTasks.get).toHaveBeenCalledWith('T-7', undefined, 100)
    // 属性表收在「任务信息」里，默认折叠。
    expect(drawer.querySelector('[data-test="task-info"] .el-collapse-item.is-active')).toBeNull()
    // 执行人、发起人、代表人、验收人这些名词都能指上去看解释，三种语言都写了。
    const terms = [...drawer.querySelectorAll('[data-test="task-info"] [data-test="task-term"]')].map(el => el.getAttribute('data-term'))
    expect(terms).toEqual(expect.arrayContaining(['assignee', 'requester', 'principal', 'reviewer']))
    for (const locale of ['zh', 'en', 'ja'] as const) {
      const defined = i18n.global.getLocaleMessage(locale).workTasks.terms as Record<string, { name: string; body: string }>
      for (const term of ['assignee', 'requester', 'principal', 'reviewer', 'dispatcher', 'needsDrive', 'autoStart', 'claimed']) {
        expect(defined[term].name).toBeTruthy()
        expect(defined[term].body.length).toBeGreaterThan(10)
      }
    }
    // 进度条一步一格：做完 1、在做 1、还没开始 1。
    expect(overview.findAll('.segment').map(el => el.classes().filter(c => c !== 'segment')[0])).toEqual(['done', 'doing', 'todo'])
    expect(drawer.textContent).toContain('李雷建了任务')
    expect(drawer.textContent).toContain(i18n.global.t('workTasks.agentLayer'))
    // 给 Agent 看的细节默认折叠。
    const layer = drawer.querySelector('[data-test="agent-layer"]')
    expect(layer?.querySelector('.el-collapse-item.is-active')).toBeNull()
    expect(layer?.querySelector('[data-test="agent-report"]')?.textContent).toContain(i18n.global.t('workTasks.report'))
    // 事件里给 AI 的细节不出现在给人看的经过里；经过默认只有里程碑，流水点「显示全部」才出来。
    expect(drawer.querySelector('[data-test="work-task-timeline"]')?.textContent).not.toContain('口径按退货单数')
    expect(drawer.querySelector('[data-test="work-task-timeline"]')?.textContent).not.toContain('拆出')
    await wrapper.find('[data-test="all-events"]').trigger('click')
    expect(drawer.querySelector('[data-test="work-task-timeline"]')?.textContent).toContain('拆出 T-9')
    // 正在做的一步：谁在做、几点开始、最近一次进展；点了进那一步。
    const doing = wrapper.find('[data-test="overview-doing"]')
    expect(doing.text()).toContain('拉退货明细')
    expect(doing.text()).toContain('数据助手')
    expect(doing.text()).toContain('明细拉了一半')
    await doing.find('[data-test="overview-step"]').trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.params.code).toBe('T-9')
    wrapper.unmount()
  })

  it('keeps the now line and the start command for a task with nothing under it', async () => {
    const full = await vi.mocked(workTasks.get)('T-7')
    vi.mocked(workTasks.get).mockResolvedValueOnce({
      ...full,
      children: [],
      overview: { state: 'need_human', steps_done: 0, steps_total: 0, asks: [], doing: [], plan: [], done: [], aftercare: [], decisions: [], stalled: null, latest: null },
    })
    const router = makeRouter()
    await router.push('/work-tasks/T-7')
    // 挂到文档上：一栏时操作按钮挪到全貌下面的那个位置，要在文档里才找得到。
    const wrapper = mount(WorkTaskDetailView, { global: { plugins: [ElementPlus, i18n, router] }, attachTo: document.body })
    await flushPromises()
    expect(wrapper.find('[data-test="work-task-now"]').text()).toContain('还没开工')
    expect(wrapper.find('[data-test="copy-drive"]').exists()).toBe(true)
    expect(wrapper.find('[data-test="overview-progress"]').exists()).toBe(false)
    expect(wrapper.find('[data-test="overview-doing"]').exists()).toBe(false)
    // 页面上直接点「开工」，不用去飞书里说一句。
    const started = { ...full, children: [], needs_drive: false, status: 'waiting', now: '排队等数据助手开始', overview: { state: 'running', steps_done: 0, steps_total: 0, asks: [], doing: [], plan: [], done: [], aftercare: [], decisions: [], stalled: null, latest: null } }
    vi.mocked(workTasks.start).mockResolvedValueOnce(started as never)
    const button = wrapper.find('[data-test="start-task"]')
    expect(button.text()).toBe(i18n.global.t('workTasks.start'))
    await button.trigger('click')
    await flushPromises()
    expect(workTasks.start).toHaveBeenCalledWith('T-7')
    expect(wrapper.find('[data-test="work-task-now"]').text()).toContain('排队等数据助手开始')
    expect(wrapper.find('[data-test="start-task"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('offers to resume a paused task even while an unanswered card is open', async () => {
    const full = await vi.mocked(workTasks.get)('T-7')
    const paused = { ...full, status: 'waiting', needs_drive: false, can_resume: true, now: '李雷暂停了', overview: { ...full.overview, state: 'need_human', asks: [{ ...asked.ask, code: 'T-8', title: '订团建场地' }] } }
    vi.mocked(workTasks.get).mockResolvedValueOnce(paused as never)
    vi.mocked(workTasks.start).mockResolvedValueOnce({ ...paused, can_resume: false } as never)
    vi.mocked(workTasks.start).mockClear()
    const router = makeRouter()
    await router.push('/work-tasks/T-7')
    const wrapper = mount(WorkTaskDetailView, { global: { plugins: [ElementPlus, i18n, router] }, attachTo: document.body })
    await flushPromises()
    expect(wrapper.find('[data-test="work-task-now"]').text()).toContain('李雷暂停了')
    const button = wrapper.find('[data-test="resume-paused"]')
    expect(button.text()).toBe(i18n.global.t('workTasks.resumePaused'))
    await button.trigger('click')
    await flushPromises()
    expect(workTasks.start).toHaveBeenCalledWith('T-7')
    expect(wrapper.find('[data-test="resume-paused"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('groups steps by phase, folds older finished steps and flags a step that is not moving', async () => {
    const full = await vi.mocked(workTasks.get)('T-7')
    const step = (code: string, title: string, phase: string, extra: Record<string, unknown> = {}) => ({
      code, title, status: 'done', kind: 'done', question: false, assignee: { type: 'bot', id: 'b1', name: '数据助手' },
      since: '2026-11-02T00:00:00Z', closed_at: '2026-11-02T00:04:00Z', note: '', note_at: null, phase, stalled: null, ...extra,
    })
    vi.mocked(workTasks.get).mockResolvedValueOnce({
      ...full,
      overview: {
        ...full.overview, asks: [], plan: [],
        doing: [step('T-30', '回传发货', '发货联调', {
          status: 'waiting', kind: 'running', closed_at: null, stalled: { kind: 'queued', since: '2026-11-02T00:00:00Z' },
        })],
        done: [
          step('T-21', '盘点约定', ''), step('T-22', '推退货单', '退货联调'), step('T-23', '退货收货', '退货联调'),
          step('T-24', '核对退货', '退货联调'), step('T-25', '建寄售单', '寄售联调'), step('T-26', '寄售借出', '寄售联调'),
          step('T-27', '寄售叫回', '寄售联调'),
        ],
      },
    } as never)
    const router = makeRouter()
    await router.push('/work-tasks/T-7')
    const wrapper = mount(WorkTaskDetailView, { global: { plugins: [ElementPlus, i18n, router] }, attachTo: document.body })
    await flushPromises()
    // 排了很久没开始：标出来，不能看着像在做。
    expect(wrapper.find('[data-test="step-stalled"]').text()).toContain('还没开始')
    expect(wrapper.find('[data-test="overview-doing"] .phase').text()).toBe('发货联调')
    // 做完七步：只列最近五步，更早的两步点一下再展开；同一阶段的排在一起，前面一行小标题。
    const done = wrapper.find('[data-test="overview-done"]')
    expect(done.findAll('[data-test="overview-step"]')).toHaveLength(5)
    expect(done.find('[data-test="done-more"]').text()).toBe(i18n.global.t('workTasks.overview.earlier', { n: 2 }))
    expect(done.findAll('.phase').map(el => el.text())).toEqual(['退货联调', '寄售联调'])
    await done.find('[data-test="done-more"]').trigger('click')
    expect(done.findAll('[data-test="overview-step"]')).toHaveLength(7)
    expect(done.findAll('.phase').map(el => el.text())).toEqual([i18n.global.t('workTasks.overview.noPhase'), '退货联调', '寄售联调'])
    wrapper.unmount()
  })

  it('starts everything handed to agents after delivery with one click', async () => {
    const full = await vi.mocked(workTasks.get)('T-7')
    const left = (follow: string[]) => ({
      ...full, status: 'done', needs_drive: false, can_manage: true,
      overview: {
        ...full.overview, state: 'done', asks: [], doing: [], plan: [], latest: null,
        follow: follow.map(code => ({ key: code, code, to_name: '数据助手', text: '补测试' })),
        aftercare: [{ kind: 'ai', to_name: '数据助手', text: '补测试', code: 'T-21', status: 'todo' }],
      },
    })
    vi.mocked(workTasks.get).mockResolvedValueOnce(left(['T-21']) as never)
    vi.mocked(workTasks.startFollowUps).mockResolvedValueOnce(left([]) as never)
    const router = makeRouter()
    await router.push('/work-tasks/T-7')
    const wrapper = mount(WorkTaskDetailView, { global: { plugins: [ElementPlus, i18n, router] }, attachTo: document.body })
    await flushPromises()
    const button = wrapper.find('[data-test="start-follow-ups"]')
    expect(button.text()).toBe('按选的办（1 件）')
    await button.trigger('click')
    await flushPromises()
    expect(workTasks.startFollowUps).toHaveBeenCalledWith('T-7', {})
    expect(wrapper.find('[data-test="start-follow-ups"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('lists where the after-delivery items went and what was decided', async () => {
    const full = await vi.mocked(workTasks.get)('T-7')
    const done = {
      ...full, status: 'done', needs_drive: false, summary: '上周退货率 4.2%', now: '已完成：上周退货率 4.2%',
      overview: {
        ...full.overview, state: 'done', asks: [], doing: [], plan: [], latest: null,
        aftercare: [
          { kind: 'todo', to_name: '韩梅梅', text: '把结论发给财务', code: 'T-20', status: 'todo' },
          { kind: 'notice', to_name: '李雷', text: '口径改成按单数', code: '', status: '' },
        ],
        decisions: [{ code: 'T-7-Q1', question: '退货率按单数还是按金额算？', by: '李雷', at: '2026-11-02T00:03:00Z', answer: '按单数' }],
      },
    }
    vi.mocked(workTasks.get).mockResolvedValueOnce(done as never)
    const router = makeRouter()
    await router.push('/work-tasks/T-7')
    const wrapper = mount(WorkTaskDetailView, { global: { plugins: [ElementPlus, i18n, router] }, attachTo: document.body })
    await flushPromises()
    // 办完就是已完成：交付后的安排都已分流出去，不再是一张要人勾的清单。
    expect(wrapper.find('[data-test="overview-state"]').text()).toBe(i18n.global.t('workTasks.overview.states.done'))
    const rows = wrapper.findAll('[data-test="overview-aftercare-item"]')
    expect(rows).toHaveLength(2)
    expect(rows[0].text()).toContain('T-20')
    expect(rows[0].text()).toContain(i18n.global.t('workTasks.overview.aftercareKinds.todo'))
    expect(rows[0].text()).toContain('韩梅梅：把结论发给财务')
    expect(rows[1].text()).toContain(i18n.global.t('workTasks.overview.aftercareKinds.notice'))
    // 没有安排给 AI 员工、还没开工的：不出「全部开工」。
    expect(wrapper.find('[data-test="start-follow-ups"]').exists()).toBe(false)
    // 定过的事集中一栏：问题、谁定的、答了什么。
    const decided = wrapper.find('[data-test="overview-decisions"]')
    expect(decided.text()).toContain('退货率按单数还是按金额算？')
    expect(decided.text()).toContain('按单数')
    expect(decided.text()).toContain('李雷')
    wrapper.unmount()
  })

  it('tells an acceptance and what was settled for now apart from ordinary questions', async () => {
    const full = await vi.mocked(workTasks.get)('T-7')
    const [ask] = full.overview.asks
    const settled = { code: 'T-7-Q2', question: '默认排序', by: '调度员', at: null, answer: '默认排序：按更新时间倒序', notice: true }
    async function open(asks: unknown[]) {
      vi.mocked(workTasks.get).mockResolvedValueOnce({ ...full, overview: { ...full.overview, asks, decisions: [settled] } } as never)
      const router = makeRouter()
      await router.push('/work-tasks/T-7')
      const wrapper = mount(WorkTaskDetailView, { global: { plugins: [ElementPlus, i18n, router] } })
      await flushPromises()
      return wrapper
    }
    // 等别人验收：写等谁验收。定过的事里，调度员先定下的写明还能改。
    let wrapper = await open([{ ...ask, acceptance: true, can_answer: false, mine: false }])
    expect(wrapper.find('[data-test="overview-asks"]').text()).toContain(i18n.global.t('workTasks.overview.waitingAccept', { name: '韩梅梅' }))
    expect(wrapper.find('[data-test="overview-decisions"]').text()).toContain(`${i18n.global.t('workTasks.overview.settledAs')}默认排序：按更新时间倒序`)
    // 它自己那一页：标题写可以改，不标成要他处理。
    wrapper = await open([{ ...ask, notice: true }])
    const label = wrapper.find('[data-test="overview-asks"] h4')
    expect(label.text()).toBe(i18n.global.t('workTasks.overview.settled'))
    expect(label.classes()).not.toContain('attention')
  })

  it('calls the one-liner the result once the work is delivered and waiting for review', async () => {
    const full = await vi.mocked(workTasks.get)('T-7')
    vi.mocked(workTasks.get).mockResolvedValueOnce({
      ...full, status: 'review', needs_drive: false, summary: '上周退货率 4.2%，比前一周低 0.3 个点', now: '等李雷验收',
      overview: { ...full.overview, asks: [], doing: [], plan: [] },
    })
    const router = makeRouter()
    await router.push('/work-tasks/T-7')
    const wrapper = mount(WorkTaskDetailView, { global: { plugins: [ElementPlus, i18n, router] } })
    await flushPromises()
    const goal = wrapper.find('[data-test="overview-goal"]')
    expect(goal.find('h4').text()).toBe(i18n.global.t('workTasks.overview.result'))
    // 结果是这时最要紧的一句；交付前的那句进展不再摆在上面。
    expect(goal.find('p.lead').text()).toContain('上周退货率 4.2%')
    expect(wrapper.find('[data-test="overview-latest"]').exists()).toBe(false)
    expect(wrapper.find('[data-test="overview-continued"]').exists()).toBe(false)
  })

  it('links to the batch that carries on once this one is delivered', async () => {
    const full = await vi.mocked(workTasks.get)('T-7')
    vi.mocked(workTasks.get).mockResolvedValueOnce({
      ...full, status: 'done', needs_drive: false, summary: '退货页上线了',
      continued_in: 'T-12', linked: { 'T-12': { title: '退货页（第 2 批）', status: 'in_progress' } },
      overview: { ...full.overview, state: 'done', asks: [], doing: [], plan: [] },
    })
    const router = makeRouter()
    await router.push('/work-tasks/T-7')
    const wrapper = mount(WorkTaskDetailView, { global: { plugins: [ElementPlus, i18n, router] } })
    await flushPromises()
    const line = wrapper.find('[data-test="overview-continued"]')
    expect(line.text()).toContain('T-12')
    expect(line.find('a').attributes('href')).toBe('/work-tasks/T-12')
  })

  // 步数多时一步一格会撑出去压住右边的「做完 x / 共 y 步」：同类相邻的合成一段，按步数占宽。
  it('merges progress segments into proportional runs when there are many steps', async () => {
    const full = await vi.mocked(workTasks.get)('T-7')
    vi.mocked(workTasks.get).mockResolvedValueOnce({
      ...full,
      overview: {
        ...full.overview, steps_done: 72, steps_total: 80,
        doing: [{ ...full.overview.doing[0], kind: 'waiting_human' }],
        plan: Array.from({ length: 7 }, (_, i) => `第 ${i + 1} 步`),
      },
    })
    const router = makeRouter()
    await router.push('/work-tasks/T-7')
    const wrapper = mount(WorkTaskDetailView, { global: { plugins: [ElementPlus, i18n, router] } })
    await flushPromises()
    const bars = wrapper.findAll('[data-test="work-task-overview"] .segment')
    expect(bars.map(el => el.classes().filter(c => c !== 'segment')[0])).toEqual(['done', 'waiting', 'todo'])
    expect((bars[0].element as HTMLElement).style.flexGrow).toBe('72')
    expect((bars[2].element as HTMLElement).style.flexGrow).toBe('7')
    wrapper.unmount()
  })

  it('starts a new task for an AI employee right away unless told to leave it', async () => {
    const created = await vi.mocked(workTasks.get)('T-7')
    vi.mocked(workTasks.create).mockResolvedValue({ ...created, start_error: '请他先私聊「数据助手」一次' } as never)
    const wrapper = mount(WorkTaskCreateDialog, {
      props: { modelValue: true },
      global: { plugins: [ElementPlus, i18n], stubs: { AssigneePicker: { template: '<button data-test="pick-bot" @click="$emit(\'update:modelValue\', { type: \'bot\', id: \'b1\' })" />' } } },
      attachTo: document.body,
    })
    await flushPromises()
    const body = (): Element => document.body
    ;(body().querySelector('[data-test="create-title"] input, input[data-test="create-title"]') as HTMLInputElement).value = '查上周退货率'
    body().querySelector('[data-test="create-title"] input, input[data-test="create-title"]')!.dispatchEvent(new Event('input'))
    ;(body().querySelector('[data-test="pick-bot"]') as HTMLElement).click()
    await flushPromises()
    // 交给 AI 员工：默认现在开工，说明写清以谁的身份做、结果发到哪。
    expect(body().querySelector('.create-hint')?.textContent).toContain(i18n.global.t('workTasks.startNowHint'))
    ;(body().querySelector('[data-test="create-submit"]') as HTMLElement).click()
    await flushPromises()
    expect(vi.mocked(workTasks.create).mock.lastCall?.[0]).toMatchObject({ title: '查上周退货率', start: true })
    // 没开成：任务照样建好，原因提示给人。
    expect(document.body.textContent).toContain('请他先私聊「数据助手」一次')
    wrapper.unmount()
  })

  it('keeps an open task page fresh without a manual reload', async () => {
    vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval'] })
    try {
      const full = await vi.mocked(workTasks.get)('T-7')
      const router = makeRouter()
      await router.push('/work-tasks/T-7')
      const wrapper = mount(WorkTaskDetailView, { global: { plugins: [ElementPlus, i18n, router] }, attachTo: document.body })
      await flushPromises()
      vi.mocked(workTasks.get).mockClear()
      vi.mocked(workTasks.get).mockResolvedValueOnce({
        ...full,
        overview: { ...full.overview, latest: { text: '明细拉完了，正在算退货率', at: '2026-11-02T00:09:00Z', actor_name: '数据助手' } },
      })
      // 每 15 秒悄悄取一次：页面上换成最新的进展，不闪加载圈。
      vi.advanceTimersByTime(15_000)
      await flushPromises()
      expect(workTasks.get).toHaveBeenCalledWith('T-7', expect.any(Number))
      expect(wrapper.find('[data-test="overview-latest"]').text()).toContain('明细拉完了')
      // 已经结束的任务不再取。
      vi.mocked(workTasks.get).mockResolvedValueOnce({ ...full, status: 'done' })
      vi.advanceTimersByTime(15_000)
      await flushPromises()
      vi.mocked(workTasks.get).mockClear()
      vi.advanceTimersByTime(30_000)
      await flushPromises()
      expect(workTasks.get).not.toHaveBeenCalled()
      wrapper.unmount()
    } finally {
      vi.useRealTimers()
    }
  })

  it('refreshes only the events after the last one shown', async () => {
    vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval'] })
    try {
      const full = await vi.mocked(workTasks.get)('T-7')
      const router = makeRouter()
      await router.push('/work-tasks/T-7')
      const wrapper = mount(WorkTaskDetailView, { global: { plugins: [ElementPlus, i18n, router] }, attachTo: document.body })
      await flushPromises()
      const last = full.events[full.events.length - 1]
      const added = { ...last, id: last.id + 1, kind: 'comment' as const, human_text: '退货率算好了：3.2%', milestone: true }
      vi.mocked(workTasks.get).mockClear()
      const partial = { ...full, events_after: last.id, events: [added] }
      vi.mocked(workTasks.get).mockResolvedValueOnce(partial).mockResolvedValueOnce(partial)
      // 带上最后一条的编号，只取回新增的那条并接在后面。
      vi.advanceTimersByTime(15_000)
      await flushPromises()
      expect(workTasks.get).toHaveBeenLastCalledWith('T-7', last.id)
      const shown = wrapper.text().split(added.human_text).length
      expect(shown).toBeGreaterThan(1)
      // 下一轮从新的最后一条接着取；同一条又回来也不会重复显示。
      vi.advanceTimersByTime(15_000)
      await flushPromises()
      expect(workTasks.get).toHaveBeenLastCalledWith('T-7', added.id)
      expect(wrapper.text().split(added.human_text).length).toBe(shown)
      wrapper.unmount()
    } finally {
      vi.useRealTimers()
    }
  })

  it('loads earlier events on demand and keeps that offer across refreshes', async () => {
    vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval'] })
    try {
      const full = await vi.mocked(workTasks.get)('T-7')
      const recent = full.events.filter(e => e.id >= 2)
      vi.mocked(workTasks.get).mockResolvedValueOnce({ ...full, events: recent, events_more: true })
      const router = makeRouter()
      await router.push('/work-tasks/T-7')
      const wrapper = mount(WorkTaskDetailView, { global: { plugins: [ElementPlus, i18n, router] }, attachTo: document.body })
      await flushPromises()
      expect(wrapper.text()).not.toContain('李雷建了任务')
      // 定时增量刷新回来不带 events_more，更早的经过照样能往前翻。
      vi.mocked(workTasks.get).mockResolvedValueOnce({ ...full, events_after: 3, events: [] })
      vi.advanceTimersByTime(15_000)
      await flushPromises()
      const older = wrapper.find('[data-test="older-events"]')
      expect(older.exists()).toBe(true)
      vi.mocked(workTasks.events).mockResolvedValueOnce({ events: full.events.filter(e => e.id === 1), events_more: false })
      await older.trigger('click')
      await flushPromises()
      expect(workTasks.events).toHaveBeenCalledWith('T-7', recent[0].id, 200)
      expect(wrapper.text()).toContain('李雷建了任务')
      expect(wrapper.find('[data-test="older-events"]').exists()).toBe(false)
      wrapper.unmount()
    } finally {
      vi.useRealTimers()
    }
  })

  it('does not stack refreshes while a slow one is still in flight', async () => {
    vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval'] })
    try {
      const full = await vi.mocked(workTasks.get)('T-7')
      const router = makeRouter()
      await router.push('/work-tasks/T-7')
      const wrapper = mount(WorkTaskDetailView, { global: { plugins: [ElementPlus, i18n, router] }, attachTo: document.body })
      await flushPromises()
      vi.mocked(workTasks.get).mockClear()
      let release: (v: typeof full) => void = () => {}
      vi.mocked(workTasks.get).mockReturnValueOnce(new Promise(resolve => { release = resolve }))
      // 慢网络：上一次还没回来，后面两个 15 秒都不再叠发。
      vi.advanceTimersByTime(15_000)
      vi.advanceTimersByTime(15_000)
      vi.advanceTimersByTime(15_000)
      await flushPromises()
      expect(workTasks.get).toHaveBeenCalledTimes(1)
      release(full)
      await flushPromises()
      vi.advanceTimersByTime(15_000)
      await flushPromises()
      expect(workTasks.get).toHaveBeenCalledTimes(2)
      wrapper.unmount()
    } finally {
      vi.useRealTimers()
    }
  })

  it('gives AI a plain-text page with ?format=md', async () => {
    const router = makeRouter()
    await router.push('/work-tasks/T-7?format=md')
    const wrapper = mount(WorkTaskDetailView, { global: { plugins: [ElementPlus, i18n, router] } })
    await flushPromises()
    expect(workTasks.markdown).toHaveBeenCalledWith('T-7')
    expect(wrapper.find('[data-test="work-task-plain"]').text()).toContain('# T-7 查上周退货率')
    expect(wrapper.find('[data-test="work-task-detail"]').exists()).toBe(false)
  })

  it('puts the history newest-first under the comment box, rounds and lines inside a round alike', async () => {
    const at = (m: number) => `2026-11-02T00:${String(m).padStart(2, '0')}:00Z`
    const ev = (id: number, kind: string, actor_type: 'human' | 'bot', human_text: string, milestone = true) =>
      ({ id, kind, actor_type, actor_name: actor_type === 'bot' ? '数据助手' : '李雷', human_text, agent_detail: {}, created_at: at(id), milestone })
    const base = await vi.mocked(workTasks.get).getMockImplementation()!('T-7')
    vi.mocked(workTasks.get).mockResolvedValueOnce({
      ...base,
      events: [
        ev(1, 'created', 'human', '李雷建了任务'),
        ev(2, 'started', 'bot', '数据助手开始处理', false),
        ev(3, 'progress', 'bot', '第一轮进展'),
        ev(4, 'waiting', 'bot', '等子任务', false),
        ev(5, 'comment', 'human', '李雷：按金额再算一遍'),
        ev(6, 'started', 'bot', '数据助手继续处理', false),
        ev(7, 'progress', 'bot', '第二轮进展'),
      ],
    })
    vi.mocked(workTasks.comment).mockResolvedValue(base)
    const router = makeRouter()
    await router.push('/work-tasks/T-7')
    const wrapper = mount(WorkTaskDetailView, { global: { plugins: [ElementPlus, i18n, router] }, attachTo: document.body })
    await flushPromises()
    const groups = wrapper.findAll('[data-test="event-group"]').map(g => g.text())
    expect(groups).toHaveLength(2)
    // 整体倒序：新的一轮在上面，轮内也是最新的在上。
    expect(groups[0]).toMatch(/第二轮进展[\s\S]*按金额再算一遍/)
    expect(groups[1]).toMatch(/第一轮进展[\s\S]*李雷建了任务/)
    expect(wrapper.find('.event.latest').text()).toContain('第二轮进展')
    // 评论框在经过上面；⌘/Ctrl + Enter 直接发。
    const html = wrapper.html()
    expect(html.indexOf('data-test="comment-input"')).toBeLessThan(html.indexOf('data-test="work-task-timeline"'))
    await wrapper.find('textarea[data-test="comment-input"], [data-test="comment-input"] textarea').setValue('补一句')
    await wrapper.find('textarea[data-test="comment-input"], [data-test="comment-input"] textarea').trigger('keydown', { key: 'Enter', metaKey: true })
    await flushPromises()
    expect(workTasks.comment).toHaveBeenCalledWith('T-7', '补一句')
    wrapper.unmount()
  })

  it('puts a fresh comment on top right away, before the AI employee picks it up', async () => {
    const at = (m: number) => `2026-11-02T00:${String(m).padStart(2, '0')}:00Z`
    const ev = (id: number, kind: string, actor_type: 'human' | 'bot' | 'system', human_text: string, milestone = true) =>
      ({ id, kind, actor_type, actor_name: actor_type === 'bot' ? '数据助手' : '李雷', human_text, agent_detail: {}, created_at: at(id), milestone })
    const base = await vi.mocked(workTasks.get).getMockImplementation()!('T-7')
    const before = [
      ev(1, 'created', 'human', '李雷建了任务'),
      ev(2, 'started', 'bot', '数据助手开始处理', false),
      ev(3, 'progress', 'bot', '第一轮进展'),
    ]
    vi.mocked(workTasks.get).mockResolvedValueOnce({ ...base, events: before })
    // 评论接口返回时 AI 员工还没开工：只有评论和交回接着做。
    vi.mocked(workTasks.comment).mockResolvedValueOnce({
      ...base,
      events: [...before, ev(4, 'comment', 'human', '李雷：补一句'), ev(5, 'claimed', 'system', '李雷补充后交回数据助手接着做')],
    })
    const router = makeRouter()
    await router.push('/work-tasks/T-7')
    const wrapper = mount(WorkTaskDetailView, { global: { plugins: [ElementPlus, i18n, router] }, attachTo: document.body })
    await flushPromises()
    await wrapper.find('textarea[data-test="comment-input"], [data-test="comment-input"] textarea').setValue('补一句')
    await wrapper.find('[data-test="comment-submit"]').trigger('click')
    await flushPromises()
    const groups = wrapper.findAll('[data-test="event-group"]').map(g => g.text())
    expect(groups).toHaveLength(2)
    expect(groups[0]).toMatch(/交回数据助手接着做[\s\S]*补一句/)
    expect(groups[1]).toMatch(/第一轮进展[\s\S]*李雷建了任务/)
    wrapper.unmount()
  })

  it('keeps what was typed when sending the comment fails', async () => {
    vi.mocked(workTasks.comment).mockRejectedValueOnce(new Error('network down'))
    const router = makeRouter()
    await router.push('/work-tasks/T-7')
    const wrapper = mount(WorkTaskDetailView, { global: { plugins: [ElementPlus, i18n, router] }, attachTo: document.body })
    await flushPromises()
    const input = wrapper.find('textarea[data-test="comment-input"], [data-test="comment-input"] textarea')
    await input.setValue('写了很久的一段话')
    await wrapper.find('[data-test="comment-submit"]').trigger('click')
    await flushPromises()
    expect((input.element as HTMLTextAreaElement).value).toBe('写了很久的一段话')
    // 失败后还能再发：这次成功才清空。
    const base = await vi.mocked(workTasks.get).getMockImplementation()!('T-7')
    vi.mocked(workTasks.comment).mockResolvedValueOnce(base)
    await wrapper.find('[data-test="comment-submit"]').trigger('click')
    await flushPromises()
    expect((input.element as HTMLTextAreaElement).value).toBe('')
    wrapper.unmount()
  })

  it('sends a comment once when it is submitted again before the first one returns', async () => {
    const base = await vi.mocked(workTasks.get).getMockImplementation()!('T-7')
    let finish: (value: typeof base) => void = () => {}
    vi.mocked(workTasks.comment).mockClear()
    vi.mocked(workTasks.comment).mockImplementationOnce(() => new Promise(resolve => { finish = resolve }))
    const router = makeRouter()
    await router.push('/work-tasks/T-7')
    const wrapper = mount(WorkTaskDetailView, { global: { plugins: [ElementPlus, i18n, router] }, attachTo: document.body })
    await flushPromises()
    const input = wrapper.find('textarea[data-test="comment-input"], [data-test="comment-input"] textarea')
    await input.setValue('补一句')
    await wrapper.find('[data-test="comment-submit"]').trigger('click')
    // 第一条还没返回：再按一次 ⌘Enter、再点一次按钮，都不该再发。
    await input.trigger('keydown.enter', { metaKey: true })
    await wrapper.find('[data-test="comment-submit"]').trigger('click')
    expect(workTasks.comment).toHaveBeenCalledTimes(1)
    expect(wrapper.find('[data-test="comment-submit"]').attributes('disabled')).toBeDefined()
    finish(base)
    await flushPromises()
    expect((input.element as HTMLTextAreaElement).value).toBe('')
    wrapper.unmount()
  })

  it('keeps the assign form and its handoff note when assigning fails', async () => {
    vi.mocked(workTasks.assign).mockRejectedValueOnce(new Error('network down'))
    const router = makeRouter()
    await router.push('/work-tasks/T-7')
    const wrapper = mount(WorkTaskDetailView, {
      global: { plugins: [ElementPlus, i18n, router], stubs: { AssigneePicker: { template: '<button data-test="pick-bot" @click="$emit(\'update:modelValue\', { type: \'bot\', id: \'b1\' })" />' } } },
      attachTo: document.body,
    })
    await flushPromises()
    await wrapper.find('[data-test="assign"]').trigger('click')
    await wrapper.find('[data-test="pick-bot"]').trigger('click')
    const note = wrapper.find('[data-test="assign-box"] textarea')
    await note.setValue('做到一半，明细还没拉完')
    await wrapper.find('[data-test="assign-submit"]').trigger('click')
    await flushPromises()
    // 失败：表单还开着，交接说明还在。
    expect(wrapper.find('[data-test="assign-box"]').exists()).toBe(true)
    expect((note.element as HTMLTextAreaElement).value).toBe('做到一半，明细还没拉完')
    // 直接再点一次：这次成功才关。
    const base = await vi.mocked(workTasks.get).getMockImplementation()!('T-7')
    vi.mocked(workTasks.assign).mockResolvedValueOnce(base)
    await wrapper.find('[data-test="assign-submit"]').trigger('click')
    await flushPromises()
    expect(workTasks.assign).toHaveBeenLastCalledWith('T-7', { assignee: { type: 'bot', id: 'b1' }, note: '做到一半，明细还没拉完', start: true })
    expect(wrapper.find('[data-test="assign-box"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('hands a task over once however often the button is clicked', async () => {
    let finish!: (value: never) => void
    vi.mocked(workTasks.assign).mockClear().mockImplementationOnce(() => new Promise((resolve) => { finish = resolve }))
    const router = makeRouter()
    await router.push('/work-tasks/T-7')
    const wrapper = mount(WorkTaskDetailView, {
      global: { plugins: [ElementPlus, i18n, router], stubs: { AssigneePicker: { template: '<button data-test="pick-bot" @click="$emit(\'update:modelValue\', { type: \'bot\', id: \'b1\' })" />' } } },
      attachTo: document.body,
    })
    await flushPromises()
    await wrapper.find('[data-test="assign"]').trigger('click')
    await wrapper.find('[data-test="pick-bot"]').trigger('click')
    const submit = () => wrapper.find('[data-test="assign-submit"]')
    void submit().trigger('click')
    void submit().trigger('click')
    await flushPromises()
    await submit().trigger('click')
    expect(workTasks.assign).toHaveBeenCalledTimes(1)
    expect(submit().attributes('disabled')).toBeDefined()
    finish(await vi.mocked(workTasks.get).getMockImplementation()!('T-7') as never)
    await flushPromises()
    expect(wrapper.find('[data-test="assign-box"]').exists()).toBe(false)
    wrapper.unmount()
  })

  // AI 牵头的事转交给人：默认只换个人点那张卡；选整件事由他负责的，没结束的要选停掉还是继续。
  async function openHandover(handover: Record<string, unknown>) {
    const base = await vi.mocked(workTasks.get).getMockImplementation()!('T-7')
    vi.mocked(workTasks.get).mockResolvedValueOnce({ ...base, handover } as never)
    vi.mocked(workTasks.assign).mockReset()
    vi.mocked(workTasks.assign).mockResolvedValueOnce(base)
    const router = makeRouter()
    await router.push('/work-tasks/T-7')
    const wrapper = mount(WorkTaskDetailView, {
      global: { plugins: [ElementPlus, i18n, router], stubs: { AssigneePicker: { template: '<button data-test="pick-human" @click="$emit(\'update:modelValue\', { type: \'human\', id: \'u9\' })" />' } } },
      attachTo: document.body,
    })
    await flushPromises()
    await wrapper.find('[data-test="assign"]').trigger('click')
    expect(wrapper.find('[data-test="handover"]').exists()).toBe(false)
    await wrapper.find('[data-test="pick-human"]').trigger('click')
    return wrapper
  }
  const card = { code: 'T-8', question: '用哪张图？', to: { type: 'human', id: 'u2', name: '韩梅梅' }, only: null }
  const step = { code: 'T-10', title: '补图', status: 'in_progress', who: '数据助手' }
  const to = { assignee: { type: 'human', id: 'u9' }, note: '', start: false }
  const blocked = (w: Awaited<ReturnType<typeof openHandover>>) => w.find('[data-test="assign-submit"]').attributes('disabled') !== undefined

  it('hands a task the AI leads to a person by only changing who answers the card', async () => {
    const wrapper = await openHandover({ cards: [card], steps: [step], questions: [] })
    expect(wrapper.find('[data-test="handover-cards"]').text()).toContain('现在问的是韩梅梅')
    await wrapper.find('[data-test="assign-submit"]').trigger('click')
    await flushPromises()
    expect(workTasks.assign).toHaveBeenCalledWith('T-7', { ...to, mode: 'card', card: 'T-8' })
    wrapper.unmount()
  })

  it('asks what to do with unfinished steps before handing over the whole task', async () => {
    const wrapper = await openHandover({ cards: [card], steps: [step], questions: [{ ...step, code: 'T-8', title: '用哪张图？', status: 'waiting' }] })
    await wrapper.find('[data-test="handover-whole"] input').setValue(true)
    expect(wrapper.find('[data-test="handover-left"]').text()).toContain('T-10 补图')
    expect(wrapper.find('[data-test="handover-left"]').text()).toContain('T-8 用哪张图？')
    expect(blocked(wrapper)).toBe(true)
    await wrapper.find('[data-test="handover-keep"] input').setValue(true)
    expect(blocked(wrapper)).toBe(false)
    await wrapper.find('[data-test="assign-submit"]').trigger('click')
    await flushPromises()
    expect(workTasks.assign).toHaveBeenCalledWith('T-7', { ...to, mode: 'whole', children: 'keep' })
    wrapper.unmount()
  })

  it('has only the whole task to hand over when no card is waiting', async () => {
    const wrapper = await openHandover({ cards: [], steps: [], questions: [] })
    expect(wrapper.find('[data-test="handover-card"] input').attributes('disabled')).toBeDefined()
    await wrapper.find('[data-test="assign-submit"]').trigger('click')
    await flushPromises()
    expect(workTasks.assign).toHaveBeenCalledWith('T-7', { ...to, mode: 'whole' })
    wrapper.unmount()
  })

  it('gives merge and release cards only to people on the approval list, and makes the choice explicit when several wait', async () => {
    const wrapper = await openHandover({ cards: [{ ...card, only: ['u2'] }, { ...card, code: 'T-11' }], steps: [], questions: [] })
    // 两张都不是我的：要自己选换哪张。
    expect(blocked(wrapper)).toBe(true)
    const radios = wrapper.findAll('[data-test="handover-cards"] input')
    await radios[0].setValue(true)
    expect(wrapper.find('[data-test="handover-not-allowed"]').exists()).toBe(true)
    expect(blocked(wrapper)).toBe(true)
    await radios[1].setValue(true)
    expect(blocked(wrapper)).toBe(false)
    wrapper.unmount()
  })

  // 交付、取消、重开都要先写一句话：框在页面里，接口失败时框和写的字都留着，成功了才关、才清空。
  it.each([
    { action: 'complete', button: 'deliver', required: false, patch: { assignee: { type: 'human', id: 'u1', name: '李雷' }, needs_drive: false } },
    { action: 'cancel', button: 'cancel-task', required: true, patch: {} },
    { action: 'reopen', button: 'reopen', required: false, patch: { status: 'done' } },
  ] as const)('keeps the $action note and its box when the request fails, and closes it once it goes through', async ({ action, button, required, patch }) => {
    const base = await vi.mocked(workTasks.get).getMockImplementation()!('T-7')
    const shown = { ...base, ...patch } as typeof base
    vi.mocked(workTasks.get).mockResolvedValueOnce(shown)
    useAuthStore().user = { id: 'u1', display_name: '李雷' } as never
    vi.mocked(workTasks[action]).mockClear()
    vi.mocked(workTasks[action]).mockRejectedValueOnce(new Error('network down'))
    const router = makeRouter()
    await router.push('/work-tasks/T-7')
    const wrapper = mount(WorkTaskDetailView, { global: { plugins: [ElementPlus, i18n, router] }, attachTo: document.body })
    await flushPromises()
    await wrapper.find(`[data-test="${button}"]`).trigger('click')
    await flushPromises()
    const input = wrapper.find('[data-test="note-box"] textarea')
    // 框一出来光标就在里面，直接写。
    expect(document.activeElement).toBe(input.element)
    // 取消理由必填，没写不能提交；结果说明、重开的理由可以不写。
    expect(wrapper.find('[data-test="note-submit"]').attributes('disabled') !== undefined).toBe(required)
    await input.setValue(' 写了很久的一段话 ')
    await wrapper.find('[data-test="note-submit"]').trigger('click')
    await flushPromises()
    expect(workTasks[action]).toHaveBeenLastCalledWith('T-7', '写了很久的一段话')
    // 失败：框还开着，写的字原样还在。
    expect(wrapper.find('[data-test="note-box"]').exists()).toBe(true)
    expect((input.element as HTMLTextAreaElement).value).toBe(' 写了很久的一段话 ')
    // 直接再点一次：这次成功才关。
    vi.mocked(workTasks[action]).mockResolvedValueOnce(shown)
    await wrapper.find('[data-test="note-submit"]').trigger('click')
    await flushPromises()
    expect(workTasks[action]).toHaveBeenCalledTimes(2)
    expect(wrapper.find('[data-test="note-box"]').exists()).toBe(false)
    // 成功之后再打开是空的，不带着上一次写的。
    await wrapper.find(`[data-test="${button}"]`).trigger('click')
    await flushPromises()
    expect((wrapper.find('[data-test="note-box"] textarea').element as HTMLTextAreaElement).value).toBe('')
    wrapper.unmount()
  })

  // 按批交付、下一批已经接着开了：要接着做的去下一批，这一批不再重开。
  it.each([[null, true], ['T-12', false]])('offers to reopen a finished task only while no next batch took over (%s)', async (next, offered) => {
    const base = await vi.mocked(workTasks.get).getMockImplementation()!('T-7')
    vi.mocked(workTasks.get).mockResolvedValueOnce({ ...base, status: 'done', continued_in: next })
    const router = makeRouter()
    await router.push('/work-tasks/T-7')
    const wrapper = mount(WorkTaskDetailView, { global: { plugins: [ElementPlus, i18n, router] }, attachTo: document.body })
    await flushPromises()
    expect(wrapper.find('[data-test="reopen"]').exists()).toBe(offered)
    wrapper.unmount()
  })

  it('closes the note box when the page moves on to another task, so the note cannot land on the wrong one', async () => {
    const router = makeRouter()
    await router.push('/work-tasks/T-7')
    const wrapper = mount(WorkTaskDetailView, { global: { plugins: [ElementPlus, i18n, router] }, attachTo: document.body })
    await flushPromises()
    await wrapper.find('[data-test="cancel-task"]').trigger('click')
    await flushPromises()
    await wrapper.find('[data-test="note-box"] textarea').setValue('这件不做了')
    await router.push('/work-tasks/T-9')
    await flushPromises()
    expect(wrapper.find('[data-test="note-box"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('marks people and AI employees in the history and tags each line by its kind', async () => {
    const base = await vi.mocked(workTasks.get).getMockImplementation()!('T-7')
    const ev = (id: number, kind: string, actor_type: 'human' | 'bot' | 'system', actor_name: string, human_text: string) =>
      ({ id, kind, actor_type, actor_name, human_text, agent_detail: {}, created_at: `2026-11-02T00:0${id}:00Z`, milestone: true })
    vi.mocked(workTasks.get).mockResolvedValueOnce({
      ...base,
      watchers: [{ id: 'u3', name: '王小明' }, { id: 'u4', name: '明' }],
      events: [
        ev(1, 'handoff', 'human', '李雷', '李雷派给数据助手'),
        ev(2, 'stuck', 'bot', '数据助手', '卡住了：要王小明开 ERP 权限，明天再说'),
        ev(3, 'mystery', 'system', '', '一条不认识的记录'),
      ],
    })
    const router = makeRouter()
    await router.push('/work-tasks/T-7')
    const wrapper = mount(WorkTaskDetailView, { global: { plugins: [ElementPlus, i18n, router] } })
    await flushPromises()
    const lines = wrapper.findAll('.event')
    const byText = (s: string) => lines.find(l => l.text().includes(s))!
    // 人名画成胶囊：真人带人形图标，AI 员工带机器人图标；一个字的名字不标。
    const handoff = byText('派给')
    expect(handoff.findAll('[data-test="person-chip"]').map(c => c.text())).toEqual(['李雷', '数据助手'])
    expect(handoff.findAll('[data-test="person-mark"]')).toHaveLength(1)
    expect(handoff.findAll('[data-test="ai-mark"]')).toHaveLength(1)
    const stuck = byText('卡住了')
    expect(stuck.findAll('[data-test="person-chip"]').map(c => c.text())).toEqual(['数据助手', '王小明'])
    // 句首按类型打标签；「动作：内容」的动作单独一段（页面上淡一些）。
    expect(handoff.find('[data-test="event-tag"]').text()).toBe(i18n.global.t('workTasks.eventTags.handoff'))
    expect(stuck.find('[data-test="event-tag"]').text()).toBe(i18n.global.t('workTasks.eventTags.stuck'))
    expect(stuck.find('[data-test="event-lead"]').text()).toBe('卡住了：')
    expect(byText('不认识').find('[data-test="event-tag"]').exists()).toBe(false)
  })

  it('shows real avatars for people and keeps environment words apart from a bot named the same', async () => {
    const base = await vi.mocked(workTasks.get).getMockImplementation()!('T-7')
    vi.mocked(workTasks.get).mockResolvedValueOnce({
      ...base,
      avatars: { 李雷: 'https://example.com/a.png' },
      events: [
        { id: 1, kind: 'progress', actor_type: 'bot', actor_name: '测试', human_text: '李雷让测试在测试环境验收', agent_detail: {}, created_at: '2026-11-02T00:01:00Z', milestone: true },
      ],
    })
    const router = makeRouter()
    await router.push('/work-tasks/T-7')
    const wrapper = mount(WorkTaskDetailView, { global: { plugins: [ElementPlus, i18n, router] } })
    await flushPromises()
    const line = wrapper.find('.event')
    // 「测试环境」是关键词，单独高亮；单独的「测试」才是 AI 员工。
    expect(line.findAll('[data-test="keyword"]').map(k => k.text())).toEqual(['测试环境'])
    expect(line.findAll('[data-test="person-chip"]').map(c => c.text())).toEqual(['测试', '李雷', '测试'])
    // 有头像的真人用真实头像，不画人形图标。
    expect(line.find('[data-test="person-avatar"]').attributes('src')).toBe('https://example.com/a.png')
    expect(line.find('[data-test="person-mark"]').exists()).toBe(false)
    expect(line.find('[data-test="event-tag"]').classes()).toContain('tag-progress')
    wrapper.unmount()
  })

  it('goes back to the list from a task opened by link', async () => {
    const router = makeRouter()
    await router.push('/work-tasks/T-7')
    const wrapper = mount(WorkTaskDetailView, { global: { plugins: [ElementPlus, i18n, router] } })
    await flushPromises()
    await wrapper.find('[data-test="back-to-list"]').trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.name).toBe('work-tasks')
  })

  it('links task codes in related and in the text, each with its status icon', async () => {
    const router = makeRouter()
    await router.push('/work-tasks/T-7')
    const page = mount(WorkTaskDetailView, { global: { plugins: [ElementPlus, i18n, router] }, attachTo: document.body })
    await flushPromises()
    const links = [...document.body.querySelectorAll<HTMLAnchorElement>('[data-test="task-code"]')]
    const related = links.find(a => a.textContent?.includes('T-5'))
    expect(related?.getAttribute('href')).toBe('/work-tasks/T-5')
    expect(related?.querySelector('[data-status="done"]')).not.toBeNull()
    // 时间线里提到的子任务可点，进行中的转圈。
    const mentioned = links.find(a => a.textContent?.includes('T-9'))
    expect(mentioned?.getAttribute('href')).toBe('/work-tasks/T-9')
    expect(mentioned?.querySelector('.is-loading[data-status="in_progress"]')).not.toBeNull()
    expect(mentioned?.getAttribute('title')).toContain('拉退货明细')
    // 任务自己的编号不变成链接。
    expect(links.some(a => a.textContent?.trim() === 'T-7')).toBe(false)
    page.unmount()
  })

  it('shows stats: backlog, sources and the first-pass rate', async () => {
    const router = makeRouter()
    await router.push('/work-tasks')
    const wrapper = mount(WorkTasksView, { global: { plugins: [ElementPlus, i18n, router] } })
    await flushPromises()
    const tabs = wrapper.findAll('[data-test="work-task-views"] input')
    await tabs[tabs.length - 1].setValue(true)
    await flushPromises()
    expect(workTasks.stats).toHaveBeenCalledWith(30)
    const panel = wrapper.find('[data-test="work-task-stats"]')
    expect(panel.text()).toContain('韩梅梅')
    expect(panel.text()).toContain(i18n.global.t('workTasks.sources.api'))
    // 自动记录单独一张表，不和人建的事混在一起。
    const records = panel.find('[data-test="stats-records"]')
    expect(records.text()).toContain(i18n.global.t('workTasks.sources.api'))
    expect(records.text()).not.toContain(i18n.global.t('workTasks.sources.web'))
  })

  it('opens a task on its own page and keeps the chosen tab in the address', async () => {
    const router = makeRouter()
    await router.push('/work-tasks')
    const wrapper = mount(WorkTasksView, { global: { plugins: [ElementPlus, i18n, router] } })
    await flushPromises()
    expect(wrapper.text()).toContain(i18n.global.t('workTasks.created'))
    const tabs = wrapper.findAll('[data-test="work-task-views"] input')
    await tabs[1].setValue(true)
    await flushPromises()
    expect(vi.mocked(workTasks.list).mock.lastCall?.[0]).toMatchObject({ view: 'created' })
    expect(router.currentRoute.value.query.view).toBe('created')
    await wrapper.find('.tasks-table .el-table__row').trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.name).toBe('work-task')
    expect(router.currentRoute.value.params.code).toBe('T-7')
    wrapper.unmount()
  })

  it('reopens on the tab kept in the address', async () => {
    const router = makeRouter()
    await router.push('/work-tasks?view=watching')
    mount(WorkTasksView, { global: { plugins: [ElementPlus, i18n, router] } })
    await flushPromises()
    expect(vi.mocked(workTasks.list).mock.lastCall?.[0]).toMatchObject({ view: 'watching' })
  })

  it('comes back to where it was: the opened layers stay open and the clicked task flashes', async () => {
    sessionStorage.clear()
    const router = makeRouter()
    installPageMemory(router)
    await router.push('/work-tasks/T-7')
    const wrapper = mount(
      { template: '<router-view />' },
      { global: { plugins: [ElementPlus, i18n, router] }, attachTo: document.body },
    )
    await flushPromises()
    await wrapper.find('[data-test="all-events"]').trigger('click')
    // 点「正在做」里的一步进 T-9。
    await wrapper.find('[data-test="overview-doing"] [data-test="overview-step"]').trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.params.code).toBe('T-9')
    // 按返回：先有 popstate，再导航。
    window.dispatchEvent(new PopStateEvent('popstate'))
    router.back()
    await flushPromises()
    await new Promise(r => setTimeout(r, 200))
    expect(router.currentRoute.value.params.code).toBe('T-7')
    expect(wrapper.find('[data-test="work-task-timeline"]').text()).toContain('拆出 T-9')
    expect(wrapper.find('[data-test="overview-doing"] .cm-flash[data-test="overview-step"]').exists()).toBe(true)
    wrapper.unmount()
  })
})
