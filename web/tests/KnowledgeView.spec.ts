import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus, { ElMessage, ElMessageBox } from 'element-plus'
import { beforeEach, describe, expect, it, vi } from 'vitest'

vi.mock('@/api/knowledge', () => ({
  knowledge: { overview: vi.fn(), save: vi.fn(), runs: vi.fn(), chats: vi.fn(), exclude: vi.fn(), include: vi.fn(), items: vi.fn(), purge: vi.fn(), pages: vi.fn(), page: vi.fn(), setHidden: vi.fn() },
}))

import { knowledge, type KnowledgeChat, type KnowledgeItem, type KnowledgeOverview, type KnowledgeRun } from '@/api/knowledge'
import { i18n } from '@/i18n'
import { MENU } from '@/layouts/AdminLayout.vue'
import { router } from '@/router'
import KnowledgeView from '@/views/KnowledgeView.vue'

const t = i18n.global.t
const overview = (over: Partial<KnowledgeOverview> = {}): KnowledgeOverview => ({
  enabled: true, bot_key: 'lead', bot_problem: null, schedule: { hour: 2, timezone: 'Asia/Shanghai' },
  quota: { seven_day: 95, five_hour: 80 }, review: 'daily', sensitive_keywords: ['薪酬'], cold_start: false, purge_pending: false,
  items: { compiled: 12, pending: 3, dropped: 2 }, last_run: { at: '2026-11-28T18:00:00Z', status: 'ok', error: null },
  candidates: [{ bot_key: 'lead', name: '调度员' }], readers: { mode: 'off', bot_keys: [], topics: [], members_can_browse: false }, platform: { source: 'workspace', switched_at: null, shadow: false, waiting: 0 }, reader_candidates: [{ bot_key: 'demo-bot', name: 'demo-bot' }], ...over,
})
const run = (over: Partial<KnowledgeRun> = {}): KnowledgeRun => ({
  id: 7, mode: 'daily', status: 'needs_review', provider: 'claude', model: 'm', batches: 4, failed_batches: 0, extracted: 9, dropped: 1, compiled: 8,
  detail: { hits: [{ path: 'docs/roles.md', line: 3, rule: '手机号' }], lint: [{ kind: 'orphan', path: 'docs/a.md', detail: 'x' }], notes: { group_skipped_external: 2, brand_new_note: 1 } },
  summary: '改了 docs/roles.md', error: null, started_at: '2026-11-28T18:00:00Z', finished_at: '2026-11-28T18:20:00Z', ...over,
})
const chat = (over: Partial<KnowledgeChat> = {}): KnowledgeChat => ({
  platform: 'feishu', chat_id: 'oc_a', name: '订单对接', state: 'scanning', checked_at: '2026-11-28T18:00:00Z', scan_from: null, excluded_at: null, ...over,
})
const item = (over: Partial<KnowledgeItem> = {}): KnowledgeItem => ({
  id: 31, kind: 'role', topic: '退款', text: '退款由订单助手处理。', occurred_on: '2026-11-27', confidence: 'stated', source_kind: 'group',
  source_ref: 'group:feishu:oc_a:2026-11-27', status: 'compiled', dropped_reason: null, compiled_at: null, created_at: '2026-11-28T18:00:00Z', ...over,
})
const page = <T>(items: T[]) => ({ items, total: items.length, page: 1, per_page: 20 })
const render = () => mount(KnowledgeView, { global: { plugins: [ElementPlus, i18n] }, attachTo: document.body })
type View = ReturnType<typeof render>
async function open(wrapper: View, name: string) {
  const tabs = wrapper.findComponent({ name: 'ElTabs' })
  tabs.vm.$emit('update:modelValue', name)
  tabs.vm.$emit('tab-change', name)
  await flushPromises()
}

beforeEach(() => {
  vi.restoreAllMocks()
  for (const fn of Object.values(knowledge)) vi.mocked(fn).mockReset()
  vi.mocked(knowledge.overview).mockResolvedValue(overview())
  vi.mocked(knowledge.pages).mockResolvedValue(page([]))
  vi.mocked(knowledge.runs).mockResolvedValue(page([run()]))
  vi.mocked(knowledge.chats).mockResolvedValue(page([chat(), chat({ chat_id: 'oc_b', name: null, state: 'external' }), chat({ chat_id: 'oc_c', state: 'manual' })]))
  vi.mocked(knowledge.items).mockResolvedValue(page([item(), item({ id: 32, status: 'dropped', text: '', dropped_reason: 'not_compiled' }), item({ id: 33, status: 'purged', text: '' })]))
  vi.spyOn(ElMessage, 'success').mockReturnValue({ close: () => {} })
  vi.spyOn(ElMessage, 'error').mockReturnValue({ close: () => {} })
})

describe('dispatcher knowledge base (admin)', () => {
  it('can be opened by every member, who then only browses', () => {
    expect(MENU.find((entry) => entry.key === 'knowledge')).toMatchObject({ path: '/knowledge', roles: ['ai_committee', 'platform_admin'] })
    const route = router.resolve({ name: 'knowledge' })
    expect(route.path).toBe('/knowledge')
    expect(route.meta.roles).toBeUndefined()
  })

  it('shows where things stand and what stops it from running', async () => {
    vi.mocked(knowledge.overview).mockResolvedValue(overview({ bot_problem: '承接知识库的 AI 员工已停用', purge_pending: true }))
    const wrapper = render(); await flushPromises()
    expect(wrapper.get('[data-test="bot-problem"]').text()).toContain('已停用')
    expect(wrapper.get('[data-test="purge-pending"]').text()).toContain(t('knowledge.status.purgePending'))
    const summary = wrapper.get('[data-test="summary"]').text()
    expect(summary).toContain(t('knowledge.status.counts', { n: 12, count: 3, value: 2, total: 0 }))
    expect(summary).toContain(t('knowledge.runs.statuses.ok'))
    wrapper.unmount()
  })

  it('saves the settings and shows why a save was refused', async () => {
    vi.mocked(knowledge.save).mockResolvedValue(overview({ review: 'weekly' }))
    const wrapper = render(); await flushPromises()
    await wrapper.get('[data-test="save"]').trigger('click'); await flushPromises()
    expect(knowledge.save).toHaveBeenCalledWith({
      bot_key: 'lead', enabled: true, hour: 2, timezone: 'Asia/Shanghai', quota_7d: 95, quota_5h: 80, review: 'daily', sensitive_keywords: ['薪酬'],
      readers: 'off', reader_bots: [], reader_topics: [], members_can_browse: false,
    })
    expect(ElMessage.success).toHaveBeenCalledWith(t('knowledge.settings.saved'))

    vi.mocked(knowledge.save).mockRejectedValue(new Error('先指定承接知识库的 AI 员工，再开启'))
    await wrapper.get('[data-test="save"]').trigger('click'); await flushPromises()
    expect(ElMessage.error).toHaveBeenCalledWith('先指定承接知识库的 AI 员工，再开启')
    wrapper.unmount()
  })

  it('leaves the holder out when none is chosen yet', async () => {
    vi.mocked(knowledge.overview).mockResolvedValue(overview({ bot_key: null, enabled: false, candidates: [] }))
    vi.mocked(knowledge.save).mockResolvedValue(overview({ bot_key: null, enabled: false }))
    const wrapper = render(); await flushPromises()
    expect(wrapper.text()).toContain(t('knowledge.settings.noCandidates'))
    await wrapper.get('[data-test="save"]').trigger('click'); await flushPromises()
    expect(vi.mocked(knowledge.save).mock.calls[0][0]).not.toHaveProperty('bot_key')
    wrapper.unmount()
  })

  it('lists runs only when the tab is opened, with a readable result', async () => {
    const wrapper = render(); await flushPromises()
    expect(knowledge.runs).not.toHaveBeenCalled()
    await open(wrapper, 'runs')
    expect(knowledge.runs).toHaveBeenCalledWith({ page: 1, per_page: 20 })
    expect(wrapper.get('[data-test="run-status-7"]').text()).toBe(t('knowledge.runs.statuses.needs_review'))
    expect(wrapper.text()).toContain('9 / 1 / 8')
    wrapper.unmount()
  })

  it('blocks a group after confirmation and unblocks it again', async () => {
    const confirm = vi.spyOn(ElMessageBox, 'confirm').mockResolvedValue('confirm' as never)
    vi.mocked(knowledge.exclude).mockResolvedValue({ purged_items: 4 })
    vi.mocked(knowledge.include).mockResolvedValue(null)
    const wrapper = render(); await flushPromises()
    await open(wrapper, 'chats')
    expect(wrapper.get('[data-test="chat-state-oc_b"]').text()).toBe(t('knowledge.chats.states.external'))
    expect(wrapper.text()).toContain(t('knowledge.chats.unnamed'))

    await wrapper.get('[data-test="chat-toggle-oc_a"]').trigger('click'); await flushPromises()
    expect(confirm.mock.calls[0][1]).toBe(t('knowledge.chats.excludeTitle', { name: '订单对接' }))
    expect(knowledge.exclude).toHaveBeenCalledWith('feishu', 'oc_a')
    expect(ElMessage.success).toHaveBeenCalledWith(t('knowledge.chats.excluded', { n: 4 }))

    await wrapper.get('[data-test="chat-toggle-oc_c"]').trigger('click'); await flushPromises()
    expect(knowledge.include).toHaveBeenCalledWith('feishu', 'oc_c')

    // 取消确认：什么都不做。
    confirm.mockRejectedValue('cancel')
    vi.mocked(knowledge.exclude).mockClear()
    await wrapper.get('[data-test="chat-toggle-oc_a"]').trigger('click'); await flushPromises()
    expect(knowledge.exclude).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('filters items and deletes one after confirmation', async () => {
    vi.spyOn(ElMessageBox, 'confirm').mockResolvedValue('confirm' as never)
    vi.mocked(knowledge.purge).mockResolvedValue({ purged_items: 1 })
    const wrapper = render(); await flushPromises()
    await open(wrapper, 'items')
    expect(wrapper.get('[data-test="item-status-32"]').text()).toBe(t('knowledge.items.statuses.dropped'))
    expect(wrapper.text()).toContain(t('knowledge.items.dropped', { detail: t('knowledge.items.notCompiled') }))
    // 已经清除的条目没有删除按钮。
    expect(wrapper.find('[data-test="item-remove-33"]').exists()).toBe(false)

    await wrapper.get('input[data-test="item-search"]').setValue('K-31')
    await wrapper.get('[data-test="item-query"]').trigger('click'); await flushPromises()
    expect(knowledge.items).toHaveBeenLastCalledWith({ page: 1, per_page: 20, q: 'K-31' })

    await wrapper.get('[data-test="item-remove-31"]').trigger('click'); await flushPromises()
    expect(knowledge.purge).toHaveBeenCalledWith([31])
    expect(ElMessage.success).toHaveBeenCalledWith(t('knowledge.items.removed'))
    wrapper.unmount()
  })

  it('stays on a later page that could not be loaded and says why', async () => {
    vi.mocked(knowledge.runs).mockImplementation(async (query) => {
      if (query.page === 2) throw new Error('数据库暂时连不上')
      return { items: [run()], total: 60, page: 1, per_page: 20 }
    })
    const wrapper = render(); await flushPromises()
    await open(wrapper, 'runs')
    await wrapper.findAll('#pane-runs li.number').find((li) => li.text() === '2')!.trigger('click'); await flushPromises()
    expect(vi.mocked(knowledge.runs).mock.calls.map(([query]) => query.page)).toEqual([1, 2])
    expect(wrapper.get('#pane-runs').text()).toContain('数据库暂时连不上')
    wrapper.unmount()
  })
})
