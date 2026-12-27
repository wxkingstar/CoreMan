import { afterAll, beforeAll, vi } from 'vitest'

import { http } from '@/api/client'

/** 真实请求函数与页面发出的请求：只把传输层换成记录器，拦截器、参数拼接都走真的。 */
export type Json = null | string | number | boolean | Json[] | { [key: string]: Json }
export interface Sent { method: string; route?: string; path: string; query?: string; if_match?: string; body?: Json; form?: Record<string, string> }

export const isObject = (value: unknown): value is Record<string, unknown> => Object.prototype.toString.call(value) === '[object Object]'

let sent: Sent[] = []
/** 取走到目前为止记下的请求。 */
export function taken(): Sent[] {
  const out = sent
  sent = []
  return out
}

export function record(method: string, url: string, headers: Record<string, unknown> = {}, body?: unknown) {
  const { pathname, search } = new URL(url, 'http://localhost')
  const request: Sent = { method, path: pathname }
  if (search) request.query = search.slice(1)
  if (headers['If-Match'] !== undefined) request.if_match = String(headers['If-Match'])
  if (body instanceof FormData) request.form = Object.fromEntries([...body].map(([key, value]) => [key, value instanceof File ? `@${value.name}` : value]))
  else if (body !== undefined && body !== null) request.body = JSON.parse(body as string) as Json
  sent.push(request)
}

/** 地址里等于参数的那几段换成 {}，剩下的就是写死的部分。 */
export function template(path: string, args: unknown[]): string {
  const scalars = args.flatMap((arg) => (isObject(arg) ? Object.values(arg) : [arg]))
    .filter((value) => typeof value === 'string' || typeof value === 'number').map(String).filter(Boolean)
    .flatMap((value) => [value, encodeURIComponent(value)]).sort((a, b) => b.length - a.length)
  return scalars.reduce((text, value) => `${text}/`.split(`/${value}/`).join('/{}/').slice(0, -1), path)
}

/** 整个文件里都不真的发请求；`reply` 给出某个地址的 data，默认是空列表。 */
export function recordRequests(reply: (path: string) => unknown = () => undefined) {
  const adapter = http.defaults.adapter
  beforeAll(() => {
    http.defaults.adapter = async (config) => {
      record((config.method ?? 'get').toUpperCase(), http.getUri(config), { ...config.headers }, config.data)
      const data = config.responseType === 'blob' ? new Blob(['x']) : config.responseType === 'text' ? 'x' : { code: 0, data: reply(config.url ?? '') ?? { items: [], total: 0 } }
      return { data, status: 200, statusText: 'OK', headers: {}, config }
    }
    vi.stubGlobal('fetch', async (url: string, init: RequestInit = {}) => {
      record(init.method ?? 'GET', url, { ...init.headers }, init.body)
      return new Response('{}', { status: 500 })
    })
  })
  afterAll(() => {
    http.defaults.adapter = adapter
    vi.unstubAllGlobals()
  })
}
