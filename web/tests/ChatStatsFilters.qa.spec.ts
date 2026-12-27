import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { createPinia, setActivePinia } from 'pinia'
import { expect, it, vi } from 'vitest'

vi.mock('@/api/admin', () => ({
  chatLogs: {
    list: vi.fn().mockResolvedValue({ items: [], total: 0, page: 1, per_page: 50 }),
    get: vi.fn(),
    stats: vi.fn().mockResolvedValue({ total: 0, by_status: {}, avg_latency_ms: null, tokens: { input: 0, output: 0, cache_read: 0, cache_creation: 0 }, by_bot: [] }),
  },
  bots: { list: vi.fn().mockResolvedValue({ items: [], total: 0 }) },
}))

import { chatLogs } from '@/api/admin'
import { i18n } from '@/i18n'
import ChatLogsView from '@/views/ChatLogsView.vue'

// Regression: live QA showed 1 filtered record but 20 records in statistics.
it('keeps the entered keyword when opening statistics', async () => {
  setActivePinia(createPinia())
  const wrapper = mount(ChatLogsView, { global: { plugins: [ElementPlus, i18n] } })
  await flushPromises()
  await wrapper.get('[data-test="filter-keyword"] input').setValue('QA-0914-C')
  await wrapper.get('#tab-stats').trigger('click')
  await flushPromises()
  expect(chatLogs.stats).toHaveBeenLastCalledWith(expect.objectContaining({ keyword: 'QA-0914-C' }))
  wrapper.unmount()
})

it('recounts without the old filters when reset on the statistics tab', async () => {
  setActivePinia(createPinia())
  const empty = { total: 0, by_status: {}, avg_latency_ms: null, tokens: { input: 0, output: 0, cache_read: 0, cache_creation: 0 }, by_bot: [] }
  vi.mocked(chatLogs.stats).mockImplementation(async (params) => ({ ...empty, total: params?.keyword ? 3 : 999 }) as never)
  const wrapper = mount(ChatLogsView, { global: { plugins: [ElementPlus, i18n] } })
  await flushPromises()
  await wrapper.get('[data-test="filter-keyword"] input').setValue('QA-0914-C')
  await wrapper.get('#tab-stats').trigger('click')
  await flushPromises()
  expect(wrapper.get('#pane-stats').text()).toContain('3')
  const reset = wrapper.findAll('button').find(b => b.text() === i18n.global.t('common.reset'))!
  await reset.trigger('click')
  await flushPromises()
  expect(wrapper.get('#pane-stats').text()).toContain('999')
  expect(vi.mocked(chatLogs.stats).mock.lastCall![0]).not.toHaveProperty('keyword')
  wrapper.unmount()
})
