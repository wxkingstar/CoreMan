import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { bots, platformApps } from '@/api/admin'
import { alerts } from '@/api/alerts'
import { assistantsAdmin } from '@/api/assistantsAdmin'
import { http, setUnauthorizedHandler } from '@/api/client'
import { humanCollaboration } from '@/api/collaboration'
import { cron, smtp } from '@/api/cron'
import { batchAlert, credentials, systems } from '@/api/infrastructure'
import { memories } from '@/api/memories'
import { myAssistant } from '@/api/myAssistant'
import { runtimeNodes, runtimeRebalance, runtimeSeats } from '@/api/runtimeNodes'
import { allSkills, skills } from '@/api/skills'
import { statistics } from '@/api/statistics'
import { workspace } from '@/api/workspace'

/** 真正发出去的一次请求：方法、网址、请求头、超时。 */
interface Sent { method: string; url: URL; headers: Record<string, string>; timeout: number }
type Reply = { status: number; data?: unknown }

let sent: Sent[]
let respond: (request: Sent) => Reply

/** 只替换浏览器的 XHR：拦截器、参数拼接、默认配置都走真的，看到的就是后端会收到的。 */
class RecordingXhr {
  status = 0
  statusText = ''
  responseText = ''
  timeout = 0
  onloadend: (() => void) | null = null
  private method = ''
  private url = ''
  private headers: Record<string, string> = {}
  open(method: string, url: string): void { this.method = method; this.url = url }
  setRequestHeader(name: string, value: string): void { this.headers[name.toLowerCase()] = value }
  getAllResponseHeaders(): string { return '' }
  abort(): void {}
  send(): void {
    const request = { method: this.method, url: new URL(this.url, 'https://example.com'), headers: this.headers, timeout: this.timeout }
    sent.push(request)
    const { status, data } = respond(request)
    queueMicrotask(() => {
      this.status = status
      this.responseText = JSON.stringify({ code: status === 200 ? 0 : status, data: data ?? null, message: status === 200 ? undefined : '未登录或会话已过期' })
      this.onloadend?.()
    })
  }
}

beforeEach(() => {
  sent = []
  respond = () => ({ status: 200 })
  vi.stubGlobal('XMLHttpRequest', RecordingXhr)
})
afterEach(() => {
  vi.unstubAllGlobals()
  setUnauthorizedHandler(null)
  document.cookie = 'coreman_csrf=; expires=Thu, 01 Jan 1970 00:00:00 GMT'
})

async function only(run: () => Promise<unknown>): Promise<Sent> {
  sent = []
  await run()
  expect(sent).toHaveLength(1)
  return sent[0]
}

describe('every request of the console', () => {
  // 后端对网页登录的所有写请求都核对这个头，缺了一律 403。
  it.each(['post', 'put', 'patch', 'delete'] as const)('sends the CSRF token on %s', async (method) => {
    document.cookie = 'coreman_csrf=tok789'
    const request = await only(() => http.request({ method, url: '/api/admin/teams/t1' }))
    expect(request.method).toBe(method.toUpperCase())
    expect(request.headers['x-csrf-token']).toBe('tok789')
  })

  it.each(['get', 'head', 'options'] as const)('keeps the CSRF token out of %s', async (method) => {
    document.cookie = 'coreman_csrf=tok789'
    expect((await only(() => http.request({ method, url: '/api/admin/teams' }))).headers).not.toHaveProperty('x-csrf-token')
  })

  it('reports an expired session on a 401 and only on a 401', async () => {
    const expired = vi.fn()
    setUnauthorizedHandler(expired)
    for (const status of [403, 409, 500]) {
      respond = () => ({ status })
      await expect(cron.list()).rejects.toMatchObject({ status })
    }
    expect(expired).not.toHaveBeenCalled()
    respond = () => ({ status: 401 })
    await expect(cron.list()).rejects.toMatchObject({ status: 401, message: '未登录或会话已过期' })
    expect(expired).toHaveBeenCalledOnce()
  })
})

const VERSION = 37
// 行的版本号有两种字段名（version、revision），各接口取自己的那个；其余字段与请求头无关。
const row = { id: 'r1', key: 'r1', app_key: 'r1', skill_id: 'r1', group_key: 'r1', version: VERSION } as never
const revised = { id: 'r1', skill_id: 'r1', version: 1, revision: VERSION } as never
const body = {} as never

/** 后端用 require_if_match 核对版本的接口：缺这个头返回 428，对不上返回 409。 */
const VERSIONED: [string, string, () => Promise<unknown>][] = [
  ['bots.patch', 'PATCH /api/admin/bots/b1', () => bots.patch('b1', body, VERSION)],
  ['bots.switchRelay', 'POST /api/admin/bots/b1/switch-relay', () => bots.switchRelay('b1', body, VERSION)],
  ['bots.startSwitch', 'POST /api/admin/bots/b1/switch-relay', () => bots.startSwitch('b1', body, VERSION)],
  ['platformApps.update', 'PUT /api/admin/platform-apps/a1', () => platformApps.update('a1', body, VERSION)],
  ['alerts.save', 'PUT /api/admin/alert-settings', () => alerts.save([], VERSION)],
  ['humanCollaboration.update', 'PATCH /api/admin/bots/b1/human-collaborators/r1', () => humanCollaboration.update('b1', 'r1', { enabled: false }, VERSION)],
  ['humanCollaboration.remove', 'DELETE /api/admin/bots/b1/human-collaborators/r1', () => humanCollaboration.remove('b1', 'r1', VERSION)],
  ['cron.update', 'PUT /api/admin/cron-jobs/r1', () => cron.update('r1', body, VERSION)],
  ['cron.run', 'POST /api/admin/cron-jobs/r1/run', () => cron.run(row)],
  ['cron.cancel', 'POST /api/admin/cron-jobs/r1/cancel-run', () => cron.cancel(row)],
  ['cron.disable', 'POST /api/admin/cron-jobs/r1/disable', () => cron.disable(row)],
  ['cron.remove', 'DELETE /api/admin/cron-jobs/r1', () => cron.remove(row)],
  ['cron.testNotification', 'POST /api/admin/cron-jobs/r1/test-notification', () => cron.testNotification(row)],
  ['smtp.save', 'PUT /api/admin/notification-settings', () => smtp.save(body, VERSION)],
  ['systems.update', 'PUT /api/admin/systems/r1', () => systems.update(row, body)],
  ['systems.remove', 'DELETE /api/admin/systems/r1', () => systems.remove(row)],
  ['systems.saveGrants', 'PUT /api/admin/bots/b1/system-grants', () => systems.saveGrants('b1', ['crm'], VERSION, [])],
  ['batchAlert.save', 'PUT /api/admin/batch-alert', () => batchAlert.save(body, VERSION)],
  ['credentials.update', 'PUT /api/admin/api-clients/r1', () => credentials.update(row)],
  ['credentials.rotate', 'POST /api/admin/api-clients/r1/rotate-secret', () => credentials.rotate(row)],
  ['memories.update', 'PUT /api/admin/bots/b1/memories/r1', () => memories.update('b1', 'r1', body, VERSION)],
  ['memories.remove', 'DELETE /api/admin/bots/b1/memories/r1', () => memories.remove('b1', 'r1', VERSION)],
  ['skills.sourceSync', 'POST /api/admin/skill-sources/r1/sync', () => skills.sourceSync(row)],
  ['skills.sourceSave', 'PUT /api/admin/skill-sources/r1', () => skills.sourceSave(row, body)],
  ['skills.save', 'PUT /api/admin/skills/r1', () => skills.save(revised, body)],
  ['skills.setEnabled', 'PATCH /api/admin/skills/r1', () => skills.setEnabled(revised, false)],
  ['skills.remove', 'DELETE /api/admin/skills/r1', () => skills.remove(revised)],
  ['skills.presetSave', 'PUT /api/admin/env-presets/r1', () => skills.presetSave(row)],
  ['skills.uninstall', 'DELETE /api/admin/bots/b1/skills/r1', () => skills.uninstall('b1', revised)],
  ['skills.review', 'POST /api/admin/skill-approvals/r1/review', () => skills.review(row, body)],
  ['statistics.savePrice', 'PUT /api/admin/model-prices', () => statistics.savePrice(row)],
]

describe('requests the backend checks against a version', () => {
  it.each(VERSIONED)('%s sends the version it was given', async (_name, target, run) => {
    const request = await only(run)
    expect(`${request.method} ${request.url.pathname}`).toBe(target)
    // 带不带引号后端都认，比的是里面的版本号。
    expect(request.headers['if-match']?.replace(/"/g, '')).toBe(String(VERSION))
  })
})

const DEFAULT_TIMEOUT = 15_000
/** 后端会一直占着请求做完的操作，至少要等这么多秒；用默认的 15 秒会在做成之前先报超时，用户重做一遍。 */
const SLOW: [string, number, () => Promise<unknown>][] = [
  ['bots.create', 300, () => bots.create(body)],
  ['bots.switchRelay', 1800, () => bots.switchRelay('b1', body, 1)],
  ['workspace.initialize', 300, () => workspace.initialize('b1')],
  ['runtimeRebalance.plan', 120, () => runtimeRebalance.plan()],
  ['runtimeRebalance.apply', 300, () => runtimeRebalance.apply([])],
  ['runtimeNodes.refreshLogin', 180, () => runtimeNodes.refreshLogin('n1', 'claude')],
  ['runtimeNodes.evacuate', 300, () => runtimeNodes.evacuate('n1', body, false)],
  ['runtimeSeats.create', 150, () => runtimeSeats.create('n1', 'claude', 'team')],
  ['runtimeSeats.startLogin', 150, () => runtimeSeats.startLogin('n1', 'claude', 's1')],
  ['runtimeSeats.completeLogin', 150, () => runtimeSeats.completeLogin('n1', 'claude', 's1', { session_id: 'x' })],
  ['skills.sourceSync', 210, () => skills.sourceSync(row)],
  ['skills.mcpLoginStart', 150, () => skills.mcpLoginStart('b1', 's1')],
  ['skills.mcpLoginComplete', 150, () => skills.mcpLoginComplete('b1', 's1', body)],
  ['skills.mcpPoolLoginStart', 150, () => skills.mcpPoolLoginStart('s1')],
  ['skills.mcpPoolLoginComplete', 150, () => skills.mcpPoolLoginComplete('s1', body)],
  ['skills.mcpLogout', 150, () => skills.mcpLogout('b1', 's1')],
  ['memories.collect', 150, () => memories.collect('b1')],
  ['memories.deploy', 150, () => memories.deploy('b1')],
  ['assistantsAdmin.prepare', 200, () => assistantsAdmin.prepare(body)],
  ['myAssistant.changeMessageRange', 60, () => myAssistant.changeMessageRange('group')],
  ['myAssistant.chatChoices', 60, () => myAssistant.chatChoices('项目')],
]

describe('slow operations', () => {
  it.each(SLOW)('%s waits at least %i seconds', async (_name, seconds, run) => {
    expect((await only(run)).timeout).toBeGreaterThanOrEqual(seconds * 1000)
  })

  it('still gives up on an ordinary request after the default time', async () => {
    expect((await only(() => cron.list())).timeout).toBe(DEFAULT_TIMEOUT)
  })
})

describe('flags that decide whether a request really does something', () => {
  // 后端这几个标记默认都是「真的做」，而且不认识的参数会被忽略：名字写错和没带一样。
  it('only checks a new employee before the QR scan and creates it afterwards', async () => {
    const check = await only(() => bots.validate(body))
    expect([check.method, check.url.pathname, check.url.search]).toEqual(['POST', '/api/admin/bots', '?dry_run=true'])
    const create = await only(() => bots.create(body))
    expect([create.method, create.url.pathname, create.url.search]).toEqual(['POST', '/api/admin/bots', ''])
  })

  it('previews an evacuation without starting it', async () => {
    const options = { provider: null, cross_backend: false }
    const preview = await only(() => runtimeNodes.evacuate('n1', options, true))
    expect([preview.method, preview.url.pathname, preview.url.search]).toEqual(['POST', '/api/admin/runtime-nodes/n1/evacuate', '?dry_run=true'])
    const run = await only(() => runtimeNodes.evacuate('n1', options, false))
    expect([run.method, run.url.pathname, run.url.search]).toEqual(['POST', '/api/admin/runtime-nodes/n1/evacuate', ''])
  })

  it('queues a runtime switch as a background job and returns its number', async () => {
    respond = () => ({ status: 200, data: { task_id: 9 } })
    const request = await only(async () => { expect(await bots.startSwitch('b1', body, 1)).toEqual({ task_id: 9 }) })
    expect(request.url.search).toBe('?background=true')
    expect((await only(() => bots.switchRelay('b1', body, 1))).url.search).toBe('')
  })
})

describe('the skill catalogue', () => {
  const catalogue = (total: number) => Array.from({ length: total }, (_, index) => ({ id: `s${index}` }))
  const pages = () => sent.map(request => request.url.searchParams.get('page'))

  // 和后端一样按 page、per_page 切片：页码写错拿到的就是重复的第一页。
  function serve(total: number, reported = total): void {
    const rows = catalogue(total)
    respond = ({ url }) => {
      if (sent.length > 10) return { status: 500 } // 停不下来时让用例失败，而不是一直转
      const page = Number(url.searchParams.get('page')), size = Number(url.searchParams.get('per_page'))
      return { status: 200, data: { items: rows.slice((page - 1) * size, page * size), total: reported } }
    }
  }

  it('fetches every page once', async () => {
    serve(450)
    expect(await allSkills()).toEqual(catalogue(450))
    expect(pages()).toEqual(['1', '2', '3'])
  })

  it('does not ask for another page when the last one is exactly full', async () => {
    serve(400)
    expect(await allSkills()).toHaveLength(400)
    expect(pages()).toEqual(['1', '2'])
  })

  // 翻页途中有技能被删掉时总数对不上，拿到空页就该停，不能一直请求。
  it('stops at an empty page even when the reported total is higher', async () => {
    serve(200, 201)
    expect(await allSkills()).toHaveLength(200)
    expect(pages()).toEqual(['1', '2'])
  })
})
