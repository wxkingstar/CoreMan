import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { createPinia, setActivePinia } from 'pinia'
import { beforeEach, describe, expect, it, vi } from 'vitest'

const { log } = vi.hoisted(() => ({
  log: { id: 9, bot_id: 'b1', bot_key: 'sales_bot', bot_name: '销售', platform: 'wecom', user_id: 'u1', user_login: 'zhangsan', user_name: '张三', chat_type: 'single', chat_id: 'zs', session_key: 'zs', relay_session_id: 'sid', model: 'm', stream_id: 's', task_id: 1, message_type: 'text', message_preview: '你好', response_preview: '世界', tools_used: ['Bash'], status: 'success', error_code: null, latency_ms: 1234, input_tokens: 10, output_tokens: 5, cache_read_tokens: null, cache_creation_tokens: null, request_at: '2026-09-11T00:00:00Z', response_at: '2026-09-11T00:00:01Z' },
}))

vi.mock('@/api/admin', () => ({
  chatLogs: {
    list: vi.fn().mockResolvedValue({ items: [log], total: 1, page: 1, per_page: 50 }),
    get: vi.fn().mockResolvedValue({ ...log, message_content: '你好完整', response_content: '世界完整', error_message: null }),
    stats: vi.fn().mockResolvedValue({ total: 1, by_status: { success: 1 }, avg_latency_ms: 1234, tokens: { input: 10, output: 5, cache_read: 0, cache_creation: 0 }, by_bot: [{ bot_id: 'b1', bot_key: 'sales_bot', bot_name: '销售', total: 1, success: 1, error: 0, avg_latency_ms: 1234 }] }),
  },
  bots: { list: vi.fn().mockResolvedValue({ items: [{ id: 'b1', bot_key: 'sales_bot', bot_name: '销售', name: '销售' }], total: 1, page: 1, per_page: 200 }) },
}))

import { chatLogs } from '@/api/admin'
import type { ChatLogOut } from '@/api/types'
import { i18n } from '@/i18n'
import { useAuthStore } from '@/stores/auth'
import ChatLogsView from '@/views/ChatLogsView.vue'

const DETAIL = { ...log, message_content: '你好完整', response_content: '世界完整', error_message: null } as unknown as ChatLogOut

function drawerText(): string {
  return document.querySelector('[data-test="drawer"]')?.textContent ?? ''
}

describe('ChatLogsView', () => {
  beforeEach(() => setActivePinia(createPinia()))

  it('lists, filters and opens detail', async () => {
    useAuthStore().user = { id: 'u1', login_name: 'zhangsan', display_name: '张三', role: 'member', locale: 'zh', email: null, avatar_url: null, source: 'sync', team_id: null }
    const wrapper = mount(ChatLogsView, { global: { plugins: [ElementPlus, i18n] }, attachTo: document.body })
    await flushPromises()
    expect(wrapper.text()).toContain('销售')
    expect(wrapper.text()).not.toContain('sales_bot')
    expect(wrapper.text()).toContain('2026-09-11 08:00:00')
    const vm = wrapper.vm as unknown as { paged: { filters: { status: string }; load: () => Promise<void> }; openDetail: (id: number) => Promise<void> }
    vm.paged.filters.status = 'error'
    await vm.paged.load()
    expect(chatLogs.list).toHaveBeenLastCalledWith(expect.objectContaining({ status: 'error' }))
    await vm.openDetail(9)
    await flushPromises()
    expect(chatLogs.get).toHaveBeenCalledWith(9)
    expect(document.body.textContent).toContain('世界完整')
    wrapper.unmount()
  })

  // 企微引用消息与文件消息：详情端点下发 quoted_content / file_info，抽屉要把它们摊开。
  it('renders quoted content and file info in the detail drawer', async () => {
    useAuthStore().user = { id: 'u1', login_name: 'zhangsan', display_name: '张三', role: 'member', locale: 'zh', email: null, avatar_url: null, source: 'sync', team_id: null }
    vi.mocked(chatLogs.get).mockResolvedValueOnce({
      ...DETAIL,
      quoted_content: '原话',
      file_info: { filename: '季报.pdf', size: 1024, mime: 'application/pdf' },
    })
    const wrapper = mount(ChatLogsView, { global: { plugins: [ElementPlus, i18n] }, attachTo: document.body })
    await flushPromises()
    await (wrapper.vm as unknown as { openDetail: (id: number) => Promise<void> }).openDetail(9)
    await flushPromises()
    const text = drawerText()
    expect(text).toContain(i18n.global.t('chatLogs.quoted'))
    expect(text).toContain('原话')
    expect(text).toContain(i18n.global.t('chatLogs.file'))
    expect(text).toContain('季报.pdf')
    expect(text).toContain('application/pdf')
    expect(text).toContain('1.0 KB')
    wrapper.unmount()
  })

  // 业务系统日志里的 token_id：按它筛出签发它的那一轮，详情里列出本轮签过的令牌标识。
  it('filters by business token id and lists issued tokens in the detail', async () => {
    useAuthStore().user = { id: 'u1', login_name: 'zhangsan', display_name: '张三', role: 'member', locale: 'zh', email: null, avatar_url: null, source: 'sync', team_id: null }
    vi.mocked(chatLogs.get).mockResolvedValueOnce({
      ...DETAIL,
      business_tokens: [{ system_key: 'erp', provider: 'sso', audience: 'erp', subject: 'zhangsan', token_id: 'jti-123', issued_at: '2026-09-11T00:00:00Z', expires_at: '2026-09-11T01:00:00Z' }],
    })
    const wrapper = mount(ChatLogsView, { global: { plugins: [ElementPlus, i18n] }, attachTo: document.body })
    await flushPromises()
    expect(wrapper.find('[data-test="filter-token-id"]').exists()).toBe(true)
    const vm = wrapper.vm as unknown as { paged: { filters: { token_id: string }; load: () => Promise<void> }; openDetail: (id: number) => Promise<void> }
    vm.paged.filters.token_id = 'jti-123'
    await vm.paged.load()
    expect(chatLogs.list).toHaveBeenLastCalledWith(expect.objectContaining({ token_id: 'jti-123' }))
    await vm.openDetail(9)
    await flushPromises()
    const text = drawerText()
    expect(text).toContain(i18n.global.t('chatLogs.businessTokens'))
    expect(text).toContain('erp')
    expect(text).toContain('jti-123')
    wrapper.unmount()
  })

  it('omits the quoted and file blocks when the detail has neither', async () => {
    useAuthStore().user = { id: 'u1', login_name: 'zhangsan', display_name: '张三', role: 'member', locale: 'zh', email: null, avatar_url: null, source: 'sync', team_id: null }
    vi.mocked(chatLogs.get).mockResolvedValueOnce({ ...DETAIL, quoted_content: null, file_info: null })
    const wrapper = mount(ChatLogsView, { global: { plugins: [ElementPlus, i18n] }, attachTo: document.body })
    await flushPromises()
    await (wrapper.vm as unknown as { openDetail: (id: number) => Promise<void> }).openDetail(9)
    await flushPromises()
    const text = drawerText()
    expect(text).toContain('世界完整')
    expect(text).not.toContain(i18n.global.t('chatLogs.quoted'))
    expect(text).not.toContain(i18n.global.t('chatLogs.file'))
    wrapper.unmount()
  })

  // 个人助理调度公共员工的那一轮：管得着这位员工的人看得到这一行，内容只对发起的所有者开放。
  it('says the content is visible only to the initiator when it is withheld', async () => {
    useAuthStore().user = { id: 'u2', login_name: 'lisi', display_name: '李四', role: 'platform_admin', locale: 'zh', email: null, avatar_url: null, source: 'sync', team_id: null }
    const withheld = { ...log, id: 10, message_type: 'assistant_bot_help', message_preview: null, response_preview: null, tools_used: [], content_withheld: true } as unknown as ChatLogOut
    vi.mocked(chatLogs.list).mockResolvedValueOnce({ items: [withheld], total: 1, page: 1, per_page: 50 })
    vi.mocked(chatLogs.get).mockResolvedValueOnce({ ...withheld, message_content: null, response_content: null, error_message: null })
    const wrapper = mount(ChatLogsView, { global: { plugins: [ElementPlus, i18n] }, attachTo: document.body })
    await flushPromises()
    const notice = i18n.global.t('chatLogs.contentWithheld')
    expect(notice).toBe('内容仅发起人可见')
    expect(wrapper.text()).toContain(notice)
    await (wrapper.vm as unknown as { openDetail: (id: number) => Promise<void> }).openDetail(10)
    await flushPromises()
    const text = drawerText()
    expect(text).toContain(notice)
    // 没有内容可看：不摆出「消息」「回复」两个空栏。
    expect(text).not.toContain(i18n.global.t('chatLogs.response'))
    wrapper.unmount()
  })

  // 列宽合计超过常见笔记本的内容区，表格会横向滚动；操作列固定在右侧，才不用先滚到头再操作。jsdom 不排版，只能守住列属性。
  it('pins the actions column to the right so it stays reachable when the table scrolls sideways', async () => {
    useAuthStore().user = { id: 'u1', login_name: 'zhangsan', display_name: '张三', role: 'member', locale: 'zh', email: null, avatar_url: null, source: 'sync', team_id: null }
    const wrapper = mount(ChatLogsView, { global: { plugins: [ElementPlus, i18n] } })
    await flushPromises()
    const actions = wrapper.findAllComponents({ name: 'ElTableColumn' }).filter((c) => c.props('label') === i18n.global.t('common.actions'))
    expect(actions.map((c) => c.props('fixed'))).toEqual(['right'])
    wrapper.unmount()
  })
})
