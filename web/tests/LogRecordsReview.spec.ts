import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { createPinia, setActivePinia } from 'pinia'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

vi.mock('@/api/admin', () => ({
  auditLogs: { list: vi.fn() },
  chatLogs: { list: vi.fn(), get: vi.fn(), stats: vi.fn() },
  bots: { list: vi.fn() },
}))

import { auditLogs, bots, chatLogs } from '@/api/admin'
import { i18n } from '@/i18n'
import AuditLogsView from '@/views/AuditLogsView.vue'
import ChatLogsView from '@/views/ChatLogsView.vue'

const page = (items: unknown[] = []) => ({ items, total: items.length, page: 1, per_page: 50 }) as never
let wrapper: VueWrapper

beforeEach(() => {
  setActivePinia(createPinia())
  vi.resetAllMocks()
  vi.mocked(bots.list).mockResolvedValue(page())
  vi.mocked(chatLogs.list).mockResolvedValue(page())
})
afterEach(() => { wrapper.unmount() })

async function open(view: typeof AuditLogsView | typeof ChatLogsView) {
  wrapper = mount(view as typeof ChatLogsView, { global: { plugins: [ElementPlus, i18n] }, attachTo: document.body })
  await flushPromises()
}

describe('audit log', () => {
  const entry = (id: number, diff: unknown) => ({
    id, actor_id: null, actor_login: 'zhangsan', action: 'bot.update', target_type: 'bot', target_id: `b${id}`, diff, ip: '192.0.2.1', created_at: '2026-09-10T00:00:00Z',
  })

  it('shows the old and new values when an entry is expanded', async () => {
    vi.mocked(auditLogs.list).mockResolvedValue(page([entry(3, { model: ['model-old', 'model-new'] }), entry(2, {}), entry(1, null)]))
    await open(AuditLogsView)
    expect(wrapper.text()).not.toContain('model-old')
    const icons = wrapper.findAll('.el-table__expand-icon')
    for (const icon of icons) await icon.trigger('click')
    await flushPromises()
    const details = wrapper.findAll('.el-table__expanded-cell')
    expect(details).toHaveLength(3)
    expect(JSON.parse(details[0].text())).toEqual({ model: ['model-old', 'model-new'] })
    expect(details[1].text()).toBe('无变更内容')
    expect(details[2].text()).toBe('无变更内容')
  })

  // 查 AI 员工和运行实例的改动是最常用的两类：下拉里要有，选中后照原样发给后端。
  it('filters by an action group and a target type picked from the lists', async () => {
    vi.mocked(auditLogs.list).mockResolvedValue(page())
    await open(AuditLogsView)
    const pick = async (index: number, text: string) => {
      const select = wrapper.findAllComponents({ name: 'ElSelect' })[index]
      await select.get('.el-select__wrapper').trigger('click')
      await flushPromises()
      const option = [...document.querySelectorAll<HTMLElement>('.el-select-dropdown__item')].find(el => el.textContent?.trim() === text)
      expect(option, `下拉里没有 ${text}`).toBeTruthy()
      option!.click()
      await flushPromises()
    }
    await pick(0, 'bot.')
    await pick(1, 'relay_server')
    await wrapper.get('[data-test="search"]').trigger('click')
    await flushPromises()
    expect(auditLogs.list).toHaveBeenLastCalledWith({ page: 1, per_page: 50, action: 'bot.', target_type: 'relay_server' })
  })
})

describe('chat log', () => {
  it('shows each figure of the statistics under its own heading', async () => {
    vi.mocked(chatLogs.stats).mockResolvedValue({
      total: 10, by_status: { success: 7, error: 3 }, avg_latency_ms: 1500,
      tokens: { input: 1200, output: 340, cache_read: 56, cache_creation: 78 },
      by_bot: [
        { bot_id: 'b1', bot_key: 'demo-a', bot_name: '甲员工', total: 6, success: 5, error: 1, avg_latency_ms: 900 },
        { bot_id: 'b2', bot_key: 'demo-b', bot_name: '乙员工', total: 4, success: 2, error: 2, avg_latency_ms: null },
      ],
    } as never)
    await open(ChatLogsView)
    expect(chatLogs.stats).not.toHaveBeenCalled()
    await wrapper.get('#tab-stats').trigger('click')
    await flushPromises()
    const stats = wrapper.get('#pane-stats')
    const labels = stats.findAll('.el-descriptions__label').map(l => l.text())
    const values = stats.findAll('.el-descriptions__content')
    const value = (label: string) => values[labels.indexOf(label)]
    expect(value('总量').text()).toBe('10')
    expect(value('平均耗时').text()).toBe('1500 ms')
    expect(value('状态分布').findAll('.el-tag').map(tag => tag.text())).toEqual(['成功 7', '出错 3'])
    expect(value('Token').text().replace(/\s+/g, ' ')).toBe('1200 / 340 （cache 56 / 78）')

    const heads = stats.findAll('.el-table__header th').map(th => th.text())
    const rows = stats.findAll('.el-table__body tbody tr').map(tr =>
      Object.fromEntries(tr.findAll('td').map((td, i) => [heads[i], td.text()])))
    expect(rows).toEqual([
      { 'AI 员工': '甲员工', 总量: '6', 成功: '5', 出错: '1', 平均耗时: '900 ms' },
      { 'AI 员工': '乙员工', 总量: '4', 成功: '2', 出错: '2', 平均耗时: '—' },
    ])
  })

  it('searches between the picked start and end and drops both once cleared', async () => {
    await open(ChatLogsView)
    const search = async (range: [Date, Date] | null) => {
      wrapper.getComponent({ name: 'ElDatePicker' }).vm.$emit('update:modelValue', range)
      await flushPromises()
      await wrapper.get('[data-test="search"]').trigger('click')
      await flushPromises()
      return vi.mocked(chatLogs.list).mock.lastCall![0]
    }
    expect(await search([new Date('2026-09-01T00:00:00Z'), new Date('2026-09-10T12:30:00Z')])).toEqual(
      { page: 1, per_page: 50, all_time: false, since: '2026-09-01T00:00:00.000Z', until: '2026-09-10T12:30:00.000Z' })
    expect(await search(null)).toEqual({ page: 1, per_page: 50, all_time: false })
  })
})
