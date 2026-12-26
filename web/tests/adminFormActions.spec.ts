import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { createPinia, setActivePinia } from 'pinia'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

vi.mock('@/api/admin', () => ({
  platformApps: { list: vi.fn(), runs: vi.fn().mockResolvedValue([]), update: vi.fn() },
  syncRuns: { get: vi.fn() },
  relays: { list: vi.fn(), models: vi.fn() },
  bots: { get: vi.fn() },
}))
vi.mock('@/api/workspace', () => ({ workspace: {
  preview: vi.fn().mockResolvedValue({ directory: '/srv/demo', exists: false, empty: true, owned: false, marked: false, source_online: true, shared: false, memory_snapshot_at: null }),
  get: vi.fn().mockResolvedValue({ state: 'ready' }),
} }))
vi.mock('@/api/myAssistant', () => ({ myAssistant: { exportArchive: vi.fn(), importArchive: vi.fn() } }))
vi.mock('@/api/runtimeNodes', () => ({ runtimeSeats: {} }))

import { platformApps, relays } from '@/api/admin'
import { myAssistant } from '@/api/myAssistant'
import AssistantTransfer from '@/components/assistant/AssistantTransfer.vue'
import RuntimeSeatsDialog from '@/components/RuntimeSeatsDialog.vue'
import SkillEnvEditor from '@/components/SkillEnvEditor.vue'
import { i18n } from '@/i18n'
import { useSeatFeedback } from '@/stores/seatFeedback'
import type { EnvEntry } from '@/utils/dotenv'
import PlatformAppsView from '@/views/PlatformAppsView.vue'
import SwitchRelayDialog from '@/views/SwitchRelayDialog.vue'

const plugins = [ElementPlus, i18n]

beforeEach(() => setActivePinia(createPinia()))
afterEach(() => {
  vi.useRealTimers()
  vi.restoreAllMocks()
  document.body.innerHTML = ''
})

describe('platform app switch', () => {
  // 启停是把整份配置重新提交一次，后端收到空的回调密钥就会清掉：每一项都要原样带回去。
  it.each([true, false])('submits every other field unchanged (enabled: %s)', async (enabled) => {
    const config = {
      platform: 'wecom', name: '通讯录', capabilities: ['contact_sync', 'login'], corp_id: 'corp-demo', app_id: '1000002',
      secret: 'su••••ue', callback_token: 'to••••en', callback_aes_key: 'ae••••ey', extra: { region: 'demo' }, enabled,
    }
    const app = { ...config, id: 'p1', version: 3, created_at: '', updated_at: '' }
    vi.mocked(platformApps.list).mockResolvedValue({ items: [app], total: 1, page: 1, per_page: 50 } as never)
    vi.mocked(platformApps.update).mockResolvedValue({ ...app, enabled: !enabled, version: 4 } as never)
    const wrapper = mount(PlatformAppsView, { global: { plugins } })
    await flushPromises()
    await wrapper.get('[data-test="toggle-p1"]').trigger('click')
    await flushPromises()
    expect(platformApps.update).toHaveBeenLastCalledWith('p1', { ...config, enabled: !enabled }, 3)
    wrapper.unmount()
  })
})

describe('switching the runtime', () => {
  const MODELS = {
    claude: 'claude-opus-5-6', codex: 'codex/gpt-5.5', opencode: 'opencode/glm-5', antigravity: 'antigravity/gemini-4-neon',
  }
  type Provider = keyof typeof MODELS
  const relay = (id: string, provider: Provider) => ({
    id, name: id, runtime_node_id: id, runtime_name: id, relay_url: 'http://192.0.2.1:1', model_provider: provider,
    default_model: MODELS[provider], effective_models: [MODELS[provider]], team_id: null, team_name: null, is_active: true,
    unavailable_reason: null, health_status: 'healthy', health_checked_at: null, health_detail: null,
    rate_limit_5h_used_pct: null, rate_limit_7d_used_pct: null, version: 1,
  })
  const pairs = Object.keys(MODELS).flatMap((from) => Object.keys(MODELS).map((to) => [from, to] as [Provider, Provider]))

  it.each(pairs)('warns only when the backend changes: %s to %s', async (from, to) => {
    vi.mocked(relays.list).mockResolvedValue({ items: [relay('r1', from), relay('r2', to)], total: 2, page: 1, per_page: 200 } as never)
    vi.mocked(relays.models).mockImplementation(async (id: string) => {
      const provider = id === 'r2' ? to : from
      return { provider, mode: 'inherit', models: [MODELS[provider]], default: MODELS[provider] } as never
    })
    const bot = { id: 'b1', version: 1, relay_server_id: 'r1', model: MODELS[from], backend: from, working_dir: '/srv/demo' }
    const wrapper = mount(SwitchRelayDialog, { props: { bot: bot as never, visible: true }, global: { plugins }, attachTo: document.body })
    await flushPromises()
    document.querySelector<HTMLElement>('[data-test="pick-r2"]')!.click()
    await flushPromises()
    expect(document.querySelector('.backend-change') !== null).toBe(from !== to)
    wrapper.unmount()
  })
})

describe('environment variables filled in row by row', () => {
  const read = (rows: EnvEntry[]) => {
    const wrapper = mount(SkillEnvEditor, { props: { modelValue: rows }, global: { plugins } })
    return { wrapper, read: (wrapper.vm as unknown as { read: () => EnvEntry[] }).read }
  }
  const row = (key: string) => ({ key, value: 'demo' })

  it.each([
    ['a lowercase name', 'api_key', 'key'],
    ['a name starting with a digit', '1KEY', 'key'],
    ['a name starting with an underscore', '_KEY', 'key'],
    ['a name with a hyphen', 'API-KEY', 'key'],
    ['an empty name', '', 'key'],
    ['a name of 65 characters', 'A'.repeat(65), 'key'],
    ['a repeated name', 'API_KEY', 'duplicate'],
  ])('stops at %s and names the line', async (_case, name, kind) => {
    const editor = read([row('API_KEY'), row('API_URL'), row(name)])
    const message = i18n.global.t(`skillEditor.envError.${kind}`, { line: 3 })
    expect(message).toContain('3')
    expect(() => editor.read()).toThrow(message)
    await flushPromises()
    expect(editor.wrapper.get('[role="alert"]').text()).toContain(message)
  })

  it('returns valid rows as they are', () => {
    const rows = [row('A'), row('API_KEY_2'), row('A'.repeat(64))]
    expect(read(rows).read()).toEqual(rows)
  })
})

describe('exporting the assistant', () => {
  it('saves the archive as a file and releases it only after the download has started', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
    const archive = new Blob(['zip'])
    vi.mocked(myAssistant.exportArchive).mockResolvedValue(archive)
    const create = vi.fn().mockReturnValue('blob:demo'), revoke = vi.fn()
    // jsdom 没有这两个函数。
    Object.assign(URL, { createObjectURL: create, revokeObjectURL: revoke })
    const saved: string[][] = []
    vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(function (this: HTMLAnchorElement) {
      saved.push([this.href, this.download])
    })
    const wrapper = mount(AssistantTransfer, { global: { plugins } })
    await wrapper.get('[data-test="export"]').trigger('click')
    await flushPromises()
    // 两个 Blob 按值比总是相等，要比是不是同一个。
    expect(create.mock.calls[0]![0]).toBe(archive)
    expect(saved).toEqual([['blob:demo', 'assistant-export.zip']])
    await vi.advanceTimersByTimeAsync(500)
    expect(revoke).not.toHaveBeenCalled()
    await vi.advanceTimersByTimeAsync(2000)
    expect(revoke).toHaveBeenCalledWith('blob:demo')
    wrapper.unmount()
  })
})

describe('a seat the node has not reported yet', () => {
  const START = Date.parse('2026-12-26T00:00:00Z')
  const added = { id: 'spare', label: '备用', account: '' }
  const seat = (id: string, label: string, login: string) => ({ id, label, account: `${id}@example.com`, login, active: id === 'default' })

  async function dialogAfter(seconds: number, reported: unknown[] = [], nodeId = 'n1') {
    vi.useFakeTimers({ toFake: ['Date'], now: START })
    useSeatFeedback().remember('n1', 'codex', added, true)
    vi.setSystemTime(START + seconds * 1000)
    const node = {
      id: nodeId, name: 'demo', backends: [],
      capabilities: { codex: { installed: true, login: 'ready', seat_switch_v1: true, seats: [seat('default', '主用', 'ready'), ...reported] } },
    }
    const wrapper = mount(RuntimeSeatsDialog, { props: { node: node as never, visible: true }, global: { plugins }, attachTo: document.body })
    await flushPromises()
    const rows = [...document.querySelectorAll('.el-table__body tr')].map((el) => ({ text: el.textContent!, recent: el.classList.contains('recent-seat') }))
    wrapper.unmount()
    return rows
  }

  it('stays listed for two minutes, then disappears', async () => {
    const early = await dialogAfter(119)
    expect(early).toHaveLength(2)
    expect(early[1]).toMatchObject({ text: expect.stringContaining('备用'), recent: true })
    setActivePinia(createPinia())
    document.body.innerHTML = ''
    const late = await dialogAfter(120)
    expect(late).toHaveLength(1)
    expect(late[0].text).toContain('主用')
  })

  it('gives way to the seat once the node reports it as ready', async () => {
    const rows = await dialogAfter(5, [seat('spare', '备用', 'ready')])
    expect(rows).toHaveLength(2)
    expect(rows[1]).toMatchObject({ text: expect.stringContaining('spare@example.com'), recent: false })
  })

  it('is shown once while the node still reports it as signed out', async () => {
    const rows = await dialogAfter(5, [seat('spare', '备用', 'required')])
    expect(rows).toHaveLength(2)
    expect(rows[1]).toMatchObject({ text: expect.stringContaining('spare@example.com'), recent: true })
  })

  it('is not listed on another node', async () => {
    expect(await dialogAfter(5, [], 'n2')).toHaveLength(1)
  })

  it('is dropped from memory when another seat is added later', () => {
    vi.useFakeTimers({ toFake: ['Date'], now: START })
    const feedback = useSeatFeedback()
    feedback.remember('n1', 'codex', added, true)
    vi.setSystemTime(START + 119_000)
    feedback.remember('n1', 'codex', { ...added, id: 'second' }, true)
    expect(feedback.notices.map((n) => n.id)).toEqual(['spare', 'second'])
    vi.setSystemTime(START + 120_000)
    feedback.remember('n1', 'codex', { ...added, id: 'third' }, true)
    expect(feedback.notices.map((n) => n.id)).toEqual(['second', 'third'])
  })
})
