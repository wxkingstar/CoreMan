import { describe, expect, it } from 'vitest'
import * as admin from '@/api/admin'
import * as alerts from '@/api/alerts'
import * as autoSwitch from '@/api/autoSwitch'
import * as runtimeNodes from '@/api/runtimeNodes'
import * as statistics from '@/api/statistics'
import contract from './adminRequests.json'
import { recordHttp } from './httpRecorder'

// adminRequests.json 写明管理页面每个接口函数应该发出的请求；tests/unit/test_admin_page_requests.py
// 拿同一份去对后端的接口，两边任何一边改了地址、方法或参数名都会有一处变红。
interface Expected { call: string; args: unknown[]; request: string; body?: unknown; if_match?: string }
const cases = contract as Expected[]
const modules: Record<string, object> = { admin, alerts, autoSwitch, runtimeNodes, statistics }

type Group = Record<string, unknown>
function resolve(call: string) {
  const found = call.split('.').reduce<unknown>((at, key) => (at as Group | undefined)?.[key], modules)
  return found as (...args: unknown[]) => Promise<unknown>
}

describe('requests sent by the administration pages', () => {
  it.each(cases)('$call sends $request', async ({ call, args, request, body, if_match }) => {
    const sent = recordHttp(() => 'answer')
    expect(await resolve(call)(...args)).toBe('answer')
    expect(sent).toEqual([{ line: request, body, ifMatch: if_match }])
  })

  // 迁出的后端默认是真的执行：不预览时一定不能带这个参数，预览见上面的表。
  it('really moves the employees out when the preview flag is off', async () => {
    const sent = recordHttp(() => null)
    await runtimeNodes.runtimeNodes.evacuate('n1', { provider: 'codex', cross_backend: true }, false)
    expect(sent).toEqual([{ line: 'POST /api/admin/runtime-nodes/n1/evacuate', body: { provider: 'codex', cross_backend: true }, ifMatch: undefined }])
  })

  it('leaves optional arguments out of the request', async () => {
    const sent = recordHttp(() => null)
    await admin.catalog.list()
    await admin.departments.tree()
    await admin.runtime.cancelTask(9)
    await runtimeNodes.runtimeSeats.startLogin('n1', 'claude', 's1')
    expect(sent.map(r => [r.line, r.body])).toEqual([
      ['GET /api/admin/model-catalog', undefined],
      ['GET /api/admin/departments?platform=wecom', undefined],
      ['POST /api/admin/runtime/tasks/9/cancel', {}],
      ['POST /api/admin/runtime-nodes/n1/claude/seats/s1/login', { method: 'oauth' }],
    ])
  })

  // 新加接口函数却没写进表里时在这里失败。
  it('covers every request function of these modules', () => {
    const listed = new Set(cases.map(c => c.call))
    const missing = Object.entries(modules).flatMap(([name, module]) =>
      Object.entries(module).flatMap(([group, value]) =>
        value && typeof value === 'object' && !Array.isArray(value)
          ? Object.entries(value).filter(([, fn]) => typeof fn === 'function').map(([fn]) => `${name}.${group}.${fn}`)
          : []))
      .filter(call => !listed.has(call))
    expect(missing).toEqual([])
  })
})
