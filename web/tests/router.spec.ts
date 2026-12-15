import { flushPromises } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { beforeEach, describe, expect, it, vi } from 'vitest'

vi.mock('@/api/client', () => ({
  api: { me: vi.fn(), bootstrapLogin: vi.fn(), logout: vi.fn() },
  ApiError: class ApiError extends Error {
    constructor(public status: number, public code: number, message: string) { super(message) }
  },
  setUnauthorizedHandler: vi.fn(),
}))
vi.mock('@/api/onboarding', () => ({ onboarding: { status: vi.fn() } }))

import { ElMessageBox } from 'element-plus'
import { isNavigationFailure, NavigationFailureType } from 'vue-router'
import { api, ApiError, setUnauthorizedHandler } from '@/api/client'
import { onboarding } from '@/api/onboarding'
import { i18n } from '@/i18n'
import { resetOnboardingCheck, router } from '@/router'
import { useAuthStore } from '@/stores/auth'

// router/index.ts 在模块加载时把回调注册进 setUnauthorizedHandler 这个 mock；
// 由于上面对 @/router 的静态 import 已经触发过一次模块求值，这里可以直接取出该回调来单独测试。
const handler = vi.mocked(setUnauthorizedHandler).mock.calls[0][0]!

describe('router guard', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    vi.spyOn(console, 'error').mockImplementation(() => {})
    resetOnboardingCheck()
    vi.mocked(onboarding.status).mockReset()
  })

  // 必须放在本文件最先执行的两个用例：断言依赖 router 仍处于模块加载后的初始 START_LOCATION（fullPath '/'），
  // 尚未被其它用例的 router.push 改动过。
  it('unauthorized handler is a no-op before the initial fetchMe completes', async () => {
    expect(() => handler()).not.toThrow()
    await flushPromises()
    expect(router.currentRoute.value.fullPath).toBe('/')
  })

  it('initial navigation to /login?error=… keeps the error query even when the 401 fires mid-guard', async () => {
    // 模拟拦截器在守卫等待 fetchMe 期间同步触发 401 回调：此时 auth.loaded 仍是 false，
    // 且原始导航（/login?error=user_not_found）尚未提交。
    vi.mocked(api.me).mockImplementationOnce(() => {
      handler()
      return Promise.reject(new ApiError(401, 401, 'unauthorized'))
    })
    await router.push('/login?error=user_not_found')
    await router.isReady()
    await flushPromises()
    expect(router.currentRoute.value.name).toBe('login')
    expect(router.currentRoute.value.query.error).toBe('user_not_found')
  })

  it('redirects to login with redirect query when /me answers 401', async () => {
    vi.mocked(api.me).mockRejectedValueOnce(new ApiError(401, 401, 'unauthorized'))
    await router.push('/bots')
    expect(router.currentRoute.value.name).toBe('login')
    expect(router.currentRoute.value.query.redirect).toBe('/bots')
    expect(useAuthStore().loaded).toBe(true)
  })

  // 后端 5xx 或网络不通不等于未登录：不跳登录页，停在原地说明；登录态仍算未知，下次导航重新探测。
  it('stays on the current page and explains instead of going to login when /me fails with 5xx or a network error', async () => {
    const alert = vi.spyOn(ElMessageBox, 'alert').mockReturnValue(new Promise(() => {}) as never)
    vi.mocked(api.me).mockResolvedValueOnce({ id: 'u1', role: 'member' } as never)
    await router.push('/bots')
    expect(router.currentRoute.value.name).toBe('bots')
    const auth = useAuthStore()
    for (const error of [new ApiError(503, 503, 'Service Unavailable'), new ApiError(0, 0, 'Network Error')]) {
      // 相当于重新打开页面后的第一次探测：登录态未知。
      auth.$reset()
      alert.mockClear()
      vi.mocked(api.me).mockRejectedValueOnce(error)
      const failure = await router.push('/skills')
      expect(isNavigationFailure(failure, NavigationFailureType.aborted)).toBe(true)
      expect(router.currentRoute.value.fullPath).toBe('/bots')
      expect(alert).toHaveBeenCalledTimes(1)
      expect(alert.mock.calls[0].slice(0, 2)).toEqual([i18n.global.t('common.serviceUnavailableHint'), i18n.global.t('common.serviceUnavailable')])
      expect(auth.loaded).toBe(false)
    }
    alert.mockRestore()
  })

  // 提示不能关掉（没有页面可回），唯一的按钮是重试：整页重新加载。
  it('shows a notice whose only button reloads the page when /me fails with a server error', async () => {
    const reload = vi.fn()
    const location = vi.spyOn(window, 'location', 'get').mockReturnValue({ ...window.location, reload })
    vi.mocked(api.me).mockRejectedValueOnce(new ApiError(502, 502, 'Bad Gateway'))
    await router.push('/skills')
    await flushPromises()
    const box = document.body.querySelector('.el-message-box')!
    expect(box.textContent).toContain(i18n.global.t('common.serviceUnavailable'))
    expect(box.textContent).toContain(i18n.global.t('common.serviceUnavailableHint'))
    expect(box.querySelector('.el-message-box__headerbtn')).toBeNull()
    const buttons = [...box.querySelectorAll('button')].filter(button => button.style.display !== 'none')
    expect(buttons.map(button => button.textContent?.trim())).toEqual([i18n.global.t('workspace.retry')])
    expect(reload).not.toHaveBeenCalled()
    buttons[0].click()
    await flushPromises()
    expect(reload).toHaveBeenCalledTimes(1)
    location.mockRestore()
  })

  it('unauthorized handler is a no-op when already on the login route', async () => {
    vi.mocked(api.me).mockRejectedValueOnce(new ApiError(401, 401, 'unauthorized'))
    await router.push('/login')
    await router.isReady()
    expect(router.currentRoute.value.name).toBe('login')
    expect(() => handler()).not.toThrow()
    await flushPromises()
    expect(router.currentRoute.value.name).toBe('login')
  })

  it('unauthorized handler logs out and redirects to login with the previous path as redirect query', async () => {
    vi.mocked(api.me).mockResolvedValueOnce({
      id: 'u1', login_name: 'admin', display_name: 'Admin', role: 'platform_admin', locale: 'zh',
      email: null, avatar_url: null, source: 'bootstrap', team_id: null,
    })
    await router.push('/')
    await router.isReady()
    const auth = useAuthStore()
    expect(auth.user).not.toBeNull()
    const previousFullPath = router.currentRoute.value.fullPath

    handler()
    await flushPromises()

    expect(auth.user).toBeNull()
    expect(router.currentRoute.value.name).toBe('login')
    expect(router.currentRoute.value.query.redirect).toBe(previousFullPath)
  })

  // 旧的 relay 管理页已删除；/relays 书签继续落到运行时管理页。
  it('redirects the retired /relays page to the runtime page', async () => {
    vi.mocked(api.me).mockResolvedValueOnce({
      id: 'u1', login_name: 'admin', display_name: 'Admin', role: 'platform_admin', locale: 'zh',
      email: null, avatar_url: null, source: 'bootstrap', team_id: null,
    })
    await router.push('/relays')
    await router.isReady()
    expect(router.currentRoute.value.fullPath).toBe('/runtimes')
    expect(router.currentRoute.value.name).toBe('relays')
  })

  // 发布后旧分片 404：整页跳到目标地址拿新版本，同一目标短时间内不重复重载。
  it('reloads the target page once when a lazy route chunk fails to load', async () => {
    const assign = vi.fn()
    vi.spyOn(window, 'location', 'get').mockReturnValue({ ...window.location, assign })
    sessionStorage.clear()
    vi.mocked(api.me).mockResolvedValue({
      id: 'u1', login_name: 'admin', display_name: 'Admin', role: 'platform_admin', locale: 'zh',
      email: null, avatar_url: null, source: 'bootstrap', team_id: null,
    })
    router.addRoute({
      path: '/stale-chunk',
      component: () => Promise.reject(new TypeError('Failed to fetch dynamically imported module: /assets/Stale-abc.js')),
    })
    await expect(router.push('/stale-chunk')).rejects.toThrow('dynamically imported module')
    expect(assign).toHaveBeenCalledWith('/stale-chunk')

    await expect(router.push('/stale-chunk')).rejects.toThrow('dynamically imported module')
    expect(assign).toHaveBeenCalledTimes(1)
    vi.mocked(api.me).mockReset()
    vi.restoreAllMocks()
  })

  it('sends a platform admin with unfinished onboarding to setup', async () => {
    vi.mocked(api.me).mockResolvedValue({ id: 'a', role: 'platform_admin' } as never)
    vi.mocked(onboarding.status).mockResolvedValue({ completed_at: null } as never)
    await router.push('/bots')
    await router.push('/')
    expect(router.currentRoute.value.name).toBe('setup')
  })

  it('keeps a platform admin on home after onboarding', async () => {
    vi.mocked(api.me).mockResolvedValue({ id: 'a', role: 'platform_admin' } as never)
    vi.mocked(onboarding.status).mockResolvedValue({ completed_at: '2026-12-01T00:00:00+00:00' } as never)
    await router.push('/bots')
    await router.push('/')
    expect(router.currentRoute.value.name).toBe('home')
  })

  it('does not redirect when the onboarding status cannot be read', async () => {
    vi.mocked(api.me).mockResolvedValue({ id: 'a', role: 'platform_admin' } as never)
    vi.mocked(onboarding.status).mockRejectedValue(new Error('down'))
    await router.push('/bots')
    await router.push('/')
    expect(router.currentRoute.value.name).toBe('home')
  })

  it('checks onboarding again after logout', async () => {
    vi.mocked(api.me).mockResolvedValue({ id: 'a', role: 'platform_admin' } as never)
    vi.mocked(onboarding.status).mockResolvedValue({ completed_at: null } as never)
    await router.push('/bots')
    await router.push('/')
    expect(router.currentRoute.value.name).toBe('setup')
    await router.push('/')
    expect(router.currentRoute.value.name).toBe('home')
    expect(onboarding.status).toHaveBeenCalledTimes(1)
    vi.mocked(api.logout).mockResolvedValueOnce(null as never)
    await useAuthStore().logout()
    useAuthStore().user = { id: 'a', role: 'platform_admin' } as never
    await router.push('/bots')
    await router.push('/')
    expect(router.currentRoute.value.name).toBe('setup')
    expect(onboarding.status).toHaveBeenCalledTimes(2)
  })

  it('never checks onboarding for members', async () => {
    vi.mocked(api.me).mockResolvedValue({ id: 'm', role: 'member' } as never)
    await router.push('/bots')
    await router.push('/')
    expect(onboarding.status).not.toHaveBeenCalled()
    expect(router.currentRoute.value.name).toBe('home')
  })
})
