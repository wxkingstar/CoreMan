import type { VueWrapper } from '@vue/test-utils'
import { AxiosError, type AxiosResponse } from 'axios'
import { ElMessageBox } from 'element-plus'
import { vi } from 'vitest'
import { http } from '@/api/client'

/** 真正发往后端的一条请求；没填的查询参数不会出现在地址里，这里也不保留。 */
export interface SentRequest { method: string; url: string; params: Record<string, unknown>; body: unknown; ifMatch?: string }
type Reply = Refused | ((request: SentRequest) => unknown) | object | null

/** 后端拒绝：带状态码和给用户看的原因。 */
export class Refused {
  constructor(public status: number, public message: string) {}
}

/**
 * 只换掉 axios 的网络层：路径、版本头、请求体、取消信号和错误转换都走真实代码。
 * 路由写成 `GET /api/...`；没登记的请求按 404 拒绝。
 */
export function fakeApi(routes: Record<string, Reply>) {
  const sent: SentRequest[] = []
  http.defaults.adapter = async (config) => {
    const request: SentRequest = {
      method: (config.method ?? 'get').toUpperCase(),
      url: config.url ?? '',
      params: JSON.parse(JSON.stringify(config.params ?? {})),
      body: typeof config.data === 'string' ? JSON.parse(config.data) : config.data,
      ifMatch: config.headers.get('If-Match')?.toString(),
    }
    sent.push(request)
    const key = `${request.method} ${request.url}`
    const route = key in routes ? routes[key] : new Refused(404, `没有登记 ${key}`)
    const reply: unknown = typeof route === 'function' ? await (route as (request: SentRequest) => unknown)(request) : route
    const refused = reply instanceof Refused
    const response = {
      status: refused ? reply.status : 200, statusText: '', headers: {}, config,
      data: refused ? { code: reply.status, message: reply.message } : { code: 0, data: reply },
    } as AxiosResponse
    if (refused) throw new AxiosError(reply.message, undefined, config, undefined, response)
    return response
  }
  return {
    sent,
    on: (route: string, reply: Reply) => { routes[route] = reply },
    reads: () => sent.filter(request => request.method === 'GET'),
    writes: () => sent.filter(request => request.method !== 'GET'),
  }
}

/** 由用例决定何时返回的应答。 */
export function deferred<T>() {
  let resolve!: (value: T) => void
  const promise = new Promise<T>((done) => { resolve = done })
  return { promise, resolve }
}

/** 接管确认框，按顺序回答；用完后再弹出的一律当作取消。 */
export function answerConfirm(...answers: ('yes' | 'no')[]) {
  const box = vi.spyOn(ElMessageBox, 'confirm').mockRejectedValue('cancel')
  for (const answer of answers) {
    if (answer === 'yes') box.mockResolvedValueOnce('confirm' as never)
    else box.mockRejectedValueOnce('cancel')
  }
  return box
}

export function button(wrapper: VueWrapper, label: string) {
  const found = wrapper.findAll('button').find(node => node.text() === label)
  if (!found) throw new Error(`页面上没有「${label}」按钮`)
  return found
}
