import axios, { AxiosError, type AxiosResponse, type InternalAxiosRequestConfig } from 'axios'
import { i18n } from '@/i18n'

export interface User {
  id: string
  login_name: string | null
  display_name: string
  role: string
  locale: string
  email: string | null
  avatar_url: string | null
  source: 'sync' | 'bootstrap' | 'manual' | 'service'
  team_id: string | null
}

export interface Envelope<T> {
  code: number
  data: T
  message?: string
}

/** 422 字段级明细：后端只回 loc/msg/type 三个键（`coreman/api/errors.py::safe_validation_errors`）。 */
export interface FieldError {
  loc: (string | number)[]
  msg: string
  type: string
}

export class ApiError extends Error {
  constructor(public status: number, public code: number, message: string, public errors: FieldError[] = []) {
    super(message)
    this.name = 'ApiError'
  }
}

function fieldErrorsOf(raw: unknown): FieldError[] {
  if (!Array.isArray(raw)) return []
  return raw.filter((item): item is FieldError =>
    !!item && typeof item === 'object' && Array.isArray((item as FieldError).loc) && typeof (item as FieldError).msg === 'string')
}

export function readCookie(name: string): string | null {
  const m = document.cookie.match(new RegExp('(?:^|; )' + name.replace(/[.*+?^${}()|[\]\\]/g, '\\$&') + '=([^;]*)'))
  return m ? decodeURIComponent(m[1]) : null
}

// clarifyTimeoutError：超时单独报 ETIMEDOUT；不开的话它和浏览器中止请求（如页面跳转）共用 ECONNABORTED，分不出来。
export const http = axios.create({ baseURL: '/', withCredentials: true, timeout: 15000, transitional: { clarifyTimeoutError: true } })

export function attachCsrf(cfg: InternalAxiosRequestConfig): InternalAxiosRequestConfig {
  const method = (cfg.method ?? 'get').toUpperCase()
  if (!['GET', 'HEAD', 'OPTIONS'].includes(method)) {
    const token = readCookie('coreman_csrf')
    if (token) cfg.headers.set('X-CSRF-Token', token)
  }
  return cfg
}

http.interceptors.request.use(attachCsrf)

const LOGOUT_URL = '/api/admin/auth/logout'
let onUnauthorized: (() => void) | null = null

export function setUnauthorizedHandler(fn: (() => void) | null): void {
  onUnauthorized = fn
}

export function onResponseError(error: AxiosError): Promise<never> {
  // 点退出时登录已过期：由退出流程自己去登录页并带上退出标记，这里不抢先跳。
  const signingOut = error.config?.url === LOGOUT_URL
  if (error.response?.status === 401 && onUnauthorized && !signingOut) onUnauthorized()
  return Promise.reject(error)
}

http.interceptors.response.use((res) => res, onResponseError)

/**
 * 应答里没有后端 message 时给用户看的话：连不上、超时、5xx（网关的报错页或空应答）换成当前界面语言的一句，
 * 不把 axios 的英文说明（Network Error 之类）直接显示出来；其余情况沿用 axios 的说明。
 */
function fallbackMessage(err: AxiosError, status: number): string {
  const t = i18n.global.t
  if (err.code === AxiosError.ERR_NETWORK) return t('requestError.network')
  if (err.code === AxiosError.ETIMEDOUT) return t('requestError.timeout')
  if (status >= 500) return t('requestError.server')
  return err.message
}

type Failure = { code?: number; message?: string; errors?: unknown }

function toApiError(e: unknown, data?: Failure | null): ApiError {
  const err = e as AxiosError
  const status = err.response?.status ?? 0
  return new ApiError(status, data?.code ?? status, data?.message ?? fallbackMessage(err, status), fieldErrorsOf(data?.errors))
}

export async function call<T>(promise: Promise<AxiosResponse<Envelope<T>>>): Promise<T> {
  try {
    const res = await promise
    return res.data.data
  } catch (e) {
    throw toApiError(e, (e as AxiosError<Failure>).response?.data)
  }
}

/**
 * 成功时返回文件或纯文本、不带信封的接口。失败时后端照样返回带说明的 JSON，
 * 只是按请求的 responseType 成了 Blob 或字符串，要自己解开；解不开的（网关的报错页）按没有说明处理。
 */
export async function callRaw<T extends Blob | string>(promise: Promise<AxiosResponse<T>>): Promise<T> {
  try {
    return (await promise).data
  } catch (e) {
    const raw = (e as AxiosError<Blob | string>).response?.data
    let data: Failure | null = null
    try { data = JSON.parse(raw instanceof Blob ? await raw.text() : raw ?? '') as Failure } catch { /* 不是 JSON */ }
    throw toApiError(e, data)
  }
}

export const api = {
  me: () => call<User>(http.get('/api/admin/auth/me')),
  bootstrapLogin: (username: string, password: string) =>
    call<{ user: User }>(http.post('/api/auth/bootstrap', { username, password })),
  logout: () => call<null>(http.post(LOGOUT_URL)),
}
