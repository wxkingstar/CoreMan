import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { createPinia, setActivePinia } from 'pinia'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'

vi.mock('@/api/cron', () => ({ cron: { runs: vi.fn() } }))
vi.mock('@/api/groupObserve', () => ({ groupObserve: { decisions: vi.fn() } }))
vi.mock('@/api/admin', () => ({
  users: { list: vi.fn() },
  teams: { list: vi.fn(async () => []) },
  departments: { tree: vi.fn(async () => []) },
}))

import { users } from '@/api/admin'
import { cron } from '@/api/cron'
import { groupObserve } from '@/api/groupObserve'
import BotGroupObserve from '@/components/BotGroupObserve.vue'
import CronHistoryDrawer from '@/components/cron/CronHistoryDrawer.vue'
import { i18n, type Locale } from '@/i18n'
import UsersView from '@/views/UsersView.vue'

const global = { plugins: [ElementPlus, i18n] }
beforeEach(() => setActivePinia(createPinia()))
afterEach(() => { document.body.innerHTML = ''; i18n.global.locale.value = 'zh' })

it.each<[Locale, string, string]>([
  ['zh', '审批通过后继续', '同事答复后继续'],
  ['en', 'Continued after approval', 'Continued after a colleague replied'],
  ['ja', '承認後に継続', '同僚の回答後に継続'],
])('定时任务执行记录（%s）：审批、同事答复后续跑的触发方式写成文字', async (locale, approval, collaboration) => {
  i18n.global.locale.value = locale
  const run = (id: number, trigger_kind: string) => ({ id, trigger_kind, started_at: '2026-09-10T00:00:00Z', finished_at: null, status: 'success' })
  vi.mocked(cron.runs).mockResolvedValue({ items: ['scheduled', 'manual', 'approval', 'collaboration'].map((kind, i) => run(i, kind)), total: 4 } as never)
  const wrapper = mount(CronHistoryDrawer, { global, attachTo: document.body })
  await (wrapper.vm as unknown as { open: (job: object) => Promise<void> }).open({ id: 'j1', name: '日报' })
  await flushPromises()
  const text = document.body.textContent
  expect(text).not.toContain('cron.')
  expect(text).toContain(approval)
  expect(text).toContain(collaboration)
  wrapper.unmount()
})

it('用户列表：服务账号的来源写成文字', async () => {
  vi.mocked(users.list).mockResolvedValue({ items: [{ id: 'u1', login_name: null, display_name: '演示调用方', source: 'service', role: 'member', status: 'active', manual_fields: [], identities: [], departments: [] }], total: 1 } as never)
  const wrapper = mount(UsersView, { global })
  await flushPromises()
  expect(wrapper.text()).not.toContain('users.sources')
  expect(wrapper.text()).toContain('服务账号')
  wrapper.unmount()
})

it('旁听记录：告警与停任务、报进展的结果写成文字', async () => {
  const outcomes = ['alert_intervene', 'would_intervene', 'alert_duplicate', 'dispatch_stop', 'dispatch_status']
  vi.mocked(groupObserve.decisions).mockResolvedValue({ items: outcomes.map((outcome, id) => ({ id, outcome, chat_id: 'c', mode: 'on', would_speak: true, probability: null, messages: [], review: null, created_at: '2026-09-10T00:00:00Z' })), chats: [] } as never)
  const wrapper = mount(BotGroupObserve, { props: { botId: 'b1', mode: 'on' }, global })
  await flushPromises()
  for (const code of outcomes) expect(wrapper.text()).not.toContain(code)
  expect(wrapper.text()).toContain('重复告警，不再排查')
  wrapper.unmount()
})
