import { flushPromises, type VueWrapper } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { formatDateTime } from '@/utils/format'
import {
  bot, button, closePage, deferred, historyLine, me, notices, openPage, overview, press, Refused, t, taskDetail, taskRow, taskServer, until,
} from './workTaskPages'

const heading = (page: VueWrapper) => page.find('h1').text()

describe('任务页：打开和返回', () => {
  afterEach(closePage)

  it('取不到时写明原因，点重新加载能恢复', async () => {
    const server = taskServer({ 'GET /T-404': new Refused(404, '任务不存在') })
    const { wrapper } = await openPage('/work-tasks/T-404')
    const failed = wrapper.find('.cm-state .el-alert')
    expect(failed.text()).toContain('任务不存在')
    server.on('GET /T-404', taskDetail(404, { title: '补发退货单' }))
    await failed.find('button').trigger('click')
    await flushPromises()
    expect(wrapper.find('.cm-state .el-alert').exists()).toBe(false)
    expect(heading(wrapper)).toContain('补发退货单')
  })

  it('从列表点进来的，返回后还是原来那一栏和筛选', async () => {
    taskServer({ 'GET ': { items: [taskRow(7)], counts: {}, needs_me: 0 }, 'GET /T-7': taskDetail(7) })
    const { wrapper, router } = await openPage('/work-tasks?view=created&status=in_progress')
    await wrapper.find('.tasks-table .el-table__row').trigger('click')
    await until(() => button(wrapper, 'back-to-list').exists())
    await press(wrapper, 'back-to-list')
    await until(() => router.currentRoute.value.name === 'work-tasks')
    expect(router.currentRoute.value.query).toEqual({ view: 'created', status: 'in_progress' })
  })

  it('从另一件任务点过来的，返回列表不会退到那件任务', async () => {
    taskServer({
      'GET ': { items: [], counts: {}, needs_me: 0 },
      'GET /T-7': taskDetail(7, { parent: { code: 'T-5', title: '上级' } }), 'GET /T-5': taskDetail(5),
    })
    const { wrapper, router } = await openPage('/work-tasks/T-7')
    await router.push('/work-tasks/T-5')
    await flushPromises()
    await press(wrapper, 'back-to-list')
    await until(() => router.currentRoute.value.path !== '/work-tasks/T-5')
    expect(router.currentRoute.value.fullPath).toBe('/work-tasks')
  })

  it('从别的页面点过来的，返回也是到任务列表', async () => {
    taskServer({ 'GET ': { items: [], counts: {}, needs_me: 0 }, 'GET /T-7': taskDetail(7) })
    const { wrapper, router } = await openPage('/dashboard')
    await router.push('/work-tasks/T-7')
    await flushPromises()
    await press(wrapper, 'back-to-list')
    await until(() => router.currentRoute.value.name !== 'work-task')
    expect(router.currentRoute.value.fullPath).toBe('/work-tasks')
  })

  it('换到一件取不到的任务，不留着上一件的内容和按钮', async () => {
    taskServer({ 'GET /T-7': taskDetail(7), 'GET /T-9': new Refused(403, '没有权限看这件任务') })
    const { wrapper, router } = await openPage('/work-tasks/T-7')
    expect(button(wrapper, 'cancel-task').exists()).toBe(true)
    await router.push('/work-tasks/T-9')
    await flushPromises()
    expect(wrapper.text()).toContain('没有权限看这件任务')
    expect(wrapper.text()).not.toContain('第 7 件事')
    expect(button(wrapper, 'cancel-task').exists()).toBe(false)
  })

  const question = (code: string) => ({
    id: 'a1', kind: 'question', to: me, question: '按单数还是按金额？', why: '', options: [{ key: 'o1', label: '按单数' }],
    other: true, needs_text: [], mine: true, can_answer: true, code, title: '问口径',
  })

  it('答的是这件事自己的问题：直接换成返回的内容，不再重新取整页', async () => {
    const server = taskServer({
      'GET /T-7': taskDetail(7, { overview: overview({ state: 'need_human', asks: [question('T-7')] }) }),
      'POST /T-7/answer': taskDetail(7, { overview: overview({ latest: { text: '收到，按单数算', at: '2026-11-02T00:06:00Z', actor_name: bot.name } }) }),
    })
    const { wrapper } = await openPage('/work-tasks/T-7')
    await press(wrapper, 'ask-option-o1')
    expect(button(wrapper, 'overview-latest').text()).toContain('收到，按单数算')
    expect(button(wrapper, 'overview-asks').exists()).toBe(false)
    expect(server.to('GET /T-7')).toHaveLength(1)
  })

  it('答的是下面某一步的问题：页面还是这件事，内容重新取', async () => {
    const server = taskServer({
      'GET /T-7': taskDetail(7, { overview: overview({ state: 'need_human', asks: [question('T-8')] }) }),
      'POST /T-8/answer': taskDetail(8),
    })
    const { wrapper } = await openPage('/work-tasks/T-7')
    server.on('GET /T-7', taskDetail(7))
    await press(wrapper, 'ask-option-o1')
    expect(heading(wrapper)).toContain('T-7')
    expect(button(wrapper, 'overview-asks').exists()).toBe(false)
    expect(server.to('GET /T-7')).toHaveLength(2)
  })
})

describe('任务页：标签页没在看时不刷新', () => {
  let hidden = false
  const look = async (away: boolean): Promise<void> => {
    hidden = away
    document.dispatchEvent(new Event('visibilitychange'))
    await flushPromises()
  }
  beforeEach(() => {
    hidden = false
    Object.defineProperty(document, 'hidden', { configurable: true, get: () => hidden })
    vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval'] })
  })
  afterEach(() => {
    closePage()
    vi.useRealTimers()
    Reflect.deleteProperty(document, 'hidden')
  })

  it('切走后不再请求，切回来不用等下一个 15 秒就是最新的', async () => {
    const server = taskServer({ 'GET /T-7': taskDetail(7, { events: [historyLine(3, '开始拉明细')] }) })
    const { wrapper } = await openPage('/work-tasks/T-7')
    const refreshes = () => server.to('GET /T-7').length - 1
    await look(true)
    vi.advanceTimersByTime(30_000)
    await flushPromises()
    expect(refreshes()).toBe(0)
    server.on('GET /T-7', taskDetail(7, { events_after: 3, events: [historyLine(4, '明细拉完了')] }))
    await look(false)
    expect(refreshes()).toBe(1)
    expect(server.sent.slice(-1)[0]!.params).toEqual({ after_event: 3 })
    expect(button(wrapper, 'work-task-timeline').text()).toContain('明细拉完了')
    // 回来以后照常每 15 秒取一次。
    vi.advanceTimersByTime(15_000)
    await flushPromises()
    expect(refreshes()).toBe(2)
  })

  it('离开任务页以后，切标签页、过多久都不再请求', async () => {
    const server = taskServer({ 'GET /T-7': taskDetail(7) })
    await openPage('/work-tasks/T-7')
    closePage()
    const before = server.sent.length
    await look(true)
    await look(false)
    vi.advanceTimersByTime(30_000)
    await flushPromises()
    expect(server.sent).toHaveLength(before)
  })
})

describe('任务页：往前翻经过', () => {
  afterEach(closePage)
  const recent = [historyLine(50, '最近一条')]
  const lines = (page: VueWrapper) => button(page, 'work-task-timeline').findAll('.event-text').map(el => el.text())
  const reads = (page: VueWrapper, text: string) => lines(page).filter(line => line.includes(text)).length

  it('翻的时候换到了别的任务，迟到的经过不接到新任务上', async () => {
    const slow = deferred<unknown>()
    taskServer({
      'GET /T-7': taskDetail(7, { events: recent, events_more: true }),
      'GET /T-7/events': () => slow.promise,
      'GET /T-9': taskDetail(9, { events: [historyLine(80, '第 9 件的经过')], events_more: true }),
    })
    const { wrapper, router } = await openPage('/work-tasks/T-7')
    await press(wrapper, 'older-events')
    await router.push('/work-tasks/T-9')
    await flushPromises()
    slow.resolve({ events: [historyLine(10, '第 7 件的老经过')], events_more: false })
    await flushPromises()
    expect(heading(wrapper)).toContain('T-9')
    expect(lines(wrapper)).toHaveLength(1)
    expect(reads(wrapper, '第 9 件的经过')).toBe(1)
    expect(button(wrapper, 'older-events').exists()).toBe(true)
  })

  it('翻的时候发了评论、整份经过已经拿回来，同一段不重复出现', async () => {
    const slow = deferred<unknown>()
    const old = historyLine(10, '最早的一条')
    taskServer({
      'GET /T-7': taskDetail(7, { events: recent, events_more: true }),
      'GET /T-7/events': () => slow.promise,
      'POST /T-7/comment': taskDetail(7, { events: [old, ...recent, historyLine(51, '补一句')] }),
    })
    const { wrapper } = await openPage('/work-tasks/T-7')
    await press(wrapper, 'older-events')
    await wrapper.find('textarea[data-test="comment-input"]').setValue('补一句')
    await press(wrapper, 'comment-submit')
    slow.resolve({ events: [old], events_more: true })
    await flushPromises()
    expect(lines(wrapper)).toHaveLength(3)
    expect(reads(wrapper, '最早的一条')).toBe(1)
    // 全都在页面上了，不会又冒出「更早的」。
    expect(button(wrapper, 'older-events').exists()).toBe(false)
  })

  it('翻的时候又有了新经过：更早的接上，新的那条也不丢', async () => {
    const slow = deferred<unknown>()
    taskServer({
      'GET /T-7': taskDetail(7, { events: recent, events_more: true }),
      'GET /T-7/events': () => slow.promise,
      'POST /T-7/comment': taskDetail(7, { title: '改过的标题', events: [...recent, historyLine(51, '补一句')], events_more: true }),
    })
    const { wrapper } = await openPage('/work-tasks/T-7')
    await press(wrapper, 'older-events')
    await wrapper.find('textarea[data-test="comment-input"]').setValue('补一句')
    await press(wrapper, 'comment-submit')
    slow.resolve({ events: [historyLine(10, '最早的一条')], events_more: false })
    await flushPromises()
    expect(heading(wrapper)).toContain('改过的标题')
    // 新的在上，最早的在最下面。
    expect(lines(wrapper)).toEqual([
      expect.stringContaining('补一句'), expect.stringContaining('最近一条'), expect.stringContaining('最早的一条'),
    ])
    expect(button(wrapper, 'older-events').exists()).toBe(false)
  })

  it('没翻成时说明原因，已有的经过还在，可以再点一次', async () => {
    const server = taskServer({
      'GET /T-7': taskDetail(7, { events: [...recent, historyLine(52, '刚发生的')], events_more: true }),
      'GET /T-7/events': new Refused(500, '服务暂时不可用'),
    })
    const { wrapper } = await openPage('/work-tasks/T-7')
    await press(wrapper, 'older-events')
    expect(notices()).toEqual(['服务暂时不可用'])
    expect(reads(wrapper, '最近一条')).toBe(1)
    server.on('GET /T-7/events', { events: [historyLine(10, '最早的一条')], events_more: false })
    await press(wrapper, 'older-events')
    expect(server.to('GET /T-7/events').map(r => r.params)).toEqual([{ before: 50, limit: 200 }, { before: 50, limit: 200 }])
    expect(reads(wrapper, '最早的一条')).toBe(1)
  })
})

describe('任务页：给 AI 看的那一层', () => {
  afterEach(closePage)
  const run = {
    id: 1, bot: { id: bot.id, name: bot.name }, trigger: 'comment', triggered_by: {}, status: 'done', outcome: '按新口径重算了一遍',
    session_key: 'demo-session', chat_task_id: 301, started_at: '2026-11-02T01:00:00Z', ended_at: '2026-11-02T01:20:00Z',
  }
  const decision = {
    id: 5, probability: null, outcome: 'dispatched', created_at: '2026-11-02T00:00:00Z',
    recent_messages: [{ sender: '韩梅梅', sender_kind: 'human', text: '退货率怎么又涨了' }],
    dispatch: { assignee: 'demo-bot' },
  }
  async function layer(agent: object, over = {}) {
    taskServer({ 'GET /T-7': taskDetail(7, { agent: { brief: '', digest: '', report: '', waiting_on: null, tier: null, tier_reason: null, runs: [], decision: null, ...agent }, ...over }) })
    const { wrapper } = await openPage('/work-tasks/T-7')
    /** 点标题展开这一块，返回展开后的文字。 */
    return async (title: string): Promise<string> => {
      const block = button(wrapper, 'agent-layer').findAll('.el-collapse-item').find(el => el.find('.el-collapse-item__header').text() === title)
      if (!block) throw new Error(`没有「${title}」这一块`)
      await block.find('.el-collapse-item__header').trigger('click')
      expect(block.classes()).toContain('is-active')
      return block.find('.el-collapse-item__content').text()
    }
  }

  it('交代的话和交回的报告各自一块，不串', async () => {
    const open = await layer({ brief: '按单数拉退货明细', report: '# 退货明细已拉完' })
    expect(await open(t('workTasks.brief'))).toBe('按单数拉退货明细')
    expect(await open(t('workTasks.report'))).toBe('# 退货明细已拉完')
  })

  it('交接摘要和每一轮：谁、什么时候、为什么开工、结果怎样', async () => {
    const open = await layer({
      digest: '口径已经确认：按单数',
      runs: [run, { ...run, id: 2, trigger: 'cron', status: 'failed', outcome: '', session_key: 'demo-later', chat_task_id: 302, started_at: '2026-11-02T03:00:00Z' }],
    })
    expect(await open(t('workTasks.digest'))).toBe('口径已经确认：按单数')
    const rounds = await open(t('workTasks.runs', { n: 2 }))
    const first = rounds.slice(0, rounds.indexOf('#301')), second = rounds.slice(rounds.indexOf('#301'))
    for (const text of [formatDateTime(run.started_at), bot.name, t('workTasks.triggers.comment'), t('workTasks.runStatuses.done'), '按新口径重算了一遍', 'demo-session']) {
      expect(first).toContain(text)
    }
    for (const text of [formatDateTime('2026-11-02T03:00:00Z'), t('workTasks.triggers.cron'), t('workTasks.runStatuses.failed'), 'demo-later', '#302']) {
      expect(second).toContain(text)
    }
  })

  it('调度依据：判断结果、概率、当时的群聊和原始输出；没有概率时是一杠', async () => {
    let shown = await (await layer({ decision }))(t('workTasks.decision'))
    expect(shown).toContain(t('groupObserve.outcomes.dispatched'))
    expect(shown).toMatch(new RegExp(`${t('workTasks.probability')}\\s+—`))
    expect(shown).toContain('韩梅梅：退货率怎么又涨了')
    expect(shown).toContain('"assignee": "demo-bot"')
    closePage()
    // 页面还不认识的判断结果照原样写出来。
    shown = await (await layer({ decision: { ...decision, probability: 0.826, outcome: 'brand_new' } }))(t('workTasks.decision'))
    expect(shown).toContain('brand_new')
    expect(shown).not.toContain('groupObserve')
    expect(shown).toContain(`${t('workTasks.probability')} 0.83`)
  })

  it('完整经过连没有给人看的话的那几条也列出来，带上细节', async () => {
    const open = await layer({}, {
      events: [historyLine(1, '开始拉明细'), historyLine(2, '', { kind: 'tool_note', agent_detail: { tool: 'query' }, milestone: false })],
    })
    const all = await open(t('workTasks.fullEvents'))
    expect(all).toContain(formatDateTime(historyLine(1, '').created_at))
    expect(all).toContain('开始拉明细')
    expect(all).toContain('tool_note')
    expect(all).toContain('"tool": "query"')
  })

  it('页面还不认识的触发方式和状态照原样写出来', async () => {
    const open = await layer({ runs: [{ ...run, trigger: 'brand_new', status: 'parked' }] })
    const rounds = await open(t('workTasks.runs', { n: 1 }))
    expect(rounds).toContain('· brand_new ·')
    expect(rounds).toContain('· parked')
  })

  it('没有的块不留空标题', async () => {
    taskServer({ 'GET /T-7': taskDetail(7) })
    const { wrapper } = await openPage('/work-tasks/T-7')
    const titles = button(wrapper, 'agent-layer').findAll('.el-collapse-item__header').map(el => el.text())
    expect(titles).toEqual([t('workTasks.fullEvents')])
  })
})
