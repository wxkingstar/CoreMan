import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import ElementPlus, { ElMessage } from 'element-plus'
import { createPinia, setActivePinia } from 'pinia'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { createMemoryHistory, createRouter } from 'vue-router'

vi.mock('@/api/client', async (original) => ({
  ...(await original<typeof import('@/api/client')>()),
  api: { me: vi.fn(), bootstrapLogin: vi.fn(), logout: vi.fn() },
}))
vi.mock('@/api/admin', () => ({ auth: { providers: vi.fn(), feishuQr: vi.fn(), wecomQr: vi.fn() } }))

import { auth as authApi } from '@/api/admin'
import { api, ApiError } from '@/api/client'
import { i18n } from '@/i18n'
import LoginView from '@/views/LoginView.vue'

const ssoOnly = { wecom: false, feishu: false, password: false, oidc: '统一登录' }
const assign = vi.fn()
let wrapper: VueWrapper

async function open(path: string) {
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [{ path: '/login', component: LoginView }, { path: '/:p(.*)*', component: { template: '<div />' } }],
  })
  await router.push(path)
  wrapper = mount(LoginView, { attachTo: document.body, global: { plugins: [ElementPlus, i18n, router] } })
  await flushPromises()
  return router
}

beforeEach(() => {
  setActivePinia(createPinia())
  localStorage.clear(); sessionStorage.clear()
  assign.mockReset()
  vi.stubGlobal('location', { ...window.location, assign })
  vi.mocked(api.bootstrapLogin).mockReset()
  vi.mocked(authApi.providers).mockReset().mockResolvedValue({ wecom: false, feishu: false })
  vi.mocked(authApi.feishuQr).mockReset().mockResolvedValue({ goto: 'https://passport.feishu.cn/authorize?state=s1' })
})
afterEach(() => { wrapper.unmount(); ElMessage.closeAll(); document.body.innerHTML = ''; vi.useRealTimers(); vi.unstubAllGlobals() })

describe('password sign-in that fails', () => {
  it.each([
    ['the reason from the server', new ApiError(401, 401, '账号或密码错误'), '账号或密码错误'],
    ['a general notice when there is no reason', new Error(''), '登录失败'],
  ])('shows %s, stays on the page and can be tried again', async (_name, failure, text) => {
    const router = await open('/login?redirect=%2Fbots')
    await wrapper.get('[data-test="username"]').setValue('admin')
    await wrapper.get('[data-test="password"]').setValue('wrong')
    vi.mocked(api.bootstrapLogin).mockRejectedValueOnce(failure)
    const submit = wrapper.get('[data-test="submit"]')
    await submit.trigger('click'); await flushPromises()
    expect(document.body.querySelector('.el-message--error')?.textContent).toContain(text)
    expect(router.currentRoute.value.path).toBe('/login')
    expect(assign).not.toHaveBeenCalled()
    expect(submit.classes()).not.toContain('is-loading')

    vi.mocked(api.bootstrapLogin).mockResolvedValueOnce({ user: { id: 'u' } } as never)
    await wrapper.get('[data-test="password"]').setValue('right')
    await submit.trigger('click'); await flushPromises()
    expect(api.bootstrapLogin).toHaveBeenLastCalledWith('admin', 'right')
    expect(router.currentRoute.value.path).toBe('/bots')
  })
})

describe('when single sign-on is the only way in', () => {
  // 登录成功但 cookie 没存上时会马上退回来：第二次得停住，否则浏览器在两边无限来回。
  it('goes there by itself once, stops when sent straight back, and tries again later', async () => {
    vi.useFakeTimers({ now: Date.parse('2026-11-10T08:00:00Z'), toFake: ['Date'] })
    vi.mocked(authApi.providers).mockResolvedValue(ssoOnly)
    await open('/login?redirect=%2Fbots')
    expect(assign.mock.calls).toEqual([['/api/auth/oidc/start?redirect=%2Fbots']])
    wrapper.unmount()

    vi.setSystemTime(Date.now() + 3_000)
    await open('/login?redirect=%2Fbots')
    expect(assign).toHaveBeenCalledTimes(1)
    expect(wrapper.get('[data-test="sso-only"]').text()).toContain('使用 统一登录 登录')
    wrapper.unmount()

    vi.setSystemTime(Date.now() + 60_000)
    await open('/login?redirect=%2Fbots')
    expect(assign).toHaveBeenCalledTimes(2)
  })
})

describe('sent back with an error code', () => {
  // 三个登录回调会带回来的全部错误码：漏一个，人被退回登录页却看不到原因。
  it.each([
    'invalid_state', 'code_replayed', 'wecom_error', 'feishu_error', 'feishu_not_configured', 'not_member',
    'user_not_found', 'user_disabled', 'rate_limited', 'wecom_not_configured', 'oidc_error', 'oidc_not_configured',
  ])('explains %s in words', async (code) => {
    await open(`/login?error=${code}`)
    const text = wrapper.get('.login-alert').text()
    expect(i18n.global.te(`login.errors.${code}`)).toBe(true)
    expect(text).toBe(i18n.global.t(`login.errors.${code}`))
    expect(text).not.toContain(code)
  })

  it('shows nothing for a code it does not know', async () => {
    await open('/login?error=something_else')
    expect(wrapper.find('.login-alert').exists()).toBe(false)
  })
})

describe('where to go after signing in', () => {
  it.each([
    ['/login?redirect=%2Fbots%3Ftab%3Dlogs', '/bots?tab=logs'],
    ['/login?redirect=evil.example.com', '/'],
    ['/login?redirect=https%3A%2F%2Fevil.example.com%2F', '/'],
    ['/login?redirect=%2Fa&redirect=%2Fb', '/'],
    ['/login', '/'],
  ])('asks for a code with an in-site target: %s', async (path, target) => {
    vi.mocked(authApi.providers).mockResolvedValue({ wecom: false, feishu: true })
    await open(path)
    expect(vi.mocked(authApi.feishuQr).mock.calls).toEqual([[target]])
  })

  // 不经过二维码、直接跳走的三种登录，也不能把站外地址带过去。
  it.each([
    ['single sign-on', ssoOnly, '', '/api/auth/oidc/start?redirect='],
    ['the Feishu client', { wecom: false, feishu: true }, 'Lark/7.0', '/api/auth/feishu/start?redirect='],
    ['the WeCom client', { wecom: true, feishu: false }, 'wxwork/4.1', '/api/auth/wecom/start?mode=oauth&redirect='],
  ])('only takes an in-site target along when leaving for %s', async (_name, providers, userAgent, start) => {
    vi.stubGlobal('navigator', { ...navigator, userAgent })
    vi.mocked(authApi.providers).mockResolvedValue(providers)
    await open('/login?redirect=https%3A%2F%2Fevil.example.com%2F')
    wrapper.unmount(); sessionStorage.clear()
    await open('/login?redirect=%2Fbots%3Ftab%3Dlogs')
    expect(assign.mock.calls).toEqual([[`${start}%2F`], [`${start}%2Fbots%3Ftab%3Dlogs`]])
  })
})
