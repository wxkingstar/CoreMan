import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus, { ElMessage, ElMessageBox } from 'element-plus'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

vi.mock('@/api/knowledge', () => ({
  knowledge: { overview: vi.fn(), save: vi.fn(), runs: vi.fn(), chats: vi.fn(), exclude: vi.fn(), include: vi.fn(), items: vi.fn(), purge: vi.fn(), pages: vi.fn(), page: vi.fn(), setHidden: vi.fn() },
}))

import { knowledge, type KnowledgeChat, type KnowledgeItem, type KnowledgeOverview, type KnowledgeRun } from '@/api/knowledge'
import { i18n } from '@/i18n'
import KnowledgeView from '@/views/KnowledgeView.vue'

type Tab = 'runs' | 'chats' | 'items'
const TABS: Tab[] = ['runs', 'chats', 'items']
const t = i18n.global.t
const overview: KnowledgeOverview = {
  enabled: true, bot_key: 'lead', bot_problem: null, schedule: { hour: 2, timezone: 'Asia/Shanghai' }, quota: { seven_day: 95, five_hour: 80 },
  review: 'daily', sensitive_keywords: [], cold_start: false, purge_pending: false, items: { compiled: 1 }, last_run: null, candidates: [{ bot_key: 'lead', name: 'demo-bot' }],
  readers: { mode: 'off', bot_keys: [], topics: [], members_can_browse: false }, platform: { source: 'workspace', switched_at: null, shadow: false, waiting: 0 }, reader_candidates: [{ bot_key: 'demo-bot', name: 'demo-bot' }],
}
const run = (id: number, over: Partial<KnowledgeRun> = {}): KnowledgeRun => ({
  id, mode: 'daily', status: 'ok', provider: 'claude', model: `run-${id}`, batches: 1, failed_batches: 0, extracted: 0, dropped: 0, compiled: 0,
  detail: {}, summary: '', error: null, started_at: '2026-11-28T18:00:00Z', finished_at: null, ...over,
})
const chat = (id: number): KnowledgeChat => ({ platform: 'feishu', chat_id: `chats-${id}`, name: `群 ${id}`, state: 'scanning', checked_at: null, scan_from: null, excluded_at: null })
const item = (id: number): KnowledgeItem => ({
  id, kind: 'role', topic: `items-${id}`, text: '退款由订单助手处理。', occurred_on: null, confidence: 'stated', source_kind: 'group', source_ref: 'group:x', status: 'compiled', dropped_reason: null, compiled_at: null, created_at: '2026-11-28T18:00:00Z',
})
/** 每页一行、行号就是页码，看得出表里现在是哪一页。 */
const paged = <T>(row: (id: number) => T) => async (query: Record<string, string | number>) => ({ items: [row(Number(query.page))], total: 120, page: Number(query.page), per_page: Number(query.per_page) })
const marker = { runs: 'run-', chats: 'chats-', items: 'items-' }
function deferred<T>() {
  let resolve!: (value: T) => void, reject!: (reason: unknown) => void
  const promise = new Promise<T>((yes, no) => { resolve = yes; reject = no })
  return { promise, resolve, reject }
}

// 遮罩的收起动画在测试环境里走不完，这里直接把「是否在加载」写到元素上。
const loading = (element: HTMLElement, { value }: { value: boolean }) => { element.dataset.loading = String(value) }
const render = async () => {
  const wrapper = mount(KnowledgeView, { global: { plugins: [ElementPlus, i18n], directives: { loading } }, attachTo: document.body })
  await flushPromises()
  return wrapper
}
type View = Awaited<ReturnType<typeof render>>
async function open(wrapper: View, tab: Tab) { await wrapper.get(`#tab-${tab}`).trigger('click'); await flushPromises(); return wrapper.get(`#pane-${tab}`) }
const pager = (wrapper: View, tab: Tab) => wrapper.findAllComponents({ name: 'ElPagination' }).find((p) => wrapper.get(`#pane-${tab}`).element.contains(p.element))!
async function turn(wrapper: View, tab: Tab, to: number) {
  await pager(wrapper, tab).findAll('li.number').find((li) => li.text() === String(to))!.trigger('click'); await flushPromises()
}
/** 一个页签里第 index 个下拉框改成 value（index 从 0 起，不含分页条上的每页条数）。 */
async function select(wrapper: View, tab: Tab, index: number, value: string) {
  const box = wrapper.findAllComponents({ name: 'ElSelect' }).filter((s) => wrapper.get(`#pane-${tab}`).find('form').element.contains(s.element))[index]
  box.vm.$emit('update:modelValue', value); box.vm.$emit('change', value); await flushPromises()
}
const button = (wrapper: View, tab: Tab, text: string) => wrapper.get(`#pane-${tab}`).findAll('button').find((b) => b.text() === text)!

describe('browsing the knowledge base', () => {
  beforeEach(() => {
    vi.resetAllMocks()
    vi.mocked(knowledge.overview).mockResolvedValue(overview)
    vi.mocked(knowledge.pages).mockResolvedValue({ items: [], total: 0, page: 1, per_page: 20 })
    vi.mocked(knowledge.runs).mockImplementation(paged(run))
    vi.mocked(knowledge.chats).mockImplementation(paged(chat))
    vi.mocked(knowledge.items).mockImplementation(paged(item))
    vi.spyOn(ElMessage, 'success').mockReturnValue({ close: () => {} })
    vi.spyOn(ElMessage, 'error').mockReturnValue({ close: () => {} })
  })
  afterEach(() => { vi.restoreAllMocks(); document.body.innerHTML = '' })

  it.each(TABS)('turns pages of %s and goes back to the first page when the page size changes', async (tab) => {
    const wrapper = await render()
    const pane = await open(wrapper, tab)
    expect(pane.text()).toContain(`${marker[tab]}1`)
    await turn(wrapper, tab, 3)
    expect(knowledge[tab]).toHaveBeenLastCalledWith({ page: 3, per_page: 20 })
    expect(pane.text()).toContain(`${marker[tab]}3`)
    expect(pane.text()).not.toContain(`${marker[tab]}1`)

    pager(wrapper, tab).findComponent({ name: 'ElSelect' }).vm.$emit('change', 50); await flushPromises()
    expect(knowledge[tab]).toHaveBeenLastCalledWith({ page: 1, per_page: 50 })
    expect(pane.text()).toContain(`${marker[tab]}1`)
    wrapper.unmount()
  })

  it('refreshes the status and only the tab on screen, staying on its page', async () => {
    const wrapper = await render()
    const refresh = async () => { vi.clearAllMocks(); await wrapper.get('[data-test="refresh"]').trigger('click'); await flushPromises() }
    const called = () => TABS.filter((tab) => vi.mocked(knowledge[tab]).mock.calls.length)
    await refresh()
    expect(knowledge.overview).toHaveBeenCalledTimes(1)
    expect(called()).toEqual([])
    for (const tab of TABS) {
      await open(wrapper, tab)
      await turn(wrapper, tab, 2)
      await refresh()
      expect(knowledge.overview).toHaveBeenCalledTimes(1)
      expect(called()).toEqual([tab])
      expect(knowledge[tab]).toHaveBeenCalledWith({ page: 2, per_page: 20 })
    }
    wrapper.unmount()
  })

  it('goes back to the first page when the group filter changes', async () => {
    const wrapper = await render()
    await open(wrapper, 'chats')
    await turn(wrapper, 'chats', 3)
    await select(wrapper, 'chats', 0, 'skipped')
    expect(knowledge.chats).toHaveBeenLastCalledWith({ page: 1, per_page: 20, state: 'skipped' })
    wrapper.unmount()
  })

  it('sends every item filter, and clears them all on reset', async () => {
    const wrapper = await render()
    await open(wrapper, 'items')
    await select(wrapper, 'items', 0, 'group')
    await select(wrapper, 'items', 1, 'role')
    await select(wrapper, 'items', 2, 'compiled')
    await wrapper.get('input[data-test="item-search"]').setValue('退款')
    await wrapper.get('[data-test="item-query"]').trigger('click'); await flushPromises()
    const filters = { source_kind: 'group', kind: 'role', status: 'compiled', q: '退款' }
    expect(knowledge.items).toHaveBeenLastCalledWith({ page: 1, per_page: 20, ...filters })
    // 翻页要带着筛选条件，否则第二页是另一份列表。
    await turn(wrapper, 'items', 2)
    expect(knowledge.items).toHaveBeenLastCalledWith({ page: 2, per_page: 20, ...filters })
    await button(wrapper, 'items', t('knowledge.items.reset')).trigger('click'); await flushPromises()
    expect(knowledge.items).toHaveBeenLastCalledWith({ page: 1, per_page: 20 })
    expect(wrapper.get<HTMLInputElement>('input[data-test="item-search"]').element.value).toBe('')
    wrapper.unmount()
  })

  it.each(TABS)('says why %s could not be loaded, drops the old rows and loads again on retry', async (tab) => {
    const wrapper = await render()
    const pane = await open(wrapper, tab)
    vi.mocked(knowledge[tab]).mockRejectedValueOnce(new Error('数据库暂时连不上'))
    await wrapper.get('[data-test="refresh"]').trigger('click'); await flushPromises()
    expect(pane.text()).toContain('数据库暂时连不上')
    expect(pane.text()).not.toContain(`${marker[tab]}1`)
    await button(wrapper, tab, t('workspace.retry')).trigger('click'); await flushPromises()
    expect(knowledge[tab]).toHaveBeenCalledTimes(3)
    expect(pane.text()).toContain(`${marker[tab]}1`)
    expect(pane.text()).not.toContain('数据库暂时连不上')
    wrapper.unmount()
  })

  it('shows why the page itself could not be loaded and recovers on retry', async () => {
    vi.mocked(knowledge.overview).mockRejectedValueOnce(new Error('没有权限查看知识库'))
    const wrapper = await render()
    expect(wrapper.text()).toContain('没有权限查看知识库')
    expect(wrapper.find('[data-test="summary"]').exists()).toBe(false)
    await wrapper.findAll('button').find((b) => b.text() === t('workspace.retry'))!.trigger('click'); await flushPromises()
    expect(wrapper.find('[data-test="summary"]').exists()).toBe(true)
    expect(wrapper.text()).not.toContain('没有权限查看知识库')
    wrapper.unmount()
  })

  // 连着翻页时，先点的那页可能后返回：只认最后一次请求，成功和失败都一样。
  it('ignores an earlier page that answers late', async () => {
    const wrapper = await render()
    const pane = await open(wrapper, 'runs')
    const slow = deferred<never>(), broken = deferred<never>()
    vi.mocked(knowledge.runs).mockReturnValueOnce(slow.promise)
    await turn(wrapper, 'runs', 2)
    vi.mocked(knowledge.runs).mockReturnValueOnce(broken.promise)
    await turn(wrapper, 'runs', 4)
    await turn(wrapper, 'runs', 3)
    expect(pane.text()).toContain('run-3')
    expect(pane.get('.el-table').attributes('data-loading')).toBe('false')
    slow.resolve(await paged(run)({ page: 2, per_page: 20 }) as never); await flushPromises()
    expect(pane.text()).toContain('run-3')
    expect(pane.text()).not.toContain('run-2')
    broken.reject(new Error('请求超时')); await flushPromises()
    expect(pane.text()).toContain('run-3')
    expect(pane.text()).not.toContain('请求超时')
    wrapper.unmount()
  })

  it('shows the table as loading until the page asked for last has arrived', async () => {
    const wrapper = await render()
    const pane = await open(wrapper, 'runs')
    const busy = () => pane.get('.el-table').attributes('data-loading')
    const earlier = deferred<never>(), latest = deferred<never>()
    vi.mocked(knowledge.runs).mockReturnValueOnce(earlier.promise).mockReturnValueOnce(latest.promise)
    await turn(wrapper, 'runs', 2)
    await turn(wrapper, 'runs', 3)
    expect(busy()).toBe('true')
    earlier.resolve(await paged(run)({ page: 2, per_page: 20 }) as never); await flushPromises()
    expect(busy()).toBe('true')
    latest.resolve(await paged(run)({ page: 3, per_page: 20 }) as never); await flushPromises()
    expect(busy()).toBe('false')
    wrapper.unmount()
  })

  it('searches from the first page when enter is pressed', async () => {
    const wrapper = await render()
    await open(wrapper, 'items')
    await turn(wrapper, 'items', 2)
    await wrapper.get('input[data-test="item-search"]').setValue('退款')
    await wrapper.get('#pane-items form').trigger('submit'); await flushPromises()
    expect(knowledge.items).toHaveBeenLastCalledWith({ page: 1, per_page: 20, q: '退款' })
    wrapper.unmount()
  })

  // 失败原因直接写在列表里，不用点开。
  it('lists why a run failed', async () => {
    vi.mocked(knowledge.runs).mockResolvedValue({ items: [run(5, { status: 'failed', error: '节点额度用完' })], total: 1, page: 1, per_page: 20 })
    const wrapper = await render()
    const pane = await open(wrapper, 'runs')
    expect(pane.get('.el-table__body').text()).toContain('节点额度用完')
    wrapper.unmount()
  })

  // 只有其中一种内容时，也不能说「没有可看的」。
  it.each<[string, Partial<KnowledgeRun>, string]>([
    ['a summary', { summary: '改了 docs/roles.md' }, '改了 docs/roles.md'],
    ['sensitive hits', { detail: { hits: [{ path: 'docs/a.md', line: 3, rule: '手机号' }] } }, 'docs/a.md'],
    ['items left to purge', { detail: { purge_left: [31] } }, 'K-31'],
    ['page problems', { detail: { lint: [{ kind: 'orphan', path: 'docs/b.md', detail: '没有入口' }] } }, 'docs/b.md'],
    ['notes', { detail: { notes: { brand_new_note: 1 } } }, 'brand_new_note'],
  ])('does not call a run empty when it only has %s', async (_case, over, shown) => {
    vi.mocked(knowledge.runs).mockResolvedValue({ items: [run(6, over)], total: 1, page: 1, per_page: 20 })
    const wrapper = await render()
    await open(wrapper, 'runs')
    await wrapper.get('#pane-runs .el-table__expand-icon').trigger('click')
    const detail = wrapper.get('[data-test="run-detail-6"]').text()
    expect(detail).toContain(shown)
    expect(detail).not.toContain(t('knowledge.runs.nothing'))
    wrapper.unmount()
  })

  it('expands a run into what changed and what needs a look', async () => {
    vi.mocked(knowledge.runs).mockResolvedValue({ items: [
      run(7, { summary: '改了 docs/roles.md', detail: {
        hits: [{ path: 'docs/a.md', line: 3, rule: '手机号' }], purge_left: [31, 32], lost: [40],
        lint: [{ kind: 'orphan', path: 'docs/b.md', detail: '没有入口' }], notes: { group_skipped_external: 2, brand_new_note: 1 },
      } }),
      run(8, { detail: { lost: [41] } }),
      run(9),
    ], total: 3, page: 1, per_page: 20 })
    const wrapper = await render()
    await open(wrapper, 'runs')
    expect(wrapper.find('[data-test="run-detail-7"]').exists()).toBe(false)
    for (const icon of wrapper.findAll('#pane-runs .el-table__expand-icon')) await icon.trigger('click')
    const full = wrapper.get('[data-test="run-detail-7"]').text()
    expect(full).toContain('改了 docs/roles.md')
    expect(full).toContain(t('knowledge.runs.hitLine', { name: 'docs/a.md', n: 3, detail: '手机号' }))
    expect(full).toContain(`${t('knowledge.runs.purgeLeft')}K-31、K-32`)
    expect(full).toContain(`${t('knowledge.runs.lost')}K-40`)
    expect(full).toContain(`${t('knowledge.runs.lintKinds.orphan')}：docs/b.md（没有入口）`)
    expect(full).toContain(`${t('knowledge.runs.noteKinds.group_skipped_external')}：2`)
    // 后端新加的说明还没有文案时原样显示，不丢。
    expect(full).toContain('brand_new_note：1')
    expect(full).not.toContain(t('knowledge.runs.nothing'))
    const partial = wrapper.get('[data-test="run-detail-8"]').text()
    expect(partial).toBe(`${t('knowledge.runs.lost')}K-41`)
    expect(wrapper.get('[data-test="run-detail-9"]').text()).toBe(t('knowledge.runs.nothing'))
    wrapper.unmount()
  })

  // 删除不能恢复，Wiki 里引用它的内容也会一起去掉：先问清楚是哪一条，取消就不动。
  it('deletes an item only after the confirmation naming it is accepted', async () => {
    const confirm = vi.spyOn(ElMessageBox, 'confirm').mockRejectedValueOnce('cancel')
    vi.mocked(knowledge.items).mockResolvedValue({ items: [item(30), item(31)], total: 2, page: 1, per_page: 20 })
    vi.mocked(knowledge.purge).mockResolvedValue({ purged_items: 1 })
    const wrapper = await render()
    await open(wrapper, 'items')
    await wrapper.get('[data-test="item-remove-31"]').trigger('click'); await flushPromises()
    expect(confirm).toHaveBeenCalledWith(t('knowledge.items.removeBody'), t('knowledge.items.removeTitle', { name: 'K-31' }), expect.objectContaining({ confirmButtonText: t('knowledge.items.remove'), cancelButtonText: t('common.cancel') }))
    expect(knowledge.purge).not.toHaveBeenCalled()
    expect(ElMessage.success).not.toHaveBeenCalled()

    confirm.mockResolvedValueOnce('confirm' as never)
    vi.mocked(knowledge.items).mockResolvedValue({ items: [], total: 0, page: 1, per_page: 20 })
    await wrapper.get('[data-test="item-remove-31"]').trigger('click'); await flushPromises()
    expect(knowledge.purge).toHaveBeenCalledWith([31])
    expect(ElMessage.success).toHaveBeenCalledWith(t('knowledge.items.removed'))
    // 列表和上面的条数都要跟着更新。
    expect(wrapper.find('[data-test="item-remove-31"]').exists()).toBe(false)
    expect(knowledge.overview).toHaveBeenCalledTimes(2)
    wrapper.unmount()
  })

  it('tells apart an item that was already gone and one that could not be deleted', async () => {
    vi.spyOn(ElMessageBox, 'confirm').mockResolvedValue('confirm' as never)
    vi.mocked(knowledge.purge).mockResolvedValueOnce({ purged_items: 0 }).mockRejectedValueOnce(new Error('知识库正在运行，稍后再删'))
    const wrapper = await render()
    await open(wrapper, 'items')
    await wrapper.get('[data-test="item-remove-1"]').trigger('click'); await flushPromises()
    expect(ElMessage.success).toHaveBeenCalledWith(t('knowledge.items.removedNone'))
    expect(ElMessage.success).not.toHaveBeenCalledWith(t('knowledge.items.removed'))
    vi.mocked(ElMessage.success).mockClear()
    await wrapper.get('[data-test="item-remove-1"]').trigger('click'); await flushPromises()
    expect(ElMessage.error).toHaveBeenCalledWith('知识库正在运行，稍后再删')
    expect(ElMessage.success).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('shows why a group could not be blocked', async () => {
    vi.spyOn(ElMessageBox, 'confirm').mockResolvedValue('confirm' as never)
    vi.mocked(knowledge.exclude).mockRejectedValue(new Error('群不存在'))
    const wrapper = await render()
    await open(wrapper, 'chats')
    await wrapper.get('[data-test="chat-toggle-chats-1"]').trigger('click'); await flushPromises()
    expect(ElMessage.error).toHaveBeenCalledWith('群不存在')
    expect(ElMessage.success).not.toHaveBeenCalled()
    wrapper.unmount()
  })
})
