import { flushPromises, type VueWrapper } from '@vue/test-utils'
import { afterEach, describe, expect, it } from 'vitest'
import type { WorkTask } from '@/api/workTasks'
import {
  bot, button, choose, closePage, deferred, me, openPage, other, press, Refused, t, taskDetail, taskRow, taskServer, until, type SentRequest,
} from './workTaskPages'

type Row = WorkTask & { id: number }
/** 和后端一样按状态、关键词、编号往前翻来取；`mine` 是首页另取的「我发起、还在进行的」。 */
function listOf(all: Row[], mine: Row[] = []) {
  return ({ params }: SentRequest) => {
    if (params.unfinished) return { items: mine, counts: {}, needs_me: 0 }
    const items = all
      .filter(row => !params.status || row.status === params.status)
      .filter(row => !params.q || row.title.includes(params.q as string))
      .filter(row => !params.before_id || row.id < (params.before_id as number))
    return { items: items.slice(0, params.limit as number), counts: { done: 3 }, needs_me: 2, upcoming: [{ code: 'T-90', title: '对接仓储系统', step: '请李雷同意合并' }] }
  }
}
const codes = (page: VueWrapper, section = 'main') =>
  button(page, `tasks-${section}`).findAll('.el-table__row .code-cell').map(el => el.text())
const search = (page: VueWrapper) => page.find<HTMLInputElement>(`input[placeholder="${t('workTasks.search')}"]`)
const more = (page: VueWrapper) => page.find('.tasks-more button')
const lastList = (sent: SentRequest[]) => sent.filter(r => r.method === 'GET' && r.url === '').slice(-1)[0]!.params

describe('任务列表：搜索和按状态筛选', () => {
  afterEach(closePage)
  const rows = [taskRow(3, { title: '退货率周报' }), taskRow(2, { title: '补商品图', status: 'done' }), taskRow(1, { title: '退货单补发', status: 'done' })]

  it('输入关键词回车只剩对得上的，清空后全回来', async () => {
    const server = taskServer({ 'GET ': listOf(rows) })
    const { wrapper } = await openPage('/work-tasks?view=all')
    expect(codes(wrapper)).toEqual(['T-3', 'T-2', 'T-1'])
    await search(wrapper).setValue(' 退货 ')
    await search(wrapper).trigger('keyup.enter')
    await flushPromises()
    expect(lastList(server.sent)).toMatchObject({ view: 'all', q: '退货' })
    expect(codes(wrapper)).toEqual(['T-3', 'T-1'])
    await search(wrapper).element.closest('.el-input')!.dispatchEvent(new MouseEvent('mouseenter'))
    await flushPromises()
    await wrapper.find('.tasks-toolbar .el-input__clear').trigger('click')
    await flushPromises()
    expect(lastList(server.sent)).not.toHaveProperty('q')
    expect(codes(wrapper)).toEqual(['T-3', 'T-2', 'T-1'])
  })

  it('选了状态只列这个状态的，也记在地址里；下拉里写着各有几件', async () => {
    const server = taskServer({ 'GET ': listOf(rows) })
    const { wrapper, router } = await openPage('/work-tasks?view=all')
    await choose(wrapper.find('.tasks-toolbar'), `${t('workTasks.statuses.done')}（3）`)
    expect(lastList(server.sent)).toMatchObject({ view: 'all', status: 'done' })
    expect(codes(wrapper)).toEqual(['T-2', 'T-1'])
    expect(router.currentRoute.value.query).toEqual({ view: 'all', status: 'done' })
  })

  it.each(['搜索', '筛选'])('首页%s时只列结果，不再夹着「我发起的」和「接下来会找我的」', async (how) => {
    const server = taskServer({ 'GET ': listOf(rows, [taskRow(9, { title: '对接仓储系统' })]) })
    const { wrapper } = await openPage('/work-tasks')
    expect(codes(wrapper, 'mine')).toEqual(['T-9'])
    if (how === '搜索') {
      await search(wrapper).setValue('补发')
      await search(wrapper).trigger('keyup.enter')
      await flushPromises()
      expect(codes(wrapper)).toEqual(['T-1'])
    } else {
      await choose(wrapper.find('.tasks-toolbar'), t('workTasks.statuses.done'))
      expect(codes(wrapper)).toEqual(['T-2', 'T-1'])
    }
    expect(lastList(server.sent)).not.toHaveProperty('unfinished')
    expect(button(wrapper, 'tasks-mine').exists()).toBe(false)
    expect(button(wrapper, 'tasks-upcoming').exists()).toBe(false)
  })

  it.each([
    ['done', { status: 'done', include_shadow: false }],
    ['shadow', { status: 'shadow', include_shadow: true }],
  ])('带着状态的地址打开就是筛好的（%s）', async (status, params) => {
    const server = taskServer({ 'GET ': listOf(rows) })
    await openPage(`/work-tasks?view=all&status=${status}`)
    expect(server.to('GET ').map(r => r.params)).toEqual([expect.objectContaining(params)])
  })

  it('地址里的状态不认识就当没筛选', async () => {
    const server = taskServer({ 'GET ': listOf(rows) })
    await openPage('/work-tasks?view=all&status=whatever')
    expect(lastList(server.sent)).not.toHaveProperty('status')
  })
})

describe('任务列表：加载更多', () => {
  afterEach(closePage)

  it('从最后一件往前接着取，接在后面不重复；取完了按钮就没了', async () => {
    const all = Array.from({ length: 53 }, (_, i) => taskRow(153 - i))
    const server = taskServer({ 'GET ': listOf(all) })
    const { wrapper } = await openPage('/work-tasks?view=all')
    expect(codes(wrapper)).toHaveLength(50)
    await more(wrapper).trigger('click')
    await flushPromises()
    expect(lastList(server.sent)).toMatchObject({ view: 'all', before_id: 104, limit: 50 })
    expect(codes(wrapper)).toEqual(all.map(row => row.code))
    expect(more(wrapper).exists()).toBe(false)
  })

  it('筛选和搜索着往后翻，接上的还是对得上的那些', async () => {
    const all = Array.from({ length: 120 }, (_, i) => taskRow(220 - i, {
      title: i % 3 ? `退货 ${i}` : `补图 ${i}`, status: i % 4 ? 'done' : 'todo',
    }))
    const wanted = all.filter(row => row.status === 'done' && row.title.includes('退货')).map(row => row.code)
    expect(wanted.length).toBeGreaterThan(50)
    const server = taskServer({ 'GET ': listOf(all) })
    const { wrapper } = await openPage('/work-tasks?view=all&status=done')
    await search(wrapper).setValue('退货')
    await search(wrapper).trigger('keyup.enter')
    await flushPromises()
    await more(wrapper).trigger('click')
    await flushPromises()
    expect(lastList(server.sent)).toMatchObject({ status: 'done', q: '退货' })
    expect(codes(wrapper)).toEqual(wanted)
  })

  it('首页往后翻，下面「我发起的」和上面「接下来会找我的」还在', async () => {
    taskServer({ 'GET ': listOf(Array.from({ length: 60 }, (_, i) => taskRow(160 - i)), [taskRow(9)]) })
    const { wrapper } = await openPage('/work-tasks')
    await more(wrapper).trigger('click')
    await flushPromises()
    expect(codes(wrapper)).toHaveLength(60)
    expect(codes(wrapper, 'mine')).toEqual(['T-9'])
    expect(button(wrapper, 'tasks-upcoming').exists()).toBe(true)
  })

  it('没翻成时说明原因，已有的行还在，可以再点一次', async () => {
    const all = Array.from({ length: 60 }, (_, i) => taskRow(160 - i))
    const server = taskServer({ 'GET ': listOf(all) })
    const { wrapper } = await openPage('/work-tasks?view=all')
    server.on('GET ', new Refused(500, '服务暂时不可用'))
    await more(wrapper).trigger('click')
    await flushPromises()
    expect(wrapper.find('.cm-state .el-alert').text()).toContain('服务暂时不可用')
    expect(codes(wrapper)).toHaveLength(50)
    server.on('GET ', listOf(all))
    await more(wrapper).trigger('click')
    await flushPromises()
    expect(wrapper.find('.cm-state .el-alert').exists()).toBe(false)
    expect(codes(wrapper)).toEqual(all.map(row => row.code))
  })

  it('换到统计那一栏就没有这个按钮了', async () => {
    taskServer({
      'GET ': listOf(Array.from({ length: 60 }, (_, i) => taskRow(160 - i))),
      'GET /stats': { days: 30, handoffs_per_task: 0, agent_first_pass_rate: null, agent_reviewed: 0, by_source: [], backlog: [] },
    })
    const { wrapper } = await openPage('/work-tasks?view=all')
    expect(more(wrapper).exists()).toBe(true)
    await button(wrapper, 'work-task-views').findAll('input').slice(-1)[0]!.setValue(true)
    await flushPromises()
    expect(button(wrapper, 'work-task-stats').exists()).toBe(true)
    expect(more(wrapper).exists()).toBe(false)
  })

  it('一页都没满时没有按钮', async () => {
    taskServer({ 'GET ': listOf([taskRow(1)]) })
    const { wrapper } = await openPage('/work-tasks?view=all')
    expect(codes(wrapper)).toEqual(['T-1'])
    expect(more(wrapper).exists()).toBe(false)
  })
})

describe('任务列表：取不到时', () => {
  afterEach(closePage)

  it('写明原因，点重新加载能恢复', async () => {
    const server = taskServer({ 'GET ': new Refused(500, '服务暂时不可用') })
    const { wrapper } = await openPage('/work-tasks?view=all')
    const failed = () => wrapper.find('.cm-state .el-alert')
    expect(failed().text()).toContain('服务暂时不可用')
    server.on('GET ', listOf([taskRow(1)]))
    await failed().find('button').trigger('click')
    await flushPromises()
    expect(failed().exists()).toBe(false)
    expect(codes(wrapper)).toEqual(['T-1'])
  })
})

describe('任务列表：从任务页返回', () => {
  afterEach(closePage)
  /** 进一件任务再按返回；返回后的刷新一直没回来，看到的就只能是记住的内容。 */
  async function thereAndBack(path: string, routes: Parameters<typeof taskServer>[0], before?: (page: VueWrapper) => Promise<void>) {
    const server = taskServer({ 'GET /T-7': taskDetail(7), ...routes })
    const { wrapper, router } = await openPage(path)
    await before?.(wrapper)
    await router.push('/work-tasks/T-7')
    await flushPromises()
    const slow = deferred<unknown>()
    for (const route of ['GET ', 'GET /stats']) server.on(route, () => slow.promise)
    router.back()
    await until(() => router.currentRoute.value.name === 'work-tasks')
    return { wrapper, server, slow }
  }

  it('搜索词和翻过的页都还在，不闪空；悄悄刷新时按已有的行数取', async () => {
    const all = Array.from({ length: 120 }, (_, i) => taskRow(220 - i, { title: `退货 ${i}` }))
    const { wrapper, server, slow } = await thereAndBack('/work-tasks?view=all', { 'GET ': listOf(all) }, async (page) => {
      await search(page).setValue('退货')
      await search(page).trigger('keyup.enter')
      await flushPromises()
      await more(page).trigger('click')
      await flushPromises()
    })
    expect(search(wrapper).element.value).toBe('退货')
    expect(codes(wrapper)).toEqual(all.slice(0, 100).map(row => row.code))
    expect(more(wrapper).exists()).toBe(true)
    expect(lastList(server.sent)).toMatchObject({ view: 'all', q: '退货', limit: 100 })
    // 刷新回来的换上去，行数不变，还能接着往下翻。
    slow.resolve({ items: [{ ...all[0], title: '退货 改过标题' }, ...all.slice(1, 100)], counts: {}, needs_me: 0 })
    await flushPromises()
    expect(codes(wrapper)).toHaveLength(100)
    expect(wrapper.text()).toContain('退货 改过标题')
    server.on('GET ', listOf(all))
    await more(wrapper).trigger('click')
    await flushPromises()
    expect(codes(wrapper)).toEqual(all.map(row => row.code))
  })

  it('首页的待处理件数、我发起的、接下来会找我的也都还在', async () => {
    const { wrapper } = await thereAndBack('/work-tasks', { 'GET ': listOf([taskRow(1)], [taskRow(2)]) })
    expect(codes(wrapper)).toEqual(['T-1'])
    expect(codes(wrapper, 'mine')).toEqual(['T-2'])
    expect(button(wrapper, 'tasks-upcoming').text()).toContain('请李雷同意合并')
    expect(wrapper.find('.view-badge').text()).toBe('2')
    // 状态下拉里各有几件也不变回 0。
    await choose(wrapper.find('.tasks-toolbar'), `${t('workTasks.statuses.done')}（3）`)
  })

  it('统计那一栏的数字也还在', async () => {
    const { wrapper } = await thereAndBack('/work-tasks?view=stats', {
      'GET /stats': {
        days: 30, handoffs_per_task: 1.25, agent_first_pass_rate: 0.8, agent_reviewed: 5, by_source: [],
        backlog: [{ assignee: other, open: 4, overdue: 1 }],
      },
    })
    expect(button(wrapper, 'work-task-stats').text()).toContain('1.25')
    expect(button(wrapper, 'work-task-stats').text()).toContain(other.name)
  })
})

describe('任务列表：每一行写着什么、点了去哪', () => {
  afterEach(closePage)

  it('点「接下来会找我的」进那件任务', async () => {
    taskServer({ 'GET ': listOf([]), 'GET /T-90': taskDetail(90) })
    const { wrapper, router } = await openPage('/work-tasks')
    await button(wrapper, 'tasks-upcoming').find('li').trigger('click')
    await until(() => router.currentRoute.value.name === 'work-task')
    expect(router.currentRoute.value.params.code).toBe('T-90')
  })

  it('下面拆了几步、做完几步，几个决策点、还剩几个没定', async () => {
    taskServer({
      'GET ': listOf([
        taskRow(5, { steps: 4, steps_done: 1, decisions: 3, decisions_open: 2 }),
        taskRow(4, { steps: 2, steps_done: 2, decisions: 0 }),
        taskRow(3, { steps: 0, decisions: 1, decisions_open: 0 }),
        taskRow(2, { steps: 0, decisions: 0 }),
      ]),
    })
    const { wrapper } = await openPage('/work-tasks?view=all')
    expect(wrapper.findAll('[data-test="work-task-inside"]').map(el => el.text())).toEqual([
      '共 4 步，做完 1 步 · 3 个决策点，2 个还没定', '共 2 步，做完 2 步', '1 个决策点',
    ])
  })

  it('AI 员工手上的标出怎么开工，结束的和人手上的不标；退回来的写明等谁处理', async () => {
    taskServer({
      'GET ': listOf([
        taskRow(6, { start_mode: 'auto' }), taskRow(5, { needs_drive: true }), taskRow(4),
        taskRow(3, { start_mode: 'auto', status: 'done' }), taskRow(2, { start_mode: 'auto', assignee: me }),
        taskRow(8, { start_mode: 'auto', status: 'cancelled' }), taskRow(7, { start_mode: 'auto', status: 'shadow' }),
        taskRow(1, { assignee: null, returned_to: other }),
      ]),
    })
    const { wrapper } = await openPage('/work-tasks?view=all')
    const rows = button(wrapper, 'tasks-main').findAll('.el-table__row')
    expect(rows.map(row => row.findAll('.title-line .el-tag').map(tag => tag.text()))).toEqual([
      [t('workTasks.autoStart')], [t('workTasks.needsDrive')], [t('workTasks.claimed')], [], [], [], [], [],
    ])
    expect(rows[0].text()).toContain(bot.name)
    expect(rows[7].text()).toContain(t('workTasks.returnedTo', { name: other.name }))
  })

  it('建好以后直接进新任务的页面', async () => {
    const server = taskServer({ 'GET ': listOf([]), 'POST ': taskDetail(31, { title: '订场地' }), 'GET /T-31': taskDetail(31, { title: '订场地' }) })
    const { wrapper, router } = await openPage('/work-tasks')
    await press(wrapper, 'work-task-new')
    const field = document.querySelector<HTMLInputElement>('[data-test="create-title"]')!
    field.value = '订场地'
    field.dispatchEvent(new Event('input'))
    await flushPromises()
    document.querySelector<HTMLElement>('[data-test="create-submit"]')!.click()
    await until(() => router.currentRoute.value.name === 'work-task')
    expect(server.writes().map(r => r.body)).toEqual([expect.objectContaining({ title: '订场地' })])
    expect(router.currentRoute.value.params.code).toBe('T-31')
    expect(wrapper.find('h1').text()).toContain('订场地')
  })
})
