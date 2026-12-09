import { flushPromises, mount, RouterLinkStub } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { createPinia, setActivePinia } from 'pinia'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { createMemoryHistory, createRouter } from 'vue-router'

const seat = { tier: 1, kind: 'seat', node_name: 'node-1', provider: 'claude', seat_id: 'aaaaaaaaaaaa', account: 'b@example.com', capacity: 'ok', used: 20, lossy: false, needs_probe: false }
const other = { tier: 5, kind: 'relay', node_name: 'node-2', provider: 'codex', seat_id: null, account: 'c@example.com', capacity: 'unknown', used: null, lossy: true, needs_probe: true, bound: 3 }
const rows = [
  { id: 3, created_at: '2026-09-10T03:00:00Z', bot_id: 'b2', bot_key: 'demo-bot-2', bot_name: '演示员工二', trigger: 'manual_evacuate', mode: 'on', from_runtime: 'node-1 / claude', from_seat_id: 'default', from_account: 'a@example.com', tier: 5, kind: 'relay', target_runtime: 'node-2 / codex', target_seat_id: null, target_account: 'c@example.com', outcome: 'switched', lossy: true, duration_ms: 42000, detail: { plan: [], candidates: 0, candidates_at_decision: 3 }, error: null, resume_at: null },
  { id: 2, created_at: '2026-09-10T02:00:00Z', bot_id: 'b1', bot_key: 'demo-bot', bot_name: '演示员工', trigger: 'pre_turn', mode: 'on', from_runtime: 'node-1 / claude', from_seat_id: 'default', from_account: 'a@example.com', tier: null, kind: null, target_runtime: null, target_seat_id: null, target_account: null, outcome: 'waiting', lossy: false, duration_ms: null, detail: { plan: [], candidates: 0 }, error: null, resume_at: '2026-09-10T05:00:00Z' },
  { id: 1, created_at: '2026-09-10T00:00:00Z', bot_id: 'b1', bot_key: 'demo-bot', bot_name: '演示员工', trigger: 'limit_hit', mode: 'observe', from_runtime: 'node-1 / claude', from_seat_id: 'default', from_account: 'a@example.com', tier: 1, kind: 'seat', target_runtime: 'node-1 / claude', target_seat_id: 'aaaaaaaaaaaa', target_account: 'b@example.com', outcome: 'observed', lossy: false, duration_ms: 1500, detail: { plan: [seat, other], candidates: 2 }, error: null, resume_at: null },
]
const gates = { auto_switch_mode: 'observe', session_state_mirror: 'on', workspace_delta_sync: 'off', workspace_env_carry: 'off', handoff_summary: false }

vi.mock('@/api/autoSwitch', () => ({ autoSwitch: { list: vi.fn(), gates: vi.fn(), pending: vi.fn() } }))
vi.mock('@/api/admin', () => ({ bots: { list: vi.fn().mockResolvedValue({ items: [{ id: 'b1', name: '演示员工' }], total: 1, page: 1, per_page: 200 }) } }))

import { autoSwitch } from '@/api/autoSwitch'
import { i18n } from '@/i18n'
import { useAuthStore } from '@/stores/auth'
import AutoSwitchEventsView from '@/views/AutoSwitchEventsView.vue'

type Vm = { range: [Date, Date] | null; paged: { filters: { bot_id: string | null; outcome: string; trigger: string }; load: () => Promise<void> } }

function mountPage(role = 'platform_admin') {
  useAuthStore().user = { id: 'me', login_name: 'ops', display_name: 'Ops', role, locale: 'zh', email: null, avatar_url: null, source: 'sync', team_id: null }
  return mount(AutoSwitchEventsView, { global: { plugins: [ElementPlus, i18n], stubs: { RouterLink: RouterLinkStub } } })
}

describe('AutoSwitchEventsView', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    vi.mocked(autoSwitch.list).mockReset().mockResolvedValue({ items: rows, total: 3, page: 1, per_page: 50 } as never)
    vi.mocked(autoSwitch.gates).mockReset().mockResolvedValue(gates as never)
    vi.mocked(autoSwitch.pending).mockReset().mockResolvedValue({ items: [] } as never)
  })

  it('lists queued switches that have no record yet', async () => {
    vi.mocked(autoSwitch.pending).mockResolvedValue({ items: [
      { task_id: 7, bot_id: 'b1', bot_key: 'demo-bot', bot_name: '排队员工', trigger: 'limit_hit', state: 'queued', queued_at: '2026-09-10T04:00:00Z', started_at: null, from_runtime: 'node-1 / claude', from_seat_id: 'default', from_account: 'a@example.com', tier: 2, kind: 'relay', target_runtime: 'node-2 / claude', target_seat_id: null, target_account: 'd@example.com', lossy: false },
      { task_id: 8, bot_id: 'b2', bot_key: 'demo-bot-2', bot_name: '切换员工', trigger: 'manual_evacuate', state: 'running', queued_at: '2026-09-10T04:30:00Z', started_at: '2026-09-10T04:31:00Z', from_runtime: 'node-1 / claude', from_seat_id: null, from_account: null, tier: 4, kind: 'relay', target_runtime: 'node-2 / codex', target_seat_id: null, target_account: null, lossy: true },
    ] } as never)
    const wrapper = mountPage()
    await flushPromises()
    const section = wrapper.get('[data-test="auto-switch-pending"]')
    expect(section.text()).toContain('排队员工')
    expect(section.text()).toContain('2026-09-10 12:00:00')
    expect(section.text()).toContain('→ node-2 / claude · d@example.com')
    expect(section.findAll('[data-test="pending-state"]').map(w => w.text())).toEqual([
      i18n.global.t('autoSwitch.pending.state.queued'),
      i18n.global.t('autoSwitch.pending.state.running'),
    ])
    // 刷新记录时排队的也跟着刷新。
    await wrapper.get('[data-test="search"]').trigger('click')
    expect(autoSwitch.pending).toHaveBeenCalledTimes(2)
    wrapper.unmount()
  })

  it('says so when nothing is queued', async () => {
    const wrapper = mountPage()
    await flushPromises()
    expect(wrapper.get('[data-test="auto-switch-pending-empty"]').text()).toBe(i18n.global.t('autoSwitch.pending.empty'))
    wrapper.unmount()
  })

  it('lists records in words and shows the mode with the other switches', async () => {
    const wrapper = mountPage()
    await flushPromises()
    const text = wrapper.text()
    expect(text).toContain('演示员工')
    expect(text).toContain('2026-09-10 08:00:00')
    // 原因、层、结果都写成文字。
    expect(text).toContain(i18n.global.t('autoSwitch.triggers.limit_hit'))
    expect(text).toContain(i18n.global.t('autoSwitch.tiers.1'))
    expect(text).toContain(i18n.global.t('autoSwitch.outcomes.observed'))
    expect(text).toContain('node-1 / claude · 席位 default · a@example.com')
    expect(text).toContain('→ node-1 / claude · 席位 aaaaaaaaaaaa · b@example.com')
    expect(text).toContain('1.5s')
    // 手动迁出、换到另一种 AI 的那条：层与「有损」都标出来。
    expect(text).toContain(i18n.global.t('autoSwitch.triggers.manual_evacuate'))
    expect(text).toContain(i18n.global.t('autoSwitch.tiers.5'))
    expect(text).toContain(i18n.global.t('autoSwitch.lossy'))
    // 在等额度的那条：没有目标，说明里写预计恢复时间。
    expect(text).toContain('→ ' + i18n.global.t('autoSwitch.noTarget'))
    expect(text).toContain('2026-09-10 13:00:00')
    // 顶上：档位醒目显示，平台管理员有去设置页的链接；另外几个开关只读。
    expect(wrapper.get('[data-test="auto-switch-current-mode"]').text()).toBe(i18n.global.t('settings.autoSwitchModes.observe'))
    expect(wrapper.getComponent(RouterLinkStub).props('to')).toBe('/settings')
    expect(wrapper.get('[data-test="gate-session_state_mirror"]').text()).toContain(i18n.global.t('autoSwitch.on'))
    expect(wrapper.get('[data-test="gate-workspace_delta_sync"]').text()).toContain(i18n.global.t('autoSwitch.off'))
    expect(wrapper.get('[data-test="gate-handoff_summary"]').text()).toContain(i18n.global.t('autoSwitch.notConfigured'))
    wrapper.unmount()
  })

  it('links an AI committee member to settings to change the mode', async () => {
    const wrapper = mountPage('ai_committee')
    await flushPromises()
    expect(wrapper.find('[data-test="auto-switch-settings"]').exists()).toBe(true)
    wrapper.unmount()
  })

  // 空筛选项不进 query；时间范围转成 ISO 字符串（同审计日志页）。
  it('sends only the chosen filters', async () => {
    const wrapper = mountPage()
    await flushPromises()
    expect(autoSwitch.list).toHaveBeenLastCalledWith({ page: 1, per_page: 50 })
    const vm = wrapper.vm as unknown as Vm
    vm.paged.filters.bot_id = 'b1'
    vm.paged.filters.outcome = 'failed'
    vm.paged.filters.trigger = 'manual_evacuate'
    vm.range = [new Date('2026-09-01T00:00:00Z'), new Date('2026-09-10T00:00:00Z')]
    await flushPromises()
    await wrapper.get('[data-test="search"]').trigger('click')
    await flushPromises()
    expect(autoSwitch.list).toHaveBeenLastCalledWith({ page: 1, per_page: 50, bot_id: 'b1', outcome: 'failed', trigger: 'manual_evacuate', since: '2026-09-01T00:00:00.000Z', until: '2026-09-10T00:00:00.000Z' })
    await wrapper.get('[data-test="reset"]').trigger('click')
    await flushPromises()
    expect(autoSwitch.list).toHaveBeenLastCalledWith({ page: 1, per_page: 50 })
    wrapper.unmount()
  })

  // 迁出节点对话框里的链接带着筛选条件：打开就只看这些记录。
  it('starts with the filters given in the address', async () => {
    useAuthStore().user = { id: 'me', login_name: 'ops', display_name: 'Ops', role: 'platform_admin', locale: 'zh', email: null, avatar_url: null, source: 'sync', team_id: null }
    const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/auto-switch', component: AutoSwitchEventsView }] })
    await router.push('/auto-switch?trigger=manual_evacuate&bot_id=b1')
    const wrapper = mount(AutoSwitchEventsView, { global: { plugins: [ElementPlus, i18n, router] } })
    await flushPromises()
    expect(vi.mocked(autoSwitch.list).mock.calls[0][0]).toMatchObject({ trigger: 'manual_evacuate', bot_id: 'b1' })
    wrapper.unmount()
  })

  it('expands a row to show the ranked plan stored with it', async () => {
    const wrapper = mountPage()
    await flushPromises()
    expect(wrapper.find('[data-test="auto-switch-plan"]').exists()).toBe(false)
    // 最后一行（只记录的那条）带着当时排好的两个候选。
    await wrapper.findAll('.el-table__expand-icon')[2].trigger('click')
    await flushPromises()
    const plan = wrapper.get('[data-test="auto-switch-plan"]')
    const lines = plan.findAll('[data-test="plan-candidate"]').map(tr => tr.text())
    expect(lines).toHaveLength(2)
    expect(lines[0]).toContain(i18n.global.t('autoSwitch.tiers.1'))
    expect(lines[0]).toContain('node-1 / claude · 席位 aaaaaaaaaaaa · b@example.com')
    expect(lines[0]).toContain('20%')
    expect(lines[1]).toContain(i18n.global.t('autoSwitch.tiers.5'))
    expect(lines[1]).toContain('node-2 / codex · c@example.com')
    expect(lines[1]).toContain(i18n.global.t('autoSwitch.lossy'))
    expect(lines[1]).toContain(i18n.global.t('autoSwitch.needsProbe'))
    // 切换作业的结论（这里是手动迁出）不存方案，只说当时有几个候选。
    await wrapper.findAll('.el-table__expand-icon')[0].trigger('click')
    await flushPromises()
    const job = wrapper.findAll('[data-test="auto-switch-plan"]')[0]
    expect(job.text()).toContain(i18n.global.t('autoSwitch.planHint', { n: 3 }))
    expect(job.text()).toContain(i18n.global.t('autoSwitch.noPlan'))
    expect(job.findAll('[data-test="plan-candidate"]')).toHaveLength(0)
    wrapper.unmount()
  })

  it('explains an empty list, differently when the platform mode is off', async () => {
    vi.mocked(autoSwitch.list).mockResolvedValue({ items: [], total: 0, page: 1, per_page: 50 })
    let wrapper = mountPage()
    await flushPromises()
    expect(wrapper.text()).toContain(i18n.global.t('autoSwitch.empty'))
    wrapper.unmount()
    vi.mocked(autoSwitch.gates).mockResolvedValue({ ...gates, auto_switch_mode: 'off' } as never)
    wrapper = mountPage()
    await flushPromises()
    expect(wrapper.text()).toContain(i18n.global.t('autoSwitch.emptyOff'))
    expect(wrapper.text()).not.toContain(i18n.global.t('autoSwitch.empty'))
    // 筛选没命中时说的是筛选，不是档位。
    ;(wrapper.vm as unknown as Vm).paged.filters.outcome = 'failed'
    await flushPromises()
    expect(wrapper.text()).toContain(i18n.global.t('autoSwitch.emptyFiltered'))
    wrapper.unmount()
    // 开关读不到（旧服务端）：列表照常，只是顶上那一栏不显示。
    vi.mocked(autoSwitch.gates).mockRejectedValue(new Error('404'))
    wrapper = mountPage()
    await flushPromises()
    expect(wrapper.find('[data-test="auto-switch-gates"]').exists()).toBe(false)
    expect(wrapper.text()).toContain(i18n.global.t('autoSwitch.empty'))
    wrapper.unmount()
  })
})
