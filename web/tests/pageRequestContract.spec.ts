import { flushPromises, mount, RouterLinkStub, type VueWrapper } from '@vue/test-utils'
import ElementPlus, { ElMessageBox } from 'element-plus'
import { createPinia, setActivePinia } from 'pinia'
import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type { Component } from 'vue'
import { createMemoryHistory, createRouter } from 'vue-router'

const wecom = vi.hoisted(() => ({ confirm: null as null | ((r: { code: string }) => void) }))
vi.mock('@wecom/jssdk', () => ({
  createWWLoginPanel: (options: { onLoginSuccess: (r: { code: string }) => void }) => { wecom.confirm = options.onLoginSuccess; return { unmount: () => {} } },
  WWLoginType: {}, WWLoginRedirectType: {}, WWLoginPanelSizeType: {}, WWLoginLangType: {}, ColorScheme: {},
}))

import AssistantExtensions from '@/components/AssistantExtensions.vue'
import BotHealthReport from '@/components/BotHealthReport.vue'
import FeishuAppBotConfig from '@/components/feishuApp/FeishuAppBotConfig.vue'
import FeishuAppProfile from '@/components/feishuApp/FeishuAppProfile.vue'
import SetupRuntimeStep from '@/components/onboarding/SetupRuntimeStep.vue'
import RelayLiveStatus from '@/components/RelayLiveStatus.vue'
import RuntimeEvacuateDialog from '@/components/RuntimeEvacuateDialog.vue'
import WorkTaskAttachments from '@/components/workTasks/WorkTaskAttachments.vue'
import { i18n } from '@/i18n'
import { useAuthStore } from '@/stores/auth'
import { BACKENDS } from '@/utils/models'
import ApiTasksGuideView from '@/views/ApiTasksGuideView.vue'
import CredentialsView from '@/views/CredentialsView.vue'
import KnowledgeView from '@/views/KnowledgeView.vue'
import LoginView from '@/views/LoginView.vue'
import RuntimeNodesView from '@/views/RuntimeNodesView.vue'
import SystemsView from '@/views/SystemsView.vue'
import { record, recordRequests, taken, template, type Sent } from './apiContract.recorder'

/**
 * 页面不经过 web/src/api 直接发出的请求、跳转和链接，以及界面上能选到、类型却只写成 string 的取值。
 *
 * 在真实页面上点一遍，录下的内容与 tests/fixtures/web_page_requests.json 比对；
 * 后端的 tests/api/test_web_request_contract.py 拿同一份清单去对真实路由。改了页面请求后加 `-u` 更新，再跑后端那条。
 */
const FIXTURES = resolve(process.cwd(), '../tests/fixtures')
const REPLIES = JSON.parse(readFileSync(resolve(FIXTURES, 'web_server_replies.json'), 'utf8')) as {
  login_errors: string[]; health_report: { complete: string; interrupted: string }
}
const id = (n: number) => `00000000-0000-4000-8000-0000000000${String(n).padStart(2, '0')}`
const BOT = id(1), RELAY = id(4), NODE = id(5), EXTENSION = id(9), TASK = 'T-71', ATTACHMENT = 71, STATE = 'state-1'
const IDS = [BOT, RELAY, NODE, EXTENSION, TASK, ATTACHMENT]
const t = i18n.global.t

let providers: Record<string, unknown>
let replies: Record<string, unknown>
// 这几个接口直接返回数组，不分页。
const LISTS = ['/api/admin/jwt-keys', '/api/admin/model-catalog', '/api/admin/teams', '/api/admin/token-providers', '/api/admin/runtime-nodes']
recordRequests((path) => (path === '/api/auth/providers' ? providers : replies[path] ?? (LISTS.includes(path) ? [] : undefined)))

const requests: Record<string, { requests: Sent[] }> = {}
const documents = new Set<string>()
/** 这一步发出的请求记到名下；页面自己加载时发的那些由 apiContract.spec.ts 管，不重复记。 */
function keep(name: string, only: (request: Sent) => boolean = () => true) {
  const found = taken().filter(only).map(({ method, path, ...rest }) => ({ method, route: template(path, IDS), path, ...rest }))
  expect(found, name).not.toEqual([])
  requests[name] = { requests: [...(requests[name]?.requests ?? []), ...found] }
}

let wrapper: VueWrapper | undefined
function open(component: Component, props: Record<string, unknown> = {}) {
  const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/:all(.*)*', component: { template: '<div />' } }] })
  wrapper = mount(component, { props, attachTo: document.body, global: { plugins: [ElementPlus, i18n, router], stubs: { RouterLink: RouterLinkStub } } })
  return flushPromises()
}
/** 弹框挂在 body 下，按钮都从 document 里找：先按 data-test，没有的按文字。 */
async function click(target: string) {
  const button = document.querySelector<HTMLElement>(`[data-test="${target}"]`)
    ?? [...document.querySelectorAll<HTMLElement>('button')].find((el) => el.textContent?.trim() === target)
  if (!button) throw new Error(`页面上没有 ${target}`)
  button.click()
  await flushPromises()
}
const links = (path: string) => [...document.querySelectorAll('a')].map((a) => a.getAttribute('href') ?? '').filter((href) => href.startsWith(path))

async function openLogin(query = '', userAgent?: string) {
  const agent = userAgent && vi.spyOn(navigator, 'userAgent', 'get').mockReturnValue(userAgent)
  const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/login', component: LoginView }] })
  await router.push(`/login${query}`)
  wrapper = mount(LoginView, { attachTo: document.body, global: { plugins: [ElementPlus, i18n, router] } })
  await flushPromises()
  await vi.dynamicImportSettled()
  await flushPromises()
  if (agent) agent.mockRestore()
}

function arrive() {
  setActivePinia(createPinia())
  useAuthStore().user = { id: id(2), login_name: 'demo', display_name: '示例', role: 'platform_admin', locale: 'zh', email: null, avatar_url: null, source: 'sync', team_id: null }
  localStorage.clear()
  sessionStorage.clear()
  providers = { feishu: false, wecom: false, password: true }
  replies = {}
  Object.assign(URL, { createObjectURL: () => 'blob:demo', revokeObjectURL: () => {} })
  const go = (url: string) => record('GET', url)
  vi.stubGlobal('location', { ...window.location, origin: window.location.origin, assign: go, replace: go })
  taken()
}
function leave() { wrapper!.unmount(); document.body.innerHTML = '' }
beforeEach(arrive)
afterEach(() => { if (wrapper) leave() })

/** 键是发请求的文件：新加一个自己拼地址的页面、没在这里登记，下面的核对会变红。 */
const PAGES: Record<string, () => Promise<void>> = {
  'views/LoginView.vue': async () => {
    const started = (request: Sent) => request.path.endsWith('/start')
    providers = { feishu: true, wecom: true, oidc: 'SSO', password: true }
    replies['/api/auth/feishu/qr'] = { goto: 'https://example.com/authorize?state=s' }
    await openLogin('?redirect=/work-tasks?a=1%26b=2')
    await click('oidc-login')
    await click('account')
    wrapper!.unmount()
    providers = { feishu: false, wecom: true, password: true }
    await openLogin('?redirect=/bots')
    await click('account')
    wrapper!.unmount()
    await openLogin('', 'wxwork/4')
    keep('LoginView', started)
  },
  'components/LoginScan.vue': async () => {
    providers = { feishu: false, wecom: true, password: true }
    replies['/api/auth/wecom/qr'] = { appid: 'ww1', agentid: '1000002', redirect_uri: 'https://example.com/cb', state: STATE }
    await openLogin()
    wecom.confirm!({ code: 'code/1' })
    keep('LoginScan', ({ path }) => path.endsWith('/callback'))
  },
  'components/RelayLiveStatus.vue': async () => {
    replies[`/api/admin/relay-servers/${RELAY}/live-status`] = { active_tasks: [] }
    await open(RelayLiveStatus, { relayId: RELAY, name: '示例' })
    await click(t('relayAgent.liveStatus'))
    await click(t('relayAgent.quotaProbe'))
    await click(t('relayAgent.healthCheck'))
    keep('RelayLiveStatus')
  },
  'components/AssistantExtensions.vue': async () => {
    const root = '/api/admin/assistants/extensions'
    replies[root] = { targets: [{ skill_id: id(6), system_key: null, kind: 'git', name: '示例', revision: 7, problem: null, release: null }] }
    replies[`${root}/prepare`] = { id: EXTENSION, files: ['SKILL.md'], digest: 'ab'.repeat(32), size: 1, tools: [], background: false }
    await open(AssistantExtensions)
    await click('select')
    await click('prepare')
    taken()
    for (const href of links(`${root}/`)) record('GET', href)
    keep('AssistantExtensions')
  },
  'components/workTasks/WorkTaskAttachments.vue': async () => {
    replies[`/api/admin/work-tasks/${TASK}/attachments`] = [{ id: ATTACHMENT, filename: '现场.jpg', content_type: 'image/jpeg', size: 2048, from: '示例', added_at: null }]
    await open(WorkTaskAttachments, { code: TASK })
    keep('WorkTaskAttachments', ({ path }) => !path.endsWith('/attachments'))
  },
  'components/workTasks/WorkTaskAttachmentPreview.vue': async () => {
    replies[`/api/admin/work-tasks/${TASK}/attachments`] = [{ id: ATTACHMENT, filename: '现场.jpg', content_type: 'image/jpeg', size: 2048, from: '示例', added_at: null }]
    await open(WorkTaskAttachments, { code: TASK })
    taken()
    await click('attachment-thumb')
    keep('WorkTaskAttachmentPreview')
  },
  'views/SystemsView.vue': async () => {
    replies['/api/admin/systems'] = { items: [{ key: 'demo', name: '示例', enabled: true, base_url: 'https://demo.example.com', environment: 'production', version: 7, allowed_bot_ids: null }], total: 1 }
    await open(SystemsView)
    taken()
    await click(t('infra.testAccess'))
    keep('SystemsView')
    await click('create-system')
    taken()
    await click('open-contract')
    for (const { path } of taken()) documents.add(path)
    for (const href of links('/integration/')) documents.add(href)
  },
  'views/ApiTasksGuideView.vue': async () => {
    await open(ApiTasksGuideView)
    taken()
    await click('agent-version')
    for (const { path } of taken()) documents.add(path)
  },
  'views/CredentialsView.vue': async () => {
    await open(CredentialsView)
    for (const href of links('/docs/')) documents.add(href)
  },
}

/** 类型只写成 string、后端却只收固定几个值的：按界面真能选到的逐个发一遍。 */
const CHOICES: Record<string, () => Promise<void>> = {
  'RuntimeNodesView environment': async () => {
    await open(RuntimeNodesView)
    const offered = () => wrapper!.findAllComponents({ name: 'ElSelect' }).map((select) => ({ select, options: select.findAllComponents({ name: 'ElOption' }).map((one) => one.props('value') as string) })).find(({ options }) => options.includes('auto'))!
    await click('install-runtime')
    const { options } = offered()
    expect(options.length).toBeGreaterThan(1)
    for (const option of options) {
      await click('install-runtime')
      offered().select.vm.$emit('update:modelValue', option)
      await click('create-runtime-link')
    }
    keep('RuntimeNodesView', ({ method }) => method === 'POST')
  },
  'SetupRuntimeStep environment': async () => {
    await open(SetupRuntimeStep, { done: false, nodes: [], now: 0 })
    await click('create-install-link')
    keep('SetupRuntimeStep')
  },
  'RuntimeEvacuateDialog provider': async () => {
    const node = { id: NODE, name: '示例', capabilities: {}, backends: BACKENDS.map((provider) => ({ id: RELAY, model_provider: provider, bot_count: 1 })) }
    replies[`/api/admin/runtime-nodes/${NODE}/evacuate`] = { node, provider: null, dry_run: true, cross_backend: false, items: [], assistants: 0, cross_only: 0, left_behind: { sessions: 0, background_runs: 0 }, counts: {} }
    await open(RuntimeEvacuateDialog, { node, visible: true })
    const select = wrapper!.findAllComponents({ name: 'ElSelect' })[0]
    const options = select.findAllComponents({ name: 'ElOption' }).map((one) => one.props('value') as string).filter(Boolean)
    expect(options).toHaveLength(BACKENDS.length)
    for (const option of options) {
      select.vm.$emit('update:modelValue', option)
      select.vm.$emit('change', option)
      await flushPromises()
    }
    keep('RuntimeEvacuateDialog')
  },
  'KnowledgeView platform': async () => {
    // 群的平台由后端列出来，页面原样带回去。
    const chat = { platform: 'feishu', chat_id: 'oc_demo', name: '示例群', checked_at: null, scan_from: null, excluded_at: null }
    replies['/api/admin/knowledge/chats'] = { items: [{ ...chat, state: 'scanning' }, { ...chat, platform: 'wecom', state: 'manual' }], total: 2 }
    const size = { pages: 0, current: 0, unconfirmed: 0, chars: 0 }
    replies['/api/admin/knowledge/compare'] = { live: size, shadow: size, only_live: [], only_shadow: [], waiting: 0, runs: [] }
    replies['/api/admin/knowledge'] = { enabled: true, bot_key: 'demo', bot_problem: null, schedule: { hour: 2, timezone: 'Asia/Shanghai' }, quota: { seven_day: 95, five_hour: 80 }, review: 'daily', sensitive_keywords: [], cold_start: false, purge_pending: false, items: { compiled: 0, pending: 0, dropped: 0 }, last_run: null, candidates: [], readers: { mode: 'off', bot_keys: [], topics: [], members_can_browse: false }, platform: { source: 'workspace', switched_at: null, shadow: false, waiting: 0 }, reader_candidates: [{ bot_key: 'demo-bot', name: 'demo-bot' }] }
    vi.spyOn(ElMessageBox, 'confirm').mockResolvedValue('confirm' as never)
    await open(KnowledgeView)
    const tabs = wrapper!.findComponent({ name: 'ElTabs' })
    tabs.vm.$emit('update:modelValue', 'chats')
    tabs.vm.$emit('tab-change', 'chats')
    await flushPromises()
    taken()
    await click(t('knowledge.chats.exclude'))
    await click(t('knowledge.chats.include'))
    keep('KnowledgeView', ({ method }) => method === 'POST')
  },
  'FeishuApp language': async () => {
    // 读不到飞书应用资料时，语言用页面写死的默认值。
    const overview = { app: null, errors: {}, versions: { online: null, under_review: null }, employee: { name: '示例员工', description: '说明' } }
    await open(FeishuAppProfile, { botId: BOT, overview })
    await click('use-employee')
    await click('profile-save')
    wrapper!.unmount()
    await open(FeishuAppBotConfig, { botId: BOT, overview })
    await click('bot-save')
    keep('FeishuApp')
  },
}

describe('requests pages send themselves', () => {
  const sources = import.meta.glob<string>(['../src/**/*.{ts,vue}', '!../src/api/**'], { eager: true, query: '?raw', import: 'default' })

  it('covers every file that builds an address of its own', () => {
    const senders = Object.entries(sources)
      .filter(([, text]) => /["'`]\/(api\/(?!["'`])|integration\/|docs\/)|\bhttp\.(get|post|put|patch|delete)\b|sendBeacon|new EventSource/.test(text))
      .map(([file]) => file.replace('../src/', ''))
    expect(senders.sort()).toEqual(Object.keys(PAGES).sort())
  })

  it('visits every address those files spell out', () => {
    const manifest = JSON.parse(readFileSync(resolve(FIXTURES, 'web_page_requests.json'), 'utf8')) as { requests: Record<string, { requests: Sent[] }>; documents: string[] }
    const visited = [...Object.values(manifest.requests).flatMap((entry) => entry.requests.map((request) => request.route!)), ...manifest.documents]
    const skipped = Object.entries(sources).flatMap(([file, text]) => [...text.matchAll(/["'`](\/(?:api|integration|docs)\/[^"'`?]+)/g)]
      .map(([, address]) => address.replace(/\$\{[^}]*\}/g, '{}'))
      // 以 / 结尾的是拼接的前半段。
      .filter((address) => !visited.some((one) => (address.endsWith('/') ? one.startsWith(address) : one === address)))
      .map((address) => `${file.replace('../src/', '')}：${address}`))
    expect(skipped).toEqual([])
  })

  it('sends exactly what the shared manifest lists', async () => {
    for (const [name, visit] of [...Object.entries(PAGES), ...Object.entries(CHOICES)]) {
      arrive()
      await visit().catch((cause: unknown) => { throw new Error(`${name}：${String(cause)}`) })
      leave()
    }
    const sorted = Object.fromEntries(Object.entries(requests).sort(([a], [b]) => (a < b ? -1 : 1)))
    const manifest = { requests: sorted, documents: [...documents].sort() }
    await expect(`${JSON.stringify(manifest, null, 1)}\n`).toMatchFileSnapshot(resolve(FIXTURES, 'web_page_requests.json'))
  })
})

describe('what the backend sends back', () => {
  // 登录失败由后端整页跳回来，原因只有地址里的这个代码；页面不认识就什么都不显示。
  it.each(REPLIES.login_errors)('explains %s', async (location) => {
    const url = new URL(location, 'http://localhost')
    expect(url.pathname).toBe('/login')
    await openLogin(url.search)
    const message = document.querySelector('.el-alert--error')?.textContent
    expect(message).toBeTruthy()
    expect(message).not.toContain('login.errors')
  })

  const alert = () => document.querySelector('.el-alert--warning')?.textContent
  /** 分两段到：第二段到之前先看一眼过程中的样子。 */
  async function report(frames: string, last: string) {
    const encoder = new TextEncoder()
    let controller!: ReadableStreamDefaultController<Uint8Array>
    const body = new ReadableStream<Uint8Array>({ start(c) { controller = c } })
    vi.spyOn(globalThis, 'fetch').mockResolvedValueOnce(new Response(body))
    await open(BotHealthReport, { botId: BOT })
    await click(t('healthReport.title'))
    await click(t('healthReport.run'))
    const cut = frames.lastIndexOf(`event: ${last}`)
    controller.enqueue(encoder.encode(frames.slice(0, cut)))
    const tool = t('healthReport.tool', { name: 'Bash' })
    await vi.waitFor(() => { expect(document.body.textContent).toContain(tool) }, 10_000)
    controller.enqueue(encoder.encode(frames.slice(cut)))
    controller.close()
    await vi.waitFor(() => { expect(document.body.textContent).not.toContain(tool) }, 10_000)
  }

  it('shows a finished health report', async () => {
    await report(REPLIES.health_report.complete, 'done')
    expect(document.querySelector('.report')!.textContent).toBe('工作目录正常。技能已安装。')
    expect(document.body.textContent).toContain(t('healthReport.done'))
    expect(alert()).toBeUndefined()
  })

  it('shows why a health report stopped halfway', async () => {
    await report(REPLIES.health_report.interrupted, 'error')
    expect(document.querySelector('.report')!.textContent).toBe('工作目录正常。')
    expect(alert()).toContain('运行环境检查未完整完成')
    expect(document.body.textContent).not.toContain(t('healthReport.done'))
  })
})
