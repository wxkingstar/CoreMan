import type { VueWrapper } from '@vue/test-utils'
import { flushPromises } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { afterEach, beforeEach, describe, expect, it } from 'vitest'
import RelayLiveStatus from '@/components/RelayLiveStatus.vue'
import RuntimeBotsDialog from '@/components/RuntimeBotsDialog.vue'
import RuntimeProviderPanel from '@/components/RuntimeProviderPanel.vue'
import { i18n } from '@/i18n'
import { useAuthStore } from '@/stores/auth'
import RuntimeNodesView from '@/views/RuntimeNodesView.vue'
import { deferred, httpFailure, recordHttp } from './httpRecorder'
import { all, button, cleanPage, click, notices, open, q } from './pageDom'

const t = i18n.global.t
let wrapper: VueWrapper | undefined
afterEach(() => { wrapper?.unmount(); wrapper = undefined; cleanPage() })

const usage = (name: string, extra: object = {}) => ({
  bot_id: `id-${name}`, bot_key: name, name, avatar_url: null, kind: 'standard', enabled: true, model: 'claude-demo',
  relay_id: 'r1', runtime_name: 'node-1', model_provider: 'claude', messages: 3,
  input_tokens: 100, output_tokens: 20, cache_read_tokens: 3, cache_creation_tokens: null, cost_usd: null,
  tokens_measured: 3, cost_measured: 0, ...extra,
})
const usageLine = (relays: string[], days: number) =>
  `GET /api/admin/relay-servers/bot-usage?${relays.map(id => `relay_id=${id}&`).join('')}days=${days}`

describe('usage of the employees bound to a runtime', () => {
  const show = async (relayIds: string[]) => { wrapper = await open(RuntimeBotsDialog, { visible: true, relayIds, title: 'demo' }) }
  const heads = () => all('.runtime-bots-dialog thead th').map(th => th.textContent!.trim())
  const bots = () => all('.runtime-bots-dialog .el-table__body .bot-cell a').map(a => a.textContent!.trim())
  const days = (index: number) => click(all<HTMLInputElement>('.runtime-bots-dialog .el-radio-button__original-radio')[index])

  it('shows the reason instead of an empty list when the usage cannot be loaded', async () => {
    recordHttp(() => { throw httpFailure(503, '服务暂不可用') })
    await show(['r1'])
    expect(q('.runtime-bots-dialog .el-alert')!.textContent).toContain('服务暂不可用')
    expect(q('.runtime-bots-dialog')!.textContent).not.toContain(t('runtimeBots.empty'))
    // 换个天数能取到，原因就收起来。
    recordHttp(() => ({ items: [usage('demo-bot')] }))
    await days(2)
    expect(q('.runtime-bots-dialog .el-alert')).toBeNull()
    expect(bots()).toEqual(['demo-bot'])
  })

  it('names the runtime of each employee and adds everything up', async () => {
    const sent = recordHttp(() => ({ items: [usage('first'), usage('second', { relay_id: 'r2', runtime_name: 'node-2', messages: 4, input_tokens: 200, output_tokens: null })] }))
    await show(['r1', 'r2'])
    expect(sent.map(r => r.line)).toEqual([usageLine(['r1', 'r2'], 7)])
    expect(heads()).toContain(t('runtimeBots.runtime'))
    expect(q('.runtime-bots-dialog .el-table__body')!.textContent).toContain('node-2')
    // 消息、输入、输出、缓存读、缓存写、合计。
    const sum = all('.runtime-bots-dialog .el-table__footer td').map(td => td.textContent!.trim())
    expect(sum[0]).toBe(t('runtimeBots.sum'))
    expect(sum.slice(-6)).toEqual(['7', '300', '20', '6', '0', '326'])
    expect(sum).toHaveLength(heads().length)
  })

  it('leaves the runtime out when there is only one', async () => {
    recordHttp(() => ({ items: [usage('first'), usage('second')] }))
    await show(['r1'])
    expect(heads()).not.toContain(t('runtimeBots.runtime'))
    const sum = all('.runtime-bots-dialog .el-table__footer td').map(td => td.textContent!.trim())
    expect(sum.slice(-6)).toEqual(['6', '200', '40', '6', '0', '246'])
    expect(sum).toHaveLength(heads().length)
  })

  it.each(['answers', 'fails'])('ignores the earlier period when it %s after the newly chosen one', async (outcome) => {
    const week = deferred<unknown>()
    recordHttp(r => r.line.endsWith('days=7') ? week.promise : { items: [usage('month')] })
    await show(['r1'])
    await days(2)
    expect(bots()).toEqual(['month'])
    if (outcome === 'answers') week.resolve({ items: [usage('week')] })
    else week.reject(httpFailure(503, '服务暂不可用'))
    await flushPromises()
    expect(bots()).toEqual(['month'])
    expect(q('.runtime-bots-dialog .el-alert')).toBeNull()
  })
})

describe('accounts grouped by AI', () => {
  const later = () => new Date(Date.now() + 3600_000).toISOString()
  const quota = (weekly: number, minutesAgo: number, exhausted_until: string | null = null) => ({
    rate_limit_5h_used_pct: null, rate_limit_5h_resets_at: null, rate_limit_7d_used_pct: weekly, rate_limit_7d_resets_at: null,
    rate_limit_probed_at: new Date(Date.now() - minutesAgo * 60_000).toISOString(), exhausted_until,
  })
  const seat = (id: string, account: string, active: boolean, extra: object = {}) => ({ id, label: id, account, login: 'ready', active, quota: null, ...extra })
  const node = (n: number, bot_count: number, seats: object[] | undefined, extra: { cap?: object; backend?: object; node?: object } = {}) => ({
    id: `n${n}`, name: `node-${n}`, is_active: true, online: true,
    capabilities: { claude: { installed: true, login: 'ready', seats, ...extra.cap } },
    backends: [{ id: `r${n}`, model_provider: 'claude', bot_count, ...extra.backend }], ...extra.node,
  })
  const show = async (nodes: object[]) => { wrapper = await open(RuntimeProviderPanel, { nodes }) }
  const stat = (label: string) => all('.provider-detail .stat').find(s => s.querySelector('span')!.textContent === t(`runtimeProviders.${label}`))!.querySelector('strong')!.textContent!.trim()
  const row = (account: string) => all('.account-table .el-table__body tr').find(r => r.querySelector('.account')!.textContent!.trim() === account)!
  const accounts = () => all('.account-table .account').map(a => a.textContent!.trim())

  it('counts an account signed in on two runtimes once and employees only on the seat in use', async () => {
    const sent = recordHttp(() => ({ items: [] }))
    await show([
      node(1, 3, [seat('s1', 'Shared@example.com', true, { quota: quota(20, 30) }), seat('s2', 'spare@example.com', false, { quota: quota(100, 5, later()) })]),
      node(2, 2, [seat('s3', 'shared@example.com', true, { quota: quota(40, 5) }), seat('s4', 'gone@example.com', false, { login: 'required' })]),
    ])
    expect(accounts()).toEqual(['Shared@example.com', 'spare@example.com'])
    expect(q('[data-test="provider-card-claude"] .card-count strong')!.textContent).toBe('2')
    expect([stat('healthyAccounts'), stat('nodes'), stat('bots')]).toEqual(['2', '2', '5'])
    expect(q('.provider-detail .stat small')!.textContent).toBe(t('runtimeProviders.inUseStandby', { a: 1, b: 1 }))
    // 两处看到的额度取较新的那次：40%，不是 20%。
    expect(row('Shared@example.com').textContent).toContain('40%')
    expect(row('Shared@example.com').textContent).toContain('node-1')
    expect(row('Shared@example.com').textContent).toContain('node-2')
    expect(stat('avg7d')).toBe('70%')
    // 登录失效的不列出来，但要说少了几个。
    expect(q('.hidden-note')!.textContent!.trim()).toBe(t('runtimeProviders.hidden', { n: 1 }))
    // 点员工数看的是两台节点上的全部员工。
    await click(q('[data-test="provider-bots-total"]'))
    expect(sent.map(r => r.line)).toEqual([usageLine(['r1', 'r2'], 7)])
  })

  it('reads the quota of the seat in use from the runtime and nothing for a spare without its own', async () => {
    await show([
      node(1, 1, [seat('s1', 'main@example.com', true), seat('s2', '', false, { label: 'spare seat' })], { backend: quota(60, 5) }),
      // 同一账号在这台上只是备用：仍算在用；用完的时间以较晚的那次为准。
      node(2, 0, [seat('s3', 'main@example.com', false, { quota: quota(50, 30, later()) })]),
      node(3, 0, [seat('s4', 'main@example.com', false, { quota: quota(50, 30, new Date(Date.now() - 3600_000).toISOString()) })]),
    ])
    expect(accounts()).toEqual(['main@example.com', 'spare seat'])
    expect(q('.provider-detail .stat small')!.textContent).toBe(t('runtimeProviders.inUseStandby', { a: 1, b: 1 }))
    expect(row('main@example.com').textContent).toContain('60%')
    expect(row('spare seat').textContent).not.toContain('60%')
    expect(stat('tight')).toBe('1')
  })

  it('marks the accounts that are used up or nearly so', async () => {
    const past = new Date(Date.now() - 3600_000).toISOString()
    await show([node(1, 0, [
      seat('s1', 'fresh@example.com', true, { quota: quota(79, 5) }),
      seat('s2', 'nearly@example.com', false, { quota: quota(80, 5) }),
      seat('s3', 'short-window@example.com', false, { quota: { ...quota(10, 5), rate_limit_5h_used_pct: 90 } }),
      seat('s4', 'used-up@example.com', false, { quota: quota(10, 5, later()) }),
      seat('s5', 'recovered@example.com', false, { quota: quota(10, 5, past) }),
    ])])
    expect(stat('tight')).toBe('3')
    // 标签里只有这一句以「已用完」开头；恢复时间已过的不再标。
    const mark = t('runtimeProviders.exhausted', { time: '' }).split('，')[0]
    expect(accounts().filter(a => row(a).textContent!.includes(mark))).toEqual(['used-up@example.com'])
  })

  it('hides accounts that cannot work right now', async () => {
    const refused = { backend: { health_status: 'auth_fail' } }
    await show([
      node(1, 1, [seat('s1', 'good@example.com', true)]),
      node(2, 1, [seat('s2', 'offline@example.com', true)], { node: { online: false } }),
      node(3, 1, [seat('s3', 'disabled@example.com', true)], { node: { is_active: false } }),
      // 推理检查被拒只说明正在用的那个账号有问题，备用席位照常列出。
      node(4, 1, [seat('s4', 'refused@example.com', true), seat('s5', 'spare@example.com', false)], refused),
      node(5, 1, undefined, { cap: { account: 'old-offline@example.com' }, node: { online: false } }),
      node(6, 1, undefined, { cap: { account: 'signed-out@example.com', login: 'required' } }),
      node(7, 1, undefined, { cap: { account: 'old-refused@example.com' }, ...refused }),
      node(8, 1, undefined, { cap: { account: 'Good@example.com' } }),
    ])
    expect(accounts()).toEqual(['good@example.com', 'spare@example.com'])
    expect(stat('bots')).toBe('2')
    expect(q('.hidden-note')!.textContent!.trim()).toBe(t('runtimeProviders.hidden', { n: 6 }))
  })
})

describe('checking a runtime by hand', () => {
  beforeEach(() => { setActivePinia(createPinia()) })

  it.each([
    ['quotaProbe', 'probe-rate-limits'],
    ['healthCheck', 'health-check'],
  ])('queues the check behind the %s button', async (label, operation) => {
    const sent = recordHttp(() => ({ active_tasks: [] }))
    wrapper = await open(RelayLiveStatus, { relayId: 'r1', name: 'demo' })
    await click(button(t('relayAgent.liveStatus')))
    await click(button(t(`relayAgent.${label}`)))
    expect(sent.pop()).toMatchObject({ line: 'POST /api/admin/relay-servers/r1/agent-probe', body: { operation } })
    expect(notices()).toEqual([`success: ${t('relayAgent.probeQueued')}`])
  })

  it('reports a check that could not be queued and can be asked again', async () => {
    const sent = recordHttp((r) => {
      if (r.line.startsWith('POST')) throw httpFailure(409, '节点不在线')
      return { active_tasks: [] }
    })
    wrapper = await open(RelayLiveStatus, { relayId: 'r1', name: 'demo' })
    await click(button(t('relayAgent.liveStatus')))
    await click(button(t('relayAgent.healthCheck')))
    expect(notices()).toEqual(['error: 节点不在线'])
    await click(button(t('relayAgent.healthCheck')))
    expect(sent.filter(r => r.line.startsWith('POST'))).toHaveLength(2)
  })

  const LIST = 'GET /api/admin/runtime-nodes', PROBE = 'POST /api/admin/relay-servers/r1/probe'
  async function openNode(probe: () => unknown) {
    let detail = '探测前的状态'
    const sent = recordHttp((r) => {
      if (r.line === PROBE) { probe(); detail = '探测后的状态'; return null }
      if (r.line !== LIST) return []
      return [{
        id: 'n1', name: 'node-1', hostname: 'demo', username: 'demo', platform: 'linux', architecture: 'arm64', environment: 'host',
        workspace_root: '/work', online: true, is_active: true, draining: false, team_id: null, visibility: 'all', can_manage: true, version: '1',
        capabilities: { claude: { installed: true, version: '1', login: 'ready' }, codex: { installed: true, version: '1', login: 'ready' } },
        backends: [{ id: 'r0', name: 'node-1 / codex', model_provider: 'codex', bot_count: 0, effective_models: [], health_status: 'healthy', health_detail: '' }, { id: 'r1', name: 'node-1 / claude', model_provider: 'claude', bot_count: 0, effective_models: [], health_status: 'healthy', health_detail: detail }],
      }]
    })
    useAuthStore().user = { id: 'me', login_name: 'demo', display_name: 'Demo', role: 'platform_admin', locale: 'zh', email: null, avatar_url: null, source: 'sync', team_id: null }
    wrapper = await open(RuntimeNodesView)
    await click(q('.el-table__expand-icon'))
    expect(document.body.textContent).toContain('探测前的状态')
    return sent
  }

  it('probes the backend from the expanded row and shows its new state', async () => {
    const sent = await openNode(() => null)
    const before = sent.length
    await click(button(t('relays.probe'), 1))
    expect(sent.slice(before).map(r => r.line)).toEqual([PROBE, LIST])
    expect(document.body.textContent).toContain('探测后的状态')
  })

  it('says why the probe failed', async () => {
    await openNode(() => { throw httpFailure(409, '节点不在线') })
    await click(button(t('relays.probe'), 1))
    expect(notices()).toEqual(['error: 节点不在线'])
  })
})
