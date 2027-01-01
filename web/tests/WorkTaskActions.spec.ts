import { flushPromises, type VueWrapper } from '@vue/test-utils'
import { afterEach, describe, expect, it } from 'vitest'
import type { WorkTaskDetail } from '@/api/workTasks'
import { bot, button, choose, closePage, me, notices, openPage, other, overview, press, Refused, t, taskDetail, taskServer } from './workTaskPages'

describe('任务页：指派和开工', () => {
  afterEach(closePage)

  it('派给 AI 员工但没开成时说明原因，派成的那一步照样收起表单', async () => {
    const assigned = taskDetail(7, { assignee: bot, needs_drive: true })
    const server = taskServer({
      'GET /T-7': taskDetail(7, { assignee: me }),
      'POST /T-7/assign': { ...assigned, start_error: '请先私聊「数据助手」一次' },
    })
    const { wrapper } = await openPage('/work-tasks/T-7')
    await press(wrapper, 'to-ai')
    await choose(button(wrapper, 'assign-box'), bot.name)
    await press(wrapper, 'assign-submit')
    expect(server.writes().map(r => [r.url, r.body])).toEqual([
      ['/T-7/assign', { assignee: { type: 'bot', id: bot.id }, note: '', start: true }],
    ])
    expect(notices()).toEqual([t('workTasks.startFailed', { reason: '请先私聊「数据助手」一次' })])
    expect(button(wrapper, 'assign-box').exists()).toBe(false)
  })

  it('派给 AI 员工并且开成了，不提示没开成', async () => {
    taskServer({ 'GET /T-7': taskDetail(7, { assignee: me }), 'POST /T-7/assign': taskDetail(7) })
    const { wrapper } = await openPage('/work-tasks/T-7')
    await press(wrapper, 'to-ai')
    await choose(button(wrapper, 'assign-box'), bot.name)
    await press(wrapper, 'assign-submit')
    expect(button(wrapper, 'assign-box').exists()).toBe(false)
    expect(notices()).toEqual([])
  })

  const delivered = (follow: string[]) => taskDetail(7, {
    status: 'done',
    overview: overview({
      state: 'done', follow: follow.map(code => ({ key: code, code, to_name: bot.name, text: '补测试' })),
      aftercare: follow.map(code => ({ kind: 'ai' as const, to_name: bot.name, text: '补测试', code, status: 'todo' })),
    }),
  })

  it('全部开工后还有没开成的，说清还剩几件，按钮也跟着变', async () => {
    taskServer({
      'GET /T-7': delivered(['T-21', 'T-22', 'T-23']),
      'POST /T-7/start-follow-ups': delivered(['T-22', 'T-23']),
    })
    const { wrapper } = await openPage('/work-tasks/T-7')
    await press(wrapper, 'start-follow-ups')
    expect(notices()).toEqual([t('workTasks.followUpsLeft', { n: 2 })])
    expect(button(wrapper, 'start-follow-ups').text()).toBe(t('workTasks.startFollowUps', { n: 2 }))
  })

  it('全部开工都开成了不提示；整个被拒绝时只说被拒绝的原因', async () => {
    const server = taskServer({
      'GET /T-7': delivered(['T-21', 'T-22']),
      'POST /T-7/start-follow-ups': new Refused(403, '只有发起人能叫它们开工'),
    })
    const { wrapper } = await openPage('/work-tasks/T-7')
    await press(wrapper, 'start-follow-ups')
    expect(notices()).toEqual(['只有发起人能叫它们开工'])
    server.on('POST /T-7/start-follow-ups', delivered([]))
    await press(wrapper, 'start-follow-ups')
    expect(notices()).toEqual(['只有发起人能叫它们开工'])
    expect(button(wrapper, 'start-follow-ups').exists()).toBe(false)
  })
})

describe('任务页：交付、取消前先看会停掉哪些子任务', () => {
  afterEach(closePage)
  const running = [{ code: 'T-31', title: '拉退货明细' }, { code: 'T-32', title: '核对口径' }]
  // 上一个确认框收起有动画，可能还留在页面上：只看最后弹出的那个。
  const dialog = () => [...document.querySelectorAll<HTMLElement>('.el-message-box')].slice(-1)[0] ?? null
  async function answer(kind: 'confirm' | 'cancel'): Promise<void> {
    const [no, yes] = dialog()!.querySelectorAll<HTMLElement>('.el-message-box__btns button')
    ;(kind === 'confirm' ? yes : no).click()
    await flushPromises()
  }

  it.each([
    { name: '交付', action: 'deliver', url: '/T-7/complete' },
    { name: '取消', action: 'cancel-task', url: '/T-7/cancel' },
  ])('$name：列出还在跑的几件，不确认就不往下走', async ({ action, url }) => {
    const mine = taskDetail(7, { assignee: me, running_descendants: running })
    const server = taskServer({ 'GET /T-7': mine, [`POST ${url}`]: { ...mine, status: 'done' } })
    const { wrapper } = await openPage('/work-tasks/T-7')
    await press(wrapper, action)
    expect(dialog()?.textContent).toContain('有 2 件子任务正在执行')
    expect(dialog()?.textContent).toContain('T-31 拉退货明细')
    expect(dialog()?.textContent).toContain('T-32 核对口径')
    expect(button(wrapper, 'note-box').exists()).toBe(false)
    await answer('cancel')
    expect(button(wrapper, 'note-box').exists()).toBe(false)
    // 再点一次、确认了，才出说明框；写完提交才真的关掉。
    await press(wrapper, action)
    await answer('confirm')
    expect(button(wrapper, 'note-box').exists()).toBe(true)
    expect(server.writes()).toEqual([])
    await wrapper.find('[data-test="note-box"] textarea').setValue('不用再做了')
    await press(wrapper, 'note-submit')
    expect(server.writes().map(r => [r.url, r.body])).toEqual([[url, { text: '不用再做了' }]])
  })

  it.each(['deliver', 'cancel-task'])('下面没有在跑的就直接写说明，不多问一句（%s）', async (action) => {
    taskServer({ 'GET /T-7': taskDetail(7, { assignee: me, running_descendants: [] }) })
    const { wrapper } = await openPage('/work-tasks/T-7')
    await press(wrapper, action)
    expect(dialog()).toBeNull()
    expect(button(wrapper, 'note-box').exists()).toBe(true)
  })
})

describe('任务页：关注', () => {
  afterEach(closePage)

  it('点关注就关注上，再点一次取消', async () => {
    const server = taskServer({
      'GET /T-7': taskDetail(7),
      'POST /T-7/watch': ({ body }) => taskDetail(7, { watching: (body as { on: boolean }).on }),
    })
    const { wrapper } = await openPage('/work-tasks/T-7')
    const toggle = () => wrapper.findAll('.task-actions button').slice(-1)[0]!
    expect(toggle().text()).toBe(t('workTasks.watch'))
    await toggle().trigger('click')
    await flushPromises()
    expect(server.writes().map(r => r.body)).toEqual([{ on: true }])
    expect(toggle().text()).toBe(t('workTasks.unwatch'))
    await toggle().trigger('click')
    await flushPromises()
    expect(server.writes().map(r => r.body)).toEqual([{ on: true }, { on: false }])
    expect(toggle().text()).toBe(t('workTasks.watch'))
  })
})

describe('任务页：AI 牵头的事转交给人', () => {
  afterEach(closePage)
  const step = { code: 'T-10', title: '补图', status: 'in_progress' as const, who: bot.name }
  const cardFor = (code: string, to: typeof me | typeof other) => ({ code, question: `${code} 用哪张图？`, to, only: null })
  async function handTo(handover: WorkTaskDetail['handover']) {
    const server = taskServer({ 'GET /T-7': taskDetail(7, { handover }), 'POST /T-7/assign': taskDetail(7) })
    const { wrapper } = await openPage('/work-tasks/T-7')
    await press(wrapper, 'assign')
    await choose(button(wrapper, 'assign-box'), '赵六')
    return { wrapper, server }
  }
  const radio = (page: VueWrapper, label: string) =>
    page.findAll('[data-test="handover"] .el-radio').find(el => el.text().includes(label))!.find('input')

  it.each([
    ['workTasks.handStop', 'stop'],
    ['workTasks.handKeep', 'keep'],
  ])('整件事转交：%s 就按这个告诉后端', async (label, children) => {
    const { wrapper, server } = await handTo({ cards: [], steps: [step], questions: [] })
    // 还有没结束的，不选怎么办就不能提交。
    expect(button(wrapper, 'assign-submit').attributes('disabled')).toBeDefined()
    await radio(wrapper, t(label)).setValue(true)
    await press(wrapper, 'assign-submit')
    expect(server.writes().map(r => r.body)).toEqual([
      { assignee: { type: 'human', id: 'u9' }, note: '', start: false, mode: 'whole', children },
    ])
  })

  it('选过又收起，再打开时要重新选怎么办，不带着上次的', async () => {
    const { wrapper } = await handTo({ cards: [], steps: [step], questions: [] })
    await radio(wrapper, t('workTasks.handStop')).setValue(true)
    expect(button(wrapper, 'assign-submit').attributes('disabled')).toBeUndefined()
    await wrapper.find('[data-test="assign-box"] .assign-actions button').trigger('click')
    expect(button(wrapper, 'assign-box').exists()).toBe(false)
    await press(wrapper, 'assign')
    await choose(button(wrapper, 'assign-box'), '赵六')
    expect(button(wrapper, 'assign-submit').attributes('disabled')).toBeDefined()
  })

  it('有几张卡在等人时先选中问我的那张，不用找', async () => {
    const { wrapper, server } = await handTo({
      cards: [cardFor('T-8', other), cardFor('T-11', me)], steps: [], questions: [],
    })
    expect((radio(wrapper, 'T-11').element as HTMLInputElement).checked).toBe(true)
    expect((radio(wrapper, 'T-8').element as HTMLInputElement).checked).toBe(false)
    await press(wrapper, 'assign-submit')
    expect(server.writes().map(r => r.body)).toEqual([
      { assignee: { type: 'human', id: 'u9' }, note: '', start: false, mode: 'card', card: 'T-11' },
    ])
  })
})

describe('任务页：按权限和状态给按钮', () => {
  afterEach(closePage)
  const ACTIONS = ['assign', 'to-ai', 'deliver', 'cancel-task', 'reopen']
  const question = { id: 'a1', kind: 'question', to: me, question: '用哪张图？', why: '', options: [], other: true, needs_text: [], mine: true, can_answer: true }

  it.each<{ name: string; task: Partial<WorkTaskDetail>; shown: string[] }>([
    { name: '在我手上、我能管', task: { assignee: me }, shown: ['assign', 'to-ai', 'deliver', 'cancel-task'] },
    { name: '在我手上还没开始', task: { assignee: me, status: 'todo' }, shown: ['assign', 'to-ai', 'deliver', 'cancel-task'] },
    { name: '在我手上、等着下面几步', task: { assignee: me, status: 'waiting' }, shown: ['assign', 'to-ai', 'deliver', 'cancel-task'] },
    { name: '我交付过、等人验收', task: { assignee: me, status: 'review' }, shown: ['assign', 'to-ai', 'cancel-task'] },
    { name: '只是旁听到的', task: { assignee: me, status: 'shadow' }, shown: [] },
    { name: '在我手上但不能管', task: { assignee: me, can_manage: false }, shown: ['deliver'] },
    { name: '在我手上的自动记录', task: { assignee: me, mirror: true }, shown: [] },
    { name: '在别人手上、我能管', task: { assignee: other }, shown: ['assign', 'to-ai', 'cancel-task'] },
    { name: '已经在 AI 员工手上', task: { assignee: bot }, shown: ['assign', 'cancel-task'] },
    { name: '问人的问题', task: { assignee: me, ask: question }, shown: ['assign', 'cancel-task'] },
    { name: '已经完成、我能管', task: { assignee: me, status: 'done' }, shown: ['reopen'] },
    { name: '已经取消、我能管', task: { assignee: me, status: 'cancelled' }, shown: ['reopen'] },
    { name: '已经完成但不能管', task: { assignee: me, status: 'done', can_manage: false }, shown: [] },
  ])('$name', async ({ task, shown }) => {
    taskServer({ 'GET /T-7': taskDetail(7, task) })
    const { wrapper } = await openPage('/work-tasks/T-7')
    expect(ACTIONS.filter(name => button(wrapper, name).exists())).toEqual(shown)
    // 不能管的人照样能关注。
    expect(wrapper.findAll('.task-actions button').slice(-1)[0]!.text()).toBe(t('workTasks.watch'))
  })
})
