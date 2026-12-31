import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

vi.mock('@/api/knowledge', () => ({
  knowledge: { overview: vi.fn(), pages: vi.fn(), page: vi.fn(), setHidden: vi.fn() },
}))

import { knowledge, type KnowledgePageDetail, type KnowledgePageRow } from '@/api/knowledge'
import { i18n } from '@/i18n'
import KnowledgeView from '@/views/KnowledgeView.vue'

const t = i18n.global.t
const row: KnowledgePageRow = {
  id: 5, path: 'systems/orders', title: '订单系统', summary: '查订单归属时读', topic: 'systems', visibility: 'held', held_for: ['财务'], mentions: ['绩效'],
  updated_at: '2026-12-31T00:00:00Z', counts: { current: 3, unconfirmed: 1, superseded: 2 }, snippets: ['退款由订单助手处理。'],
}
const detail = (over: Partial<KnowledgePageDetail> = {}): KnowledgePageDetail => ({
  ...row, version: 4, editable: false, statements: [], content: '## 归属\n\n- 见[退款](../playbooks/refund.md#时限)和[同级](stock.md)，[总目录](../index-系统.md)（T-1，K-7）\n- [外站](https://example.com/a.md)\n', ...over,
})
const drawer = () => document.body.querySelector<HTMLElement>('[data-test="knowledge-page"]')!

describe('knowledge base pages', () => {
  beforeEach(() => {
    vi.resetAllMocks()
    vi.mocked(knowledge.overview).mockResolvedValue({
      enabled: true, bot_key: 'lead', bot_problem: null, schedule: { hour: 2, timezone: 'UTC' }, quota: { seven_day: 70, five_hour: 80 },
      review: 'daily', sensitive_keywords: [], cold_start: false, purge_pending: false, items: {}, last_run: null, candidates: [],
      readers: { mode: 'off', bot_keys: [], topics: [], members_can_browse: false }, platform: { source: 'workspace', switched_at: null, shadow: false, waiting: 0 }, reader_candidates: [{ bot_key: 'demo-bot', name: 'demo-bot' }],
    })
    vi.mocked(knowledge.pages).mockResolvedValue({ items: [row], total: 1, page: 1, per_page: 20 })
    vi.mocked(knowledge.page).mockImplementation(async (path) => detail({ path }))
    vi.mocked(knowledge.setHidden).mockResolvedValue(detail({ visibility: 'released' }))
  })
  afterEach(() => { document.body.innerHTML = '' })
  const render = async () => {
    const wrapper = mount(KnowledgeView, { global: { plugins: [ElementPlus, i18n] }, attachTo: document.body })
    await flushPromises()
    return wrapper
  }

  it('lists pages first and searches them with the matching sentences', async () => {
    const wrapper = await render()
    expect(knowledge.pages).toHaveBeenCalledWith({ page: 1, per_page: 20 })
    const text = wrapper.get('#pane-pages').text()
    for (const part of ['订单系统', '查订单归属时读', '退款由订单助手处理。', t('knowledge.pages.visibilities.held'), '绩效']) expect(text).toContain(part)
    await wrapper.get('[data-test="page-search"]').setValue('退款')
    await wrapper.get('[data-test="page-query"]').trigger('click'); await flushPromises()
    expect(knowledge.pages).toHaveBeenLastCalledWith({ page: 1, per_page: 20, q: '退款' })
    wrapper.unmount()
  })

  it('opens linked pages in place and leaves outside links alone', async () => {
    const wrapper = await render()
    await wrapper.get('[data-test="page-open-5"]').trigger('click'); await flushPromises()
    expect(knowledge.page).toHaveBeenLastCalledWith('systems/orders', 'live')
    const links = [...drawer().querySelectorAll<HTMLAnchorElement>('a')]
    expect(links.map((a) => a.dataset.wikilink ?? a.getAttribute('href'))).toEqual(['playbooks/refund', 'systems/stock', 'https://example.com/a.md'])
    expect(drawer().textContent).toContain('，总目录（')
    links[0].click(); await flushPromises()
    expect(knowledge.page).toHaveBeenLastCalledWith('playbooks/refund', 'live')
    wrapper.unmount()
  })

  it('releases a held page and refreshes the list', async () => {
    const wrapper = await render()
    await wrapper.get('[data-test="page-open-5"]').trigger('click'); await flushPromises()
    const button = drawer().querySelector<HTMLButtonElement>('[data-test="page-toggle"]')!
    expect(button.textContent).toContain(t('knowledge.pages.release'))
    button.click(); await flushPromises()
    expect(knowledge.setHidden).toHaveBeenCalledWith(5, false)
    expect(knowledge.pages).toHaveBeenCalledTimes(2)
    expect(drawer().querySelector('[data-test="page-toggle"]')!.textContent).toContain(t('knowledge.pages.hide'))
    wrapper.unmount()
  })
})
