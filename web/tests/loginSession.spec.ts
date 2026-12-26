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

import { api, ApiError, type User } from '@/api/client'
import { onboarding } from '@/api/onboarding'
import { resetOnboardingCheck, router } from '@/router'
import { useAuthStore } from '@/stores/auth'

const user = (role: string): User => ({
  id: 'u1', login_name: 'demo', display_name: 'Demo', role, locale: 'zh',
  email: null, avatar_url: null, source: 'sync', team_id: null,
})

describe('login session', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    resetOnboardingCheck()
    vi.mocked(onboarding.status).mockReset()
  })

  // 收藏的登录页：已经登录的人不该看到登录框，以为自己掉线了。
  it('opens the home page instead of the login page for a signed-in user', async () => {
    vi.mocked(api.me).mockResolvedValue(user('member'))
    await router.push('/login?redirect=/bots')
    expect(router.currentRoute.value.fullPath).toBe('/')
    expect(router.currentRoute.value.name).toBe('home')
  })

  // 服务端还认这次登录：本地要是先忘了，刷新一下又会登录回来。
  it('keeps the user signed in when the server could not be reached to log out', async () => {
    const auth = useAuthStore()
    auth.user = user('member')
    const failure = new ApiError(0, 0, 'offline')
    vi.mocked(api.logout).mockRejectedValueOnce(failure)
    await expect(auth.logout()).rejects.toBe(failure)
    expect(auth.user?.id).toBe('u1')
  })

  it('forgets the user on logout even when the session has already expired', async () => {
    vi.mocked(api.me).mockResolvedValue(user('platform_admin'))
    vi.mocked(onboarding.status).mockResolvedValue({ completed_at: null } as never)
    await router.push('/bots')
    await router.push('/')
    expect(router.currentRoute.value.name).toBe('setup')

    const auth = useAuthStore()
    vi.mocked(api.logout).mockRejectedValueOnce(new ApiError(401, 401, 'expired'))
    await auth.logout()
    expect(auth.user).toBeNull()
    await router.push('/bots')
    expect(router.currentRoute.value.name).toBe('login')

    // 重新登录后照样要再查一次上手引导。
    auth.user = user('platform_admin')
    await router.push('/')
    expect(router.currentRoute.value.name).toBe('setup')
    expect(onboarding.status).toHaveBeenCalledTimes(2)
  })
})
