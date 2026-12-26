import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus, { ElMessage, ElMessageBox } from 'element-plus'
import { createPinia, setActivePinia } from 'pinia'
import { createMemoryHistory, createRouter } from 'vue-router'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

vi.mock('@/api/runtimeNodes', () => ({
  runtimeNodes: { list: vi.fn(), patch: vi.fn(), remove: vi.fn(), createLink: vi.fn(), evacuate: vi.fn(), refreshLogin: vi.fn() },
  runtimeSeats: { resume: vi.fn() },
  runtimeRebalance: { plan: vi.fn(), apply: vi.fn() },
  runtimeBotUsage: vi.fn(),
}))
vi.mock('@/api/admin', () => ({ relays: { probe: vi.fn() }, teams: { list: vi.fn(async () => []) }, catalog: { list: vi.fn(async () => []) } }))

import { runtimeBotUsage, runtimeNodes, runtimeRebalance, runtimeSeats } from '@/api/runtimeNodes'
import { i18n } from '@/i18n'
import { useAuthStore } from '@/stores/auth'
import RuntimeNodesView from '@/views/RuntimeNodesView.vue'

const t = i18n.global.t
const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/', component: { template: '<div />' } }, { path: '/auto-switch', component: { template: '<div />' } }, { path: '/bots/:id', name: 'bot-detail', component: { template: '<div />' } }] })

const node = (id: string, extra: object = {}) => ({
  id, name: `demo-${id}`, hostname: 'host1', username: 'ai', ip: null, platform: 'linux', architecture: 'arm64', environment: 'host', workspace_root: '/work',
  version: '1.0.0', online: true, is_active: true, draining: false, heartbeat_at: null, service_status: 'systemd', team_id: null, team_name: null,
  max_concurrent: 10, active_calls: 1, git_hosts: [], proxy: null, visibility: 'all', owner_id: null, owner_name: null, can_manage: true, root_edit_supported: true, capabilities: {}, backends: [], ...extra,
})
const backend = (id: string, provider: string, bots: number) => ({ id, name: id, model_provider: provider, bot_count: bots, effective_models: [], health_status: 'healthy' })
/** 接口之后每次都返回这些节点（每次新对象：页面会把结果合并进已有的行）。 */
const serve = (...rows: object[]) => vi.mocked(runtimeNodes.list).mockImplementation(async () => structuredClone(rows) as never)

/** 弹框、下拉菜单都渲染到 body 下，只认看得见的。 */
const visible = (el: Element) => { for (let e: Element | null = el; e; e = e.parentElement) if ((e as HTMLElement).style.display === 'none') return false; return true }
const all = <T extends HTMLElement = HTMLElement>(selector: string) => Array.from(document.querySelectorAll<T>(selector)).filter(visible)
const q = <T extends HTMLElement = HTMLElement>(selector: string) => all<T>(selector)[0] ?? null
async function press(target: string | HTMLElement | null) {
  const el = typeof target === 'string' ? q(target) : target
  if (!el) throw new Error(`没找到 ${String(target)}`)
  el.click(); await flushPromises()
}
const row = (name: string) => all('.node-table .el-table__body tr.el-table__row').find(r => r.textContent!.includes(name)) ?? null
const names = () => all('.node-table .el-table__body tr.el-table__row').map(r => r.querySelector('strong')!.textContent)
/** 点开某一行的「更多」再点其中一项：每行的菜单一直挂在 body 上，按 aria-controls 找到这一行的那个。 */
async function menu(name: string, item: string) {
  const more = row(name)!.querySelector<HTMLElement>('[data-test="runtime-more"]')!
  await press(more)
  await press(document.getElementById(more.getAttribute('aria-controls')!)!.querySelector<HTMLElement>(`[data-test="${item}"]`))
}
async function type(selector: string, value: string) {
  const input = q<HTMLInputElement>(selector)!
  input.value = value
  input.dispatchEvent(new Event('input')); await flushPromises()
}

/** 页面弹出的消息，按先后记成 [类型, 文字]。 */
let toasts: [string, unknown][]
let leave = () => {}
async function open(role = 'platform_admin', stubs = {}) {
  useAuthStore().user = { id: 'me', login_name: 'test', display_name: 'Test', role, locale: 'zh', email: null, avatar_url: null, source: 'sync', team_id: null }
  const wrapper = mount(RuntimeNodesView, { global: { plugins: [ElementPlus, i18n, router], stubs }, attachTo: document.body })
  leave = () => { wrapper.unmount(); leave = () => {} }
  await flushPromises()
  return wrapper
}

beforeEach(() => {
  document.body.innerHTML = ''
  setActivePinia(createPinia())
  vi.resetAllMocks()
  toasts = []
  for (const kind of ['success', 'info', 'warning', 'error'] as const) {
    vi.spyOn(ElMessage, kind).mockImplementation((text) => { toasts.push([kind, text]); return { close: () => {} } })
  }
  vi.spyOn(ElMessageBox, 'confirm').mockResolvedValue('confirm' as never)
  serve(node('a'), node('b'))
})
afterEach(() => { leave(); vi.useRealTimers(); vi.restoreAllMocks() })

describe('who sees which entry', () => {
  it('gives a member the actions of their own runtime only', async () => {
    serve(node('own'), node('other', { can_manage: false }))
    await open('member')
    expect(names()).toEqual(['demo-other', 'demo-own'])
    expect(row('demo-own')!.querySelector('[data-test="runtime-more"]')).not.toBeNull()
    expect(row('demo-other')!.querySelector('[data-test="runtime-more"]')).toBeNull()
  })

  it.each([['platform_admin', true], ['ai_committee', true], ['team_lead', false], ['member', false]])('offers the redistribution to %s: %s', async (role, offered) => {
    await open(role)
    expect(q('[data-test="rebalance-runtimes"]') !== null).toBe(offered)
  })
})

describe('list search', () => {
  it('narrows the list by name, host, user, address or directory, ignoring case', async () => {
    serve(node('a', { hostname: 'Build-Host', username: 'deploy', ip: '192.0.2.10', workspace_root: '/srv/alpha' }), node('b', { hostname: 'office', username: 'ai', ip: '192.0.2.20', workspace_root: '/srv/beta' }))
    await open()
    for (const [word, found] of [['build-host', 'demo-a'], ['DEMO-B', 'demo-b'], ['deploy', 'demo-a'], ['192.0.2.20', 'demo-b'], ['/srv/BETA', 'demo-b']] as const) {
      await type('.toolbar input', word)
      expect(names()).toEqual([found])
    }
    await type('.toolbar input', 'nothing-like-this')
    expect(names()).toEqual([])
    await type('.toolbar input', '')
    expect(names()).toEqual(['demo-a', 'demo-b'])
  })
})

describe('employees behind a count', () => {
  beforeEach(() => { vi.mocked(runtimeBotUsage).mockResolvedValue({ days: 7, since: '', items: [] }) })
  const asked = () => vi.mocked(runtimeBotUsage).mock.calls.map(([ids]) => [...ids].sort())
  const lastAsked = () => asked()[asked().length - 1]
  const usageDialog = () => q('[data-test="runtime-bots-dialog"]')
  /** 弹框等关闭动画放完才告诉页面「已关闭」，这里不能把动画换成占位组件。 */
  const openWithAnimations = () => open('platform_admin', { transition: false })
  async function closeUsage() {
    await press(usageDialog()!.querySelector<HTMLElement>('.el-dialog__headerbtn'))
    await vi.waitFor(() => expect(document.querySelector('[data-test="runtime-bots-dialog"]')).toBeNull(), { timeout: 10_000 })
  }

  it('asks for the clicked AI of the clicked runtime', async () => {
    serve(node('a', { backends: [backend('relay-1', 'claude', 3), backend('relay-2', 'codex', 5)] }), node('b', { backends: [backend('relay-3', 'claude', 7)] }))
    await openWithAnimations()
    expect(usageDialog()).toBeNull()
    for (const icon of all('.node-table .el-table__expand-icon')) await press(icon)
    const counts = all('[data-test="runtime-bot-count"]')
    expect(counts.map(c => c.textContent!.trim())).toEqual(['3', '5', '7'])
    await press(counts[1]!)
    expect(asked()).toEqual([['relay-2']])
    expect(usageDialog()!.textContent).toContain('demo-a · Codex / GPT')
    // 关掉再看另一台：换成那一台的。
    await closeUsage()
    await press(counts[2]!)
    expect(asked()).toEqual([['relay-2'], ['relay-3']])
    expect(usageDialog()!.textContent).toContain('demo-b · Claude Code')
  })

  it('asks for every runtime the account is serving on when viewed by AI', async () => {
    const signedIn = (account: string, extra: object = {}) => ({ claude: { installed: true, login: 'ready', account, ...extra } })
    serve(
      node('a', { capabilities: signedIn('shared@example.com'), backends: [backend('relay-1', 'claude', 3)] }),
      node('b', { capabilities: signedIn('Shared@example.com'), backends: [backend('relay-2', 'claude', 4)] }),
      // 备用席位也登录了同一个账号，但那台的员工用的是当前席位的账号。
      node('c', { capabilities: signedIn('solo@example.com', { seats: [
        { id: 's1', label: '', account: 'solo@example.com', login: 'ready', active: true }, { id: 's2', label: '', account: 'shared@example.com', login: 'ready', active: false },
      ] }), backends: [backend('relay-3', 'claude', 2)] }),
      node('d', { capabilities: signedIn('idle@example.com'), backends: [backend('relay-4', 'claude', 0)] }),
    )
    await openWithAnimations()
    await press(all('.el-tabs__item').find(tab => tab.textContent!.trim() === t('runtimeProviders.tab'))!)
    const account = (email: string) => all('.account-table .el-table__body tr').find(r => r.textContent!.includes(email))!.querySelector<HTMLElement>('[data-test="provider-account-bots"]')
    expect(account('shared@example.com')!.textContent!.trim()).toBe('7')
    expect(account('idle@example.com')).toBeNull()
    await press(account('shared@example.com'))
    expect(lastAsked()).toEqual(['relay-1', 'relay-2'])
    expect(usageDialog()!.textContent).toContain('shared@example.com')
    await closeUsage()
    await press('[data-test="provider-bots-total"]')
    expect(lastAsked()).toEqual(['relay-1', 'relay-2', 'relay-3'])
    expect(usageDialog()!.textContent).toContain('Claude Code')
  })
})

describe('install command', () => {
  const command = 'curl -fsSL https://coreman.example.com/install/demo-token | sh'
  const installDialog = () => all('.el-dialog').find(d => d.textContent!.includes(t('runtimeNodes.install'))) ?? null
  const shownCommand = () => q<HTMLTextAreaElement>('textarea[data-test="runtime-install-command"]')?.value
  const copyButton = () => all('.el-dialog button').find(b => b.textContent!.trim() === t('runtimeNodes.copyCommand'))!
  const generate = async () => { await press('[data-test="install-runtime"]'); await press('[data-test="create-runtime-link"]') }
  beforeEach(() => { vi.mocked(runtimeNodes.createLink).mockResolvedValue({ id: 'link-1', command, expires_at: '2026-09-14T00:00:00Z' } as never) })
  afterEach(() => { vi.unstubAllGlobals() })

  it('copies the whole command and closes the dialog', async () => {
    const writeText = vi.fn().mockResolvedValue(undefined)
    vi.stubGlobal('navigator', { ...navigator, clipboard: { writeText } })
    await open()
    await generate()
    expect(shownCommand()).toBe(command)
    await press(copyButton())
    expect(writeText.mock.calls).toEqual([[command]])
    expect(toasts).toEqual([['success', t('common.copied')]])
    expect(installDialog()).toBeNull()
  })

  // 拒绝授权，或不是 HTTPS 打开、浏览器根本不给剪贴板。
  it.each([['refused', { writeText: async () => { throw new Error('denied') } }], ['missing', undefined]])('keeps the command on screen for manual copying when the clipboard is %s', async (_case, clipboard) => {
    vi.stubGlobal('navigator', { ...navigator, clipboard })
    await open()
    await generate()
    await press(copyButton())
    expect(toasts).toEqual([['info', t('runtimeNodes.copyManually')]])
    expect(installDialog()).not.toBeNull()
    expect(shownCommand()).toBe(command)
  })

  it('says why no command was generated and lets the person try again', async () => {
    vi.mocked(runtimeNodes.createLink).mockRejectedValueOnce(new Error('安装服务不可用'))
    await open()
    await generate()
    expect(toasts).toEqual([['error', '安装服务不可用']])
    expect(shownCommand()).toBeUndefined()
    const button = q('[data-test="create-runtime-link"]')!
    expect(button.classList.contains('is-loading')).toBe(false)
    await press(button)
    expect(runtimeNodes.createLink).toHaveBeenCalledTimes(2)
    expect(shownCommand()).toBe(command)
  })
})

describe('project root of a runtime', () => {
  const root = () => q<HTMLInputElement>('input[data-test="runtime-root"]')
  const save = () => press('[data-test="save-runtime"]')

  it('refuses a path that is not a plain absolute directory', async () => {
    await open()
    await menu('demo-a', 'edit-runtime')
    for (const path of ['/', 'projects/demo', '/srv/../etc', '/srv/demo/..', '']) {
      toasts = []
      await type('[data-test="runtime-root"]', path)
      await save()
      expect(toasts, path).toEqual([['error', t('runtimeNodes.rootEditHint')]])
      expect(root(), path).not.toBeNull()
    }
    expect(runtimeNodes.patch).not.toHaveBeenCalled()
    // 目录名里带两个点不是往上级走。
    toasts = []
    await type('[data-test="runtime-root"]', ' /srv/v1..2 ')
    await save()
    expect(vi.mocked(runtimeNodes.patch).mock.calls).toEqual([['a', { workspace_root: '/srv/v1..2' }]])
    expect(toasts).toEqual([['info', t('runtimeNodes.rootPending')]])
    expect(root()).toBeNull()
  })

  // 打开编辑框之后，定时刷新带回「上次的修改还没生效」或「节点不支持修改」：这时填好的新目录也不能提交。
  it.each([
    ['another change is still pending', { root_change: { id: 'c1', path: '/srv/first', status: 'pending' } }, 'rootPending'],
    ['the runtime cannot change it', { root_edit_supported: false }, 'rootUpgrade'],
  ])('does not submit a new root once %s', async (_case, change, notice) => {
    vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval'] })
    await open()
    await menu('demo-a', 'edit-runtime')
    expect(root()!.disabled).toBe(false)
    await type('[data-test="runtime-root"]', '/srv/second')
    serve(node('a', change), node('b'))
    vi.advanceTimersByTime(10_000); await flushPromises()
    expect(root()!.disabled).toBe(true)
    expect(root()!.closest('.el-dialog')!.textContent).toContain(t(`runtimeNodes.${notice}`))
    await save()
    expect(runtimeNodes.patch).not.toHaveBeenCalled()
    expect(toasts).toEqual([['error', t('runtimeNodes.rootEditHint')]])
    // 目录没动时，别的改动照常能存。
    await type('[data-test="runtime-root"]', '/work')
    await type('[data-test="runtime-name"]', 'demo-renamed')
    await save()
    expect(vi.mocked(runtimeNodes.patch).mock.calls).toEqual([['a', { name: 'demo-renamed' }]])
  })
})

describe('when the platform refuses', () => {
  it.each([['toggle-runtime', { is_active: false }], ['drain-runtime', { draining: true }]])('%s says why and can be tried again', async (item, body) => {
    vi.mocked(runtimeNodes.patch).mockRejectedValueOnce(new Error('节点正忙'))
    await open()
    await menu('demo-a', item)
    expect(toasts).toEqual([['error', '节点正忙']])
    expect(row('demo-a')!.querySelector('[data-test="runtime-more"]')!.classList.contains('is-loading')).toBe(false)
    await menu('demo-a', item)
    // 提交中的标记整页共用：没清掉时别的节点也点不动。
    await menu('demo-b', item)
    expect(vi.mocked(runtimeNodes.patch).mock.calls).toEqual([['a', body], ['a', body], ['b', body]])
    expect(toasts).toHaveLength(1)
  })

  it('keeps a runtime that could not be deleted and lets the person try again', async () => {
    vi.mocked(runtimeNodes.remove).mockRejectedValueOnce(new Error('仍有切换中的员工'))
    await open()
    await menu('demo-a', 'delete-runtime')
    expect(toasts).toEqual([['error', '仍有切换中的员工']])
    expect(names()).toEqual(['demo-a', 'demo-b'])
    serve(node('b'))
    await menu('demo-a', 'delete-runtime')
    expect(vi.mocked(runtimeNodes.remove).mock.calls).toEqual([['a'], ['a']])
    expect(toasts.slice(1)).toEqual([['success', t('common.deleted')]])
    expect(names()).toEqual(['demo-b'])
  })
})

// 三个弹框改完东西后，列表要马上跟上，而不是等下一次定时刷新；刷新是静默的，不盖住弹框后面的表格。
describe('list after a change made in a dialog', () => {
  const covered = () => all('.table-scroll .el-loading-mask').length > 0
  const fetches = () => vi.mocked(runtimeNodes.list).mock.calls.length
  /** 做一次改动，期间列表接口先不返回：断言重新取了一次、没盖遮罩，返回后表格是新内容。 */
  async function changes(act: () => Promise<void>, next: object) {
    const before = fetches()
    let arrive = () => {}
    vi.mocked(runtimeNodes.list).mockImplementationOnce(() => new Promise((resolve) => { arrive = () => resolve([next] as never) }))
    await act()
    expect(fetches()).toBe(before + 1)
    expect(covered()).toBe(false)
    expect(row('demo-a')!.textContent).not.toContain('192.0.2.77')
    arrive(); await flushPromises()
    expect(row('demo-a')!.textContent).toContain('192.0.2.77')
  }
  const updated = { ip: '192.0.2.77' }

  it('follows a redistribution of employees', async () => {
    const side = (relay: string) => ({ relay_id: relay, runtime: `${relay} / claude`, provider: 'claude', model: 'claude-sonnet' })
    vi.mocked(runtimeRebalance.plan).mockResolvedValue({
      computed_at: '2026-01-02T00:00:00Z', target_pct: 90, fill_pct: 70, priority: ['claude'], assistants: 0, pools: [],
      items: [{ bot_id: 'b1', bot_key: 'demo-bot', name: '演示员工', avatar_url: null, model_pinned: false, weekly_tokens: 10, messages: 1, changed: true, movable: true, reason: 'over', lossy: false, from: side('r1'), to: side('r2') }],
    } as never)
    vi.mocked(runtimeRebalance.apply).mockResolvedValue({ items: [{ bot_id: 'b1', status: 'queued', reason: null, task_id: 7 }], counts: { queued: 1 } })
    serve(node('a'))
    await open('ai_committee')
    expect(q('[data-test="runtime-rebalance-dialog"]')).toBeNull()
    await press('[data-test="rebalance-runtimes"]')
    expect(q('[data-test="runtime-rebalance-dialog"]')!.textContent).toContain('演示员工')
    await changes(() => press('[data-test="rebalance-save"]'), node('a', updated))
    expect(runtimeRebalance.apply).toHaveBeenCalledTimes(1)
    expect(q('[data-test="runtime-rebalance-dialog"]')).toBeNull()
  })

  it('follows a seat put back into service', async () => {
    const seat = { id: 'default', label: '', account: 'ops@example.com', login: 'ready' as const, active: true, paused: true }
    const capabilities = { claude: { installed: true, login: 'ready', account: 'ops@example.com', seat_switch_v1: true, seats: [seat] } }
    vi.mocked(runtimeSeats.resume).mockResolvedValue({ seats: [{ ...seat, paused: false }] })
    serve(node('a', { capabilities }))
    await open()
    await menu('demo-a', 'runtime-seats')
    await changes(() => press('[data-test="resume-default"]'), node('a', { capabilities, ...updated }))
    expect(runtimeSeats.resume).toHaveBeenCalledWith('a', 'claude', 'default')
  })

  it('follows employees moved off a runtime', async () => {
    const report = (dryRun: boolean) => ({
      node: { id: 'a', name: 'demo-a' }, provider: null, dry_run: dryRun, cross_backend: false, cross_only: 0, assistants: 0, left_behind: { sessions: 0, background_runs: 0 },
      counts: { [dryRun ? 'planned' : 'queued']: 1 },
      items: [{ bot_id: 'b1', bot_key: 'demo-bot', bot_name: '演示员工', from_runtime: 'demo-a / claude', status: dryRun ? 'planned' : 'queued', reason: null, task_id: null, target: null }],
    })
    vi.mocked(runtimeNodes.evacuate).mockImplementation(async (_id, _body, dryRun) => report(dryRun) as never)
    const backends = [backend('relay-1', 'claude', 1)]
    serve(node('a', { backends }))
    await open()
    await menu('demo-a', 'evacuate-runtime')
    expect(fetches()).toBe(1)
    await changes(() => press('[data-test="evacuate-confirm"]'), node('a', { backends, ...updated }))
    expect(vi.mocked(runtimeNodes.evacuate).mock.calls.map(call => call[2])).toEqual([true, false])
  })
})
