import { AxiosError } from 'axios'
import { http } from '@/api/client'

export interface SentRequest {
  /** 方法、路径与查询串，与浏览器真正发出的一致。 */
  line: string
  body: unknown
  ifMatch: string | undefined
}

/** 顶替网络这一层：记下真正发出的请求，应答的 data 由用例给（可以返回 Promise，也可以抛 httpFailure）。 */
export function recordHttp(answer: (request: SentRequest) => unknown): SentRequest[] {
  const sent: SentRequest[] = []
  http.defaults.adapter = async (config) => {
    const request: SentRequest = {
      line: `${config.method!.toUpperCase()} ${http.getUri(config)}`,
      body: config.data == null ? undefined : JSON.parse(config.data as string),
      ifMatch: (config.headers.get('If-Match') as string | null) ?? undefined,
    }
    sent.push(request)
    const data = await answer(request)
    return { data: { code: 0, data }, status: 200, statusText: 'OK', headers: {}, config }
  }
  return sent
}

/** 后端返回的失败应答。 */
export function httpFailure(status: number, message: string, code = status): AxiosError {
  return new AxiosError(message, undefined, undefined, undefined, { status, data: { code, message } } as never)
}

/** 每次调用给下一个应答；要控制先后顺序时用。 */
export function deferred<T>() {
  let resolve!: (value: T) => void
  let reject!: (reason: unknown) => void
  const promise = new Promise<T>((ok, no) => { resolve = ok; reject = no })
  return { promise, resolve, reject }
}
