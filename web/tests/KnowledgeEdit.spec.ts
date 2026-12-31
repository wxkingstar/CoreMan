import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus, { ElMessageBox } from 'element-plus'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type { Component } from 'vue'

vi.mock('@/api/knowledge', () => ({
  knowledge: {
    page: vi.fn(), pages: vi.fn(), addSentence: vi.fn(), changeSentence: vi.fn(), changePage: vi.fn(), revisions: vi.fn(), undo: vi.fn(),
    todo: vi.fn(), compare: vi.fn(), switchSource: vi.fn(), save: vi.fn(),
  },
}))

import { knowledge, type KnowledgeCompare, type KnowledgePageDetail, type KnowledgeRevision, type KnowledgeSentence, type KnowledgeTodo } from '@/api/knowledge'
import { i18n } from '@/i18n'
import KnowledgeHistory from '@/views/KnowledgeHistory.vue'
import KnowledgePlatform from '@/views/KnowledgePlatform.vue'
import KnowledgeSentences from '@/views/KnowledgeSentences.vue'
import KnowledgeTodoTab from '@/views/KnowledgeTodoTab.vue'

const t = i18n.global.t
const line = (id: number, over: Partial<KnowledgeSentence> = {}): KnowledgeSentence => ({ id, section: '分工', text: `第 ${id} 句`, status: 'current', origin: 'compiled', disputes: null, table: false, ...over })
const page = (statements: KnowledgeSentence[]): KnowledgePageDetail => ({
  id: 5, path: 'systems/orders', title: '订单', summary: '', topic: 'systems', visibility: 'visible', held_for: [], mentions: [], updated_at: '2026-12-31T00:00:00Z',
  counts: { current: 1, unconfirmed: 0, superseded: 0 }, content: '', version: 4, editable: true, statements,
})
const compare = (over: Partial<KnowledgeCompare> = {}): KnowledgeCompare => ({
  live: { pages: 9, current: 90, unconfirmed: 1, chars: 900 }, shadow: { pages: 7, current: 70, unconfirmed: 3, chars: 700 },
  only_live: ['decisions/2026-11'], only_shadow: [], waiting: 2, runs: [], ...over,
})
const show = async (component: Component, props: Record<string, unknown> = {}) => {
  const wrapper = mount(component, { props, global: { plugins: [ElementPlus, i18n] }, attachTo: document.body })
  await flushPromises()
  return wrapper
}

describe('editing the platform knowledge base', () => {
  beforeEach(() => {
    vi.resetAllMocks()
    vi.mocked(knowledge.compare).mockResolvedValue(compare())
  })
  afterEach(() => { vi.restoreAllMocks(); document.body.innerHTML = '' })

  it('offers what each sentence allows', async () => {
    const wrapper = await show(KnowledgeSentences, { page: page([
      line(1), line(2, { status: 'withdrawn' }), line(3, { origin: 'human' }), line(4, { table: true }), line(5, { status: 'unconfirmed', origin: 'human' }),
    ]) })
    const offered = (id: number) => ['edit', 'confirm', 'withdraw', 'restore'].filter(action => wrapper.find(`[data-test="sentence-${action}-${id}"]`).exists())
    expect([1, 2, 3, 4, 5].map(offered)).toEqual([
      ['edit', 'confirm', 'withdraw'], ['restore'], ['edit', 'withdraw'], ['confirm', 'withdraw'], ['edit', 'confirm', 'withdraw'],
    ])
    wrapper.unmount()
  })

  it('edits and adds with the version it was read at, and keeps the draft when refused', async () => {
    const wrapper = await show(KnowledgeSentences, { page: page([line(1)]) })
    vi.spyOn(ElMessageBox, 'prompt').mockResolvedValue({ value: '改好了', action: 'confirm' } as never)
    await wrapper.get('[data-test="sentence-edit-1"]').trigger('click'); await flushPromises()
    expect(knowledge.changeSentence).toHaveBeenCalledWith(1, { version: 4, action: 'edit', text: '改好了' })
    expect(wrapper.emitted('changed')).toHaveLength(1)

    const box = wrapper.get<HTMLTextAreaElement>('textarea[data-test="sentence-text"], [data-test="sentence-text"] textarea')
    await box.setValue('退货由订单助手处理')
    vi.mocked(knowledge.addSentence).mockRejectedValueOnce(new Error('这一页刚被改过'))
    await wrapper.get('[data-test="sentence-add"]').trigger('click'); await flushPromises()
    expect(box.element.value).toBe('退货由订单助手处理')
    await wrapper.get('[data-test="sentence-add"]').trigger('click'); await flushPromises()
    expect(knowledge.addSentence).toHaveBeenLastCalledWith(5, { version: 4, section: '', text: '退货由订单助手处理' })
    expect(box.element.value).toBe('')
    wrapper.unmount()
  })

  it('shows both sides of a disagreement and settles it in place', async () => {
    const row: KnowledgeTodo = {
      id: 8, page: 'systems/orders', title: '订单', version: 6, text: '退款七天到账', sources: '群聊 2026-12-20', against: { id: 1, text: '退款三天到账', sources: '规则文档 订单助手' },
    }
    vi.mocked(knowledge.todo).mockResolvedValue({ items: [row], total: 1, page: 1, per_page: 20, editable: true, feedback: 2, held: 3 })
    const wrapper = await show(KnowledgeTodoTab)
    for (const part of ['退款七天到账', '群聊 2026-12-20', '退款三天到账', '规则文档 订单助手', t('knowledge.todo.feedback', { n: 2 }), t('knowledge.todo.held', { n: 3 })]) expect(wrapper.text()).toContain(part)
    await wrapper.get('[data-test="todo-withdraw-8"]').trigger('click'); await flushPromises()
    expect(knowledge.changeSentence).toHaveBeenCalledWith(8, { version: 6, action: 'withdraw' })
    expect(knowledge.todo).toHaveBeenCalledTimes(2)
    await wrapper.get('[data-test="todo-held"]').trigger('click')
    expect(wrapper.emitted('held')).toHaveLength(1)
    wrapper.unmount()
  })

  it('only lists what is waiting while the wiki is still in the working directory', async () => {
    vi.mocked(knowledge.todo).mockResolvedValue({
      items: [{ id: 8, page: 'a/b', title: 'x', version: 1, text: 'x', sources: '', against: null }], total: 1, page: 1, per_page: 20, editable: false, feedback: 0, held: 0,
    })
    const wrapper = await show(KnowledgeTodoTab)
    expect(wrapper.text()).toContain(t('knowledge.todo.readOnly'))
    expect(wrapper.find('[data-test="todo-confirm-8"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('undoes a change from the history, never in the trial copy', async () => {
    const row: KnowledgeRevision = {
      id: 31, page: 'systems/orders', statement: 'S-1', action: 'revise', before: '三天', after: '七天', reason: '新规则', user: null, run_id: 3, undoable: true, created_at: '2026-12-31T00:00:00Z',
    }
    vi.mocked(knowledge.revisions).mockResolvedValue({ items: [row], total: 1, page: 1, per_page: 20 })
    const wrapper = await show(KnowledgeHistory, { path: 'systems/orders' })
    for (const part of ['三天', '七天', '新规则', t('knowledge.history.auto')]) expect(wrapper.text()).toContain(part)
    await wrapper.get('[data-test="undo-31"]').trigger('click'); await flushPromises()
    expect(knowledge.undo).toHaveBeenCalledWith(31)
    expect(wrapper.emitted('changed')).toHaveLength(1)
    wrapper.unmount()
    const trial = await show(KnowledgeHistory, { edition: 'shadow' })
    expect(trial.find('[data-test="undo-31"]').exists()).toBe(false)
    trial.unmount()
  })

  it('compares the trial copy and asks before switching', async () => {
    const platform = { source: 'workspace' as const, switched_at: null, shadow: true, waiting: 2 }
    const wrapper = await show(KnowledgePlatform, { platform })
    for (const part of ['900', '700', 'decisions/2026-11']) expect(wrapper.text()).toContain(part)
    const ask = vi.spyOn(ElMessageBox, 'confirm').mockRejectedValueOnce('cancel')
    await wrapper.get('[data-test="switch-source"]').trigger('click'); await flushPromises()
    expect(knowledge.switchSource).not.toHaveBeenCalled()
    ask.mockResolvedValueOnce('confirm' as never)
    await wrapper.get('[data-test="switch-source"]').trigger('click'); await flushPromises()
    expect(knowledge.switchSource).toHaveBeenCalledWith('platform')
    wrapper.unmount()
  })

  it('cannot switch before a trial copy exists', async () => {
    vi.mocked(knowledge.compare).mockResolvedValue(compare({ shadow: { pages: 0, current: 0, unconfirmed: 0, chars: 0 } }))
    const wrapper = await show(KnowledgePlatform, { platform: { source: 'workspace', switched_at: null, shadow: false, waiting: 0 } })
    expect(wrapper.find('[data-test="switch-source"]').exists()).toBe(false)
    await wrapper.get('[data-test="shadow"] input').trigger('click'); await flushPromises()
    expect(knowledge.save).toHaveBeenCalledWith({ shadow: true })
    wrapper.unmount()
  })
})
