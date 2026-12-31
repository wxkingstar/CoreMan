import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus, { ElMessage, ElMessageBox } from 'element-plus'
import { createPinia, setActivePinia } from 'pinia'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

vi.mock('@/api/knowledge', () => ({
  knowledge: { feedback: vi.fn(), handleFeedback: vi.fn(), usage: vi.fn() },
  knowledgeBrowse: { overview: vi.fn(), pages: vi.fn(), page: vi.fn(), report: vi.fn() },
}))

import { knowledge, knowledgeBrowse, type KnowledgeFeedback } from '@/api/knowledge'
import { i18n, setLocale } from '@/i18n'
import { useAuthStore } from '@/stores/auth'
import KnowledgeEntryView from '@/views/KnowledgeEntryView.vue'
import KnowledgeFeedbackTab from '@/views/KnowledgeFeedbackTab.vue'

const t = i18n.global.t
const row = { path: 'systems/orders', title: '订单系统', summary: '查订单时读', topic: 'systems', updated_at: '2026-12-31T00:00:00Z', snippets: ['退货由订单助手受理'] }
const live = { path: 'registry/bots', title: 'AI 员工', summary: '', topic: 'bots', updated_at: null, snippets: [] }
const drawer = () => document.body.querySelector<HTMLElement>('[data-test="browse-page"]')

describe('knowledge base for every member', () => {
  beforeEach(() => {
    vi.resetAllMocks()
    setActivePinia(createPinia())
    vi.mocked(knowledgeBrowse.overview).mockResolvedValue({ open: true })
    vi.mocked(knowledgeBrowse.pages).mockResolvedValue({ items: [live, row], total: 2, page: 1, per_page: 20 })
    vi.mocked(knowledgeBrowse.page).mockImplementation(async (path) => ({ ...row, path, content: '- 见 退货流程〔页面 playbooks/returns〕〔仅供参考〕\n', omitted: 2 }))
    vi.mocked(knowledgeBrowse.report).mockResolvedValue(null)
    vi.spyOn(ElMessage, 'success').mockImplementation(() => ({ close: () => undefined }) as never)
  })
  afterEach(() => { document.body.innerHTML = '' })
  const render = async () => {
    useAuthStore().user = { id: 'me', login_name: 'x', display_name: 'X', role: 'member', locale: 'zh', email: null, avatar_url: null, source: 'sync', team_id: null }
    const wrapper = mount(KnowledgeEntryView, { global: { plugins: [ElementPlus, i18n] }, attachTo: document.body })
    await flushPromises()
    return wrapper
  }

  it('says so while it is closed and asks for nothing else', async () => {
    vi.mocked(knowledgeBrowse.overview).mockResolvedValue({ open: false })
    const wrapper = await render()
    expect(wrapper.text()).toContain(t('knowledge.browse.closed'))
    expect(knowledgeBrowse.pages).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('searches, opens a page and follows its links', async () => {
    const wrapper = await render()
    for (const part of ['订单系统', '退货由订单助手受理', t('knowledge.browse.live')]) expect(wrapper.text()).toContain(part)
    await wrapper.get('[data-test="browse-search"]').setValue('退货')
    await wrapper.get('[data-test="browse-query"]').trigger('click'); await flushPromises()
    expect(knowledgeBrowse.pages).toHaveBeenLastCalledWith({ page: 1, per_page: 20, q: '退货' })
    await wrapper.get('[data-test="browse-open-systems/orders"]').trigger('click'); await flushPromises()
    expect(drawer()!.textContent).toContain(t('knowledge.browse.omitted', { n: 2 }))
    drawer()!.querySelector<HTMLAnchorElement>('a')!.click(); await flushPromises()
    expect(knowledgeBrowse.page).toHaveBeenLastCalledWith('playbooks/returns')
    wrapper.unmount()
  })

  it('marks sentences without a formal source in the language of the console', async () => {
    setLocale('en')
    const wrapper = await render()
    await wrapper.get('[data-test="browse-open-systems/orders"]').trigger('click'); await flushPromises()
    expect(drawer()!.textContent).toContain('〔For reference only〕')
    expect(drawer()!.textContent).not.toContain('〔仅供参考〕')
    setLocale('zh')
    wrapper.unmount()
  })

  it('reports what is wrong on the page being read', async () => {
    const wrapper = await render()
    await wrapper.get('[data-test="browse-open-systems/orders"]').trigger('click'); await flushPromises()
    const button = drawer()!.querySelector<HTMLButtonElement>('[data-test="browse-report"]')!
    const prompt = vi.spyOn(ElMessageBox, 'prompt').mockRejectedValueOnce('cancel')
    button.click(); await flushPromises()
    expect(knowledgeBrowse.report).not.toHaveBeenCalled()
    prompt.mockResolvedValueOnce({ value: ' 已经改了 ', action: 'confirm' } as never)
    button.click(); await flushPromises()
    expect(knowledgeBrowse.report).toHaveBeenCalledWith('systems/orders', '已经改了')
    expect(ElMessage.success).toHaveBeenCalledWith(t('knowledge.browse.reported'))
    wrapper.unmount()
  })

  it('shows administrators what is missed and lets them close feedback', async () => {
    const report: KnowledgeFeedback = {
      id: 4, bot: 'demo-bot', user: null, target: 'S-1', page: 'systems/orders', quote: '旧说法', problem: '已经改由仓库受理', evidence: 'T-9',
      status: 'open', handled_by: null, handled_at: null, created_at: '2026-12-31T00:00:00Z',
    }
    vi.mocked(knowledge.feedback).mockResolvedValue({ items: [report, { ...report, id: 5, page: '', quote: '', evidence: '' }], total: 2, page: 1, per_page: 20 })
    vi.mocked(knowledge.usage).mockResolvedValue({ searches: 9, tasks: 4, missed: 2, opened: 5, bots: [{ name: 'demo-bot', count: 9 }], missed_queries: [{ query: '换货', count: 2 }] })
    vi.mocked(knowledge.handleFeedback).mockResolvedValue({ ...report, status: 'resolved' })
    const wrapper = mount(KnowledgeFeedbackTab, { global: { plugins: [ElementPlus, i18n] }, attachTo: document.body })
    await flushPromises()
    expect(knowledge.feedback).toHaveBeenCalledWith({ page: 1, per_page: 20, status: 'open' })
    for (const part of ['换货', '已经改由仓库受理', '旧说法', t('knowledge.feedback.missing')]) expect(wrapper.text()).toContain(part)
    await wrapper.get('[data-test="feedback-open-4"]').trigger('click')
    expect(wrapper.emitted('open')).toEqual([['systems/orders']])
    await wrapper.get('[data-test="feedback-resolved-4"]').trigger('click'); await flushPromises()
    expect(knowledge.handleFeedback).toHaveBeenCalledWith(4, 'resolved')
    expect(knowledge.feedback).toHaveBeenCalledTimes(2)
    wrapper.unmount()
  })
})
