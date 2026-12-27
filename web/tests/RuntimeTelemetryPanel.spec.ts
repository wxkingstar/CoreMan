import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { createPinia, setActivePinia } from 'pinia'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

vi.mock('@/api/runtimeNodes', () => ({ runtimeNodes: { list: vi.fn(), links: vi.fn().mockResolvedValue([]) } }))
vi.mock('@/api/admin', () => ({
  relays: { probe: vi.fn() },
  teams: { list: vi.fn().mockResolvedValue([]) },
  catalog: { list: vi.fn().mockResolvedValue([]) },
}))

import { runtimeNodes } from '@/api/runtimeNodes'
import HealthTag from '@/components/HealthTag.vue'
import RuntimeTelemetry from '@/components/RuntimeTelemetry.vue'
import { i18n } from '@/i18n'
import { useAuthStore } from '@/stores/auth'
import RuntimeNodesView from '@/views/RuntimeNodesView.vue'

const NOW = new Date('2026-09-10T04:00:00Z')
const minutesAgo = (n: number) => new Date(NOW.getTime() - n * 60_000).toISOString()

const backend = (over: Record<string, unknown> = {}) => ({
  id: 'r1', name: 'demo-node claude', model_provider: 'claude', bot_count: 2, effective_models: [],
  driver_health: { status: 'healthy', observed_at: minutesAgo(1), check_kind: 'driver' },
  model_health: { status: 'auth_fail', observed_at: minutesAgo(2), check_kind: 'conversation', requested_model: 'model-a', model: 'model-b', detail: '登录已失效' },
  last_model_failure: { status: 'auth_fail', observed_at: '2026-09-09T01:02:03Z', check_kind: 'conversation', error_code: 'token_expired', detail: '说明文字' },
  rate_limit_5h_used_pct: 42, rate_limit_5h_resets_at: null, rate_limit_7d_used_pct: null, rate_limit_7d_resets_at: null,
  ...over,
})

const mountPanel = (over: Record<string, unknown> = {}) =>
  mount(RuntimeTelemetry, { props: { backend: backend(over) as never }, global: { plugins: [ElementPlus, i18n] } })

describe('runtime health in the expanded row', () => {
  beforeEach(() => { vi.useFakeTimers({ toFake: ['Date', 'setInterval', 'clearInterval'], now: NOW }) })
  afterEach(() => { vi.useRealTimers() })

  it('labels the driver and the model with their own status', () => {
    const wrapper = mountPanel()
    const [driver, model] = wrapper.findAll('.runtime-telemetry > span')
    expect(driver.text()).toMatch(/^驱动\s*正常$/)
    expect(driver.find('.el-tag--success').exists()).toBe(true)
    expect(model.text()).toMatch(/^模型回复\s*认证失败$/)
    expect(model.find('.el-tag--warning').exists()).toBe(true)
    wrapper.unmount()
  })

  it('shows when it was observed, which model answered and the last failure', () => {
    const wrapper = mountPanel()
    const lines = wrapper.findAll('small').map(s => s.text())
    expect(lines).toContain('观测时间 2026-09-10 11:58:00')
    expect(lines).toContain('请求模型 model-a · 实际模型 model-b')
    expect(lines).toContain('登录已失效')
    expect(lines).toContain('最近失败（历史） 2026-09-09 09:02:03 · token_expired')
    expect(wrapper.text()).toContain('42%')
    wrapper.unmount()
  })

  it('falls back to the failure detail without an error code and hides the line without a failure', async () => {
    const wrapper = mountPanel({ last_model_failure: { status: 'down', observed_at: '2026-09-09T01:02:03Z', check_kind: 'model', error_code: null, detail: '连接被拒绝' } })
    expect(wrapper.text()).toContain('2026-09-09 09:02:03 · 连接被拒绝')
    await wrapper.setProps({ backend: backend({ last_model_failure: null }) as never })
    expect(wrapper.text()).not.toContain('最近失败')
    wrapper.unmount()
  })

  // 很久没有新的观测时不能一直显示「正常」。
  it('turns to unknown once the observations are too old while the page stays open', async () => {
    const healthy = { status: 'healthy', observed_at: minutesAgo(1), check_kind: 'model', reply_verified: true }
    const wrapper = mountPanel({ model_health: healthy })
    const texts = () => wrapper.findAllComponents(HealthTag).map((tag: { text: () => string }) => tag.text())
    expect(texts()).toEqual(['正常', '正常'])
    await vi.advanceTimersByTimeAsync(20 * 60_000)
    expect(texts()).toEqual(['正常', '未知'])
    await vi.advanceTimersByTimeAsync(110 * 60_000)
    expect(texts()).toEqual(['未知', '未知'])
    wrapper.unmount()
    // 收起后不能留着定时器一直跑。
    expect(vi.getTimerCount()).toBe(0)
  })

  it.each([
    ['healthy', '正常', 'success'], ['down', '离线', 'danger'], ['auth_fail', '认证失败', 'warning'],
    ['timeout', '超时', 'warning'], ['unknown', '未知', 'info'], ['brand_new', '未知', 'info'], [null, '未知', 'info'],
  ])('renders the %s status as %s', (status, text, color) => {
    const wrapper = mount(HealthTag, { props: { status }, global: { plugins: [ElementPlus, i18n] } })
    expect(wrapper.text()).toBe(text)
    expect(wrapper.find(`.el-tag--${color}`).exists()).toBe(true)
    wrapper.unmount()
  })

  it('shows the health of every backend when a runtime row is expanded', async () => {
    setActivePinia(createPinia())
    useAuthStore().user = { id: 'me', login_name: 'test', display_name: 'Test', role: 'member', locale: 'zh', email: null, avatar_url: null, source: 'sync', team_id: null }
    vi.mocked(runtimeNodes.list).mockResolvedValue([{
      id: 'node1', name: 'demo-node', hostname: 'host1', username: 'ai', platform: 'linux', architecture: 'arm64', environment: 'host', workspace_root: '/work',
      online: true, is_active: true, draining: false, team_id: null, team_name: null, visibility: 'all', owner_id: null, owner_name: null, can_manage: false, root_edit_supported: true,
      capabilities: { claude: { installed: true, login: 'ready' }, codex: { installed: true, login: 'ready' } },
      backends: [backend(), backend({
        id: 'r2', name: 'demo-node codex', model_provider: 'codex', last_model_failure: null,
        driver_health: { status: 'down', observed_at: minutesAgo(1), check_kind: 'driver' },
        model_health: { status: 'timeout', observed_at: minutesAgo(1), check_kind: 'model' },
      })],
    }] as never)
    const wrapper = mount(RuntimeNodesView, { global: { plugins: [ElementPlus, i18n] } })
    await flushPromises()
    await wrapper.get('.el-table__expand-icon').trigger('click')
    await flushPromises()
    const rows = wrapper.findAll('.backend-detail').map(r => r.findAllComponents(HealthTag).map((tag: { text: () => string }) => tag.text()))
    expect(rows).toEqual([['正常', '认证失败'], ['离线', '超时']])
    expect(wrapper.findAll('.backend-detail')[0].text()).toContain('token_expired')
    wrapper.unmount()
  })
})
