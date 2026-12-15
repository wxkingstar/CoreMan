import { AxiosHeaders, type AxiosError, type AxiosResponse, type InternalAxiosRequestConfig } from 'axios'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { ApiError, api, attachCsrf, call, http, onResponseError, readCookie, setUnauthorizedHandler, type Envelope } from '@/api/client'
import { i18n } from '@/i18n'

describe('api client', () => {
  afterEach(() => vi.restoreAllMocks())

  it('reads cookie by name', () => {
    document.cookie = 'coreman_csrf=tok123'
    expect(readCookie('coreman_csrf')).toBe('tok123')
    expect(readCookie('missing')).toBeNull()
  })

  it('unwraps envelope and maps errors', async () => {
    const resolved = { data: { code: 0, data: { ok: 1 } } } as AxiosResponse<Envelope<{ ok: number }>>
    await expect(call(Promise.resolve(resolved))).resolves.toEqual({ ok: 1 })
    const failure = Object.assign(new Error('boom'), {
      isAxiosError: true,
      response: { status: 401, data: { code: 401, message: '未登录或会话已过期' } },
    })
    await expect(call(Promise.reject(failure))).rejects.toMatchObject({ status: 401, code: 401, message: '未登录或会话已过期', errors: [] })
  })

  it('passes 422 field errors through ApiError and drops malformed entries', async () => {
    const failure = Object.assign(new Error('Request failed'), {
      isAxiosError: true,
      response: {
        status: 422,
        data: { code: 422, message: '参数校验失败', errors: [{ loc: ['body', 'name'], msg: 'Field required', type: 'missing' }, 'junk', { msg: 'no loc' }] },
      },
    })
    await expect(call(Promise.reject(failure))).rejects.toMatchObject({
      status: 422, code: 422, message: '参数校验失败', errors: [{ loc: ['body', 'name'], msg: 'Field required', type: 'missing' }],
    })
  })

  it('adds X-CSRF-Token on unsafe methods', async () => {
    document.cookie = 'coreman_csrf=tok456'
    const spy = vi.spyOn(http, 'post').mockResolvedValue({ data: { code: 0, data: null } })
    await api.logout()
    expect(spy).toHaveBeenCalledWith('/api/admin/auth/logout')
    const post = attachCsrf({ method: 'post', headers: new AxiosHeaders() } as InternalAxiosRequestConfig)
    expect(post.headers.get('X-CSRF-Token')).toBe('tok456')
    const get = attachCsrf({ method: 'get', headers: new AxiosHeaders() } as InternalAxiosRequestConfig)
    expect(get.headers.get('X-CSRF-Token')).toBeUndefined()
  })

  it('ApiError carries status and code', () => {
    const e = new ApiError(403, 403, 'CSRF 校验失败')
    expect(e).toBeInstanceOf(Error)
    expect(e.status).toBe(403)
    expect(e.errors).toEqual([])
  })

  it('calls unauthorized handler on 401 responses', async () => {
    const handler = vi.fn()
    setUnauthorizedHandler(handler)
    const rejected = { response: { status: 401, data: { code: 401, message: 'x' } }, config: { url: '/api/admin/users' } }
    await expect(onResponseError(rejected as unknown as AxiosError)).rejects.toBeTruthy()
    expect(handler).toHaveBeenCalledOnce()
    setUnauthorizedHandler(null)
  })
})

type Outcome = 'error' | 'timeout' | 'abort' | { status: number; body: string }

/**
 * 假 XHR：让真实的 http 实例按 axios 自己的规则产生断网、超时和各种应答，
 * 守的是用户真遇到时看到的文字，而不是手工拼出来的错误对象。
 */
function stubXhr(outcome: Outcome): void {
  class FakeXhr {
    status = 0
    statusText = ''
    responseText = ''
    onloadend: (() => void) | null = null
    onerror: (() => void) | null = null
    ontimeout: (() => void) | null = null
    onabort: (() => void) | null = null
    open = vi.fn()
    setRequestHeader = vi.fn()
    getAllResponseHeaders = () => ''
    send(): void {
      queueMicrotask(() => {
        if (outcome === 'error') this.onerror?.()
        else if (outcome === 'timeout') this.ontimeout?.()
        else if (outcome === 'abort') this.onabort?.()
        else {
          this.status = outcome.status
          this.responseText = outcome.body
          this.onloadend?.()
        }
      })
    }
  }
  vi.stubGlobal('XMLHttpRequest', FakeXhr)
}

async function failure(outcome: Outcome): Promise<ApiError> {
  stubXhr(outcome)
  return call(http.get('/api/admin/users')).then(() => { throw new Error('expected the call to fail') }, (e: ApiError) => e)
}

const NETWORK = '连不上服务，请检查网络后重试；一直不行请联系管理员。'
const TIMEOUT = '等了很久也没有收到回应。请稍后重试；如果刚才是在保存或提交，先刷新页面看看有没有生效。'
const SERVER = '服务暂时出了问题，请稍后重试；一直不行请联系管理员。'
const GATEWAY_PAGE = '<html><body><h1>502 Bad Gateway</h1></body></html>'

describe('errors without a usable server message', () => {
  afterEach(() => {
    vi.unstubAllGlobals()
    i18n.global.locale.value = 'zh'
  })

  // 以前这三种情况直接显示 axios 的英文说明：Network Error、timeout of 15000ms exceeded、
  // Request failed with status code 502。
  it('tells the user the service is unreachable when no response arrives', async () => {
    expect(await failure('error')).toMatchObject({ status: 0, code: 0, message: NETWORK })
  })

  it('tells the user the request timed out', async () => {
    expect(await failure('timeout')).toMatchObject({ status: 0, code: 0, message: TIMEOUT })
  })

  it('tells the user the service has a problem on a 5xx whose body is not the JSON envelope', async () => {
    expect(await failure({ status: 502, body: GATEWAY_PAGE })).toMatchObject({ status: 502, code: 502, message: SERVER })
    expect(await failure({ status: 503, body: '' })).toMatchObject({ status: 503, code: 503, message: SERVER })
  })

  it('follows the interface language', async () => {
    i18n.global.locale.value = 'en'
    expect((await failure('error')).message).toBe('Could not reach the service. Check your network and try again; if it keeps happening, contact your administrator.')
    expect((await failure('timeout')).message).toBe('The service took too long to respond. Try again in a moment; if you were saving or submitting something, refresh the page first to see whether it went through.')
    expect((await failure({ status: 502, body: GATEWAY_PAGE })).message).toBe('The service ran into a problem. Try again in a moment; if it keeps happening, contact your administrator.')
    i18n.global.locale.value = 'ja'
    expect((await failure('error')).message).toBe('サービスに接続できません。ネットワークを確認してもう一度お試しください。解決しない場合は管理者にお問い合わせください。')
    expect((await failure('timeout')).message).toBe('応答に時間がかかりすぎています。しばらくしてからもう一度お試しください。保存や送信の途中だった場合は、先にページを再読み込みして反映されているか確認してください。')
    expect((await failure({ status: 502, body: GATEWAY_PAGE })).message).toBe('サービスで問題が発生しました。しばらくしてからもう一度お試しください。解決しない場合は管理者にお問い合わせください。')
  })

  it('keeps the server message when a 5xx carries one', async () => {
    const body = JSON.stringify({ code: 500, message: '服务器内部错误' })
    expect(await failure({ status: 500, body })).toMatchObject({ status: 500, code: 500, message: '服务器内部错误' })
  })

  it('keeps the server message on a 4xx', async () => {
    const body = JSON.stringify({ code: 409, message: '机器人标识已存在' })
    expect(await failure({ status: 409, body })).toMatchObject({ status: 409, code: 409, message: '机器人标识已存在' })
  })

  // 页面跳转时浏览器会中止还没回来的请求，这不是超时，不能报成「等了很久」。
  it('does not report a request the browser aborted as a timeout', async () => {
    expect((await failure('abort')).message).not.toBe(TIMEOUT)
  })
})
