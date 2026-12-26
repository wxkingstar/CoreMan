import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

vi.mock('@/api/admin', () => ({ auth: { feishuQr: vi.fn(), wecomQr: vi.fn() } }))
interface Panel { state: string; removed: boolean; confirm: (code: string) => void }
const wecom = vi.hoisted(() => ({ panels: [] as Panel[], broken: false }))
vi.mock('@wecom/jssdk', () => ({
  createWWLoginPanel: (options: { params: { state: string }; onLoginSuccess: (r: { code: string }) => void }) => {
    if (wecom.broken) throw new Error('panel failed')
    const panel: Panel = { state: options.params.state, removed: false, confirm: (code) => options.onLoginSuccess({ code }) }
    wecom.panels.push(panel)
    return { unmount: () => { panel.removed = true } }
  },
  WWLoginType: {}, WWLoginRedirectType: {}, WWLoginPanelSizeType: {}, WWLoginLangType: {}, ColorScheme: {},
}))

import { auth as authApi } from '@/api/admin'
import LoginScan, { type ScanPlatform } from '@/components/LoginScan.vue'
import { i18n } from '@/i18n'

const t = i18n.global.t
const MINUTE = 60_000
const goto = (n: number) => `https://passport.feishu.cn/suite/passport/oauth/authorize?state=s${n}`
const wecomParams = (n: number) => ({ appid: 'ww1', agentid: '1000002', redirect_uri: 'https://example.com/callback', state: `w${n}` })

let wrapper: VueWrapper
async function render(platform: ScanPlatform) {
  wrapper = mount(LoginScan, { props: { platform, redirect: '/bots' }, attachTo: document.body, global: { plugins: [ElementPlus, i18n] } })
  await settle()
}
/** 企微登录组件是动态加载的，等的不只是一轮微任务；只有定时器用假时钟，这里照常等到完成。 */
const settle = async () => { await vi.dynamicImportSettled(); await flushPromises() }
const wait = async (minutes: number) => { await vi.advanceTimersByTimeAsync(minutes * MINUTE); await settle() }
const qr = () => wrapper.find('[data-test="feishu-qr"]')
/** 二维码 iframe 地址里带的登录凭据。 */
const shown = () => new URL(qr().attributes('src')!).searchParams.get('goto')
const failed = () => wrapper.text().includes(t('login.scanFailed'))
const retry = async () => { await wrapper.get('[data-test="scan-retry"]').trigger('click'); await settle() }

beforeEach(() => {
  let issued = 0
  vi.mocked(authApi.feishuQr).mockReset().mockImplementation(async () => ({ goto: goto(++issued) }))
  vi.mocked(authApi.wecomQr).mockReset().mockImplementation(async () => wecomParams(++issued))
  Object.assign(wecom, { panels: [], broken: false })
  vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
})
afterEach(() => { wrapper.unmount(); vi.useRealTimers(); vi.unstubAllGlobals() })

describe('sign-in QR code', () => {
  // 登录凭据 10 分钟过期：页面一直开着，也要总是一张还能用的码，又不能换得太勤打断正在扫的人。
  it('replaces the Feishu code before it expires, for as long as the page stays open', async () => {
    await render('feishu')
    expect(shown()).toBe(goto(1))
    await wait(8)
    expect(shown()).toBe(goto(1))
    await wait(1.9)
    expect(shown()).toBe(goto(2))
    await wait(9.9)
    expect(shown()).toBe(goto(3))
    expect(wrapper.get('[data-test="scan-status"]').text()).toBe(t('login.scanWaiting'))
    expect(authApi.feishuQr).toHaveBeenCalledWith('/bots')
  })

  it('stops asking for new codes after leaving the page', async () => {
    await render('feishu')
    wrapper.unmount()
    await vi.advanceTimersByTimeAsync(30 * MINUTE)
    expect(authApi.feishuQr).toHaveBeenCalledTimes(1)
  })

  it('does not start renewing when the page was left before the first code arrived', async () => {
    let arrive!: (qr: { goto: string }) => void
    vi.mocked(authApi.feishuQr).mockReturnValueOnce(new Promise((resolve) => { arrive = resolve }))
    await render('feishu')
    wrapper.unmount()
    arrive({ goto: goto(1) }); await settle()
    await vi.advanceTimersByTimeAsync(30 * MINUTE)
    expect(authApi.feishuQr).toHaveBeenCalledTimes(1)
  })

  it('swaps the WeCom panel for a fresh one and signs in with the new state', async () => {
    const assign = vi.fn()
    vi.stubGlobal('location', { ...window.location, assign })
    await render('wecom')
    await wait(9.9)
    expect(wecom.panels.map(({ state, removed }) => [state, removed])).toEqual([['w1', true], ['w2', false]])
    wecom.panels[1].confirm('c1')
    expect(assign).toHaveBeenCalledWith('/api/auth/wecom/callback?code=c1&state=w2')
    wrapper.unmount()
    expect(wecom.panels.map((panel) => panel.removed)).toEqual([true, true])
  })

  it('says the Feishu code could not be loaded and loads it on retry', async () => {
    vi.mocked(authApi.feishuQr).mockRejectedValueOnce(new Error('offline'))
    await render('feishu')
    expect(failed()).toBe(true)
    expect(qr().exists()).toBe(false)
    // 没有码可扫，就不能再写「等待扫码」。
    expect(wrapper.find('[data-test="scan-status"]').exists()).toBe(false)
    let arrive!: (qr: { goto: string }) => void
    vi.mocked(authApi.feishuQr).mockReturnValueOnce(new Promise((resolve) => { arrive = resolve }))
    await retry()
    // 正在重取：失败说明先收起来，看得出点了有反应。
    expect(failed()).toBe(false)
    expect(qr().exists()).toBe(false)
    arrive({ goto: goto(1) }); await settle()
    expect(failed()).toBe(false)
    expect(shown()).toBe(goto(1))
    expect(wrapper.get('[data-test="scan-status"]').text()).toBe(t('login.scanWaiting'))
  })

  it('says so when a code cannot be renewed, instead of leaving the expired one up', async () => {
    await render('feishu')
    vi.mocked(authApi.feishuQr).mockRejectedValueOnce(new Error('offline'))
    await wait(9.9)
    expect(failed()).toBe(true)
    await retry()
    expect(failed()).toBe(false)
    expect(shown()).toBe(goto(2))
  })

  it('offers a retry when the WeCom code or its panel cannot be loaded', async () => {
    vi.mocked(authApi.wecomQr).mockRejectedValueOnce(new Error('offline'))
    wecom.broken = true
    await render('wecom')
    expect(failed()).toBe(true)
    // 这次取到了参数，但登录组件自己起不来。
    await retry()
    expect(failed()).toBe(true)
    wecom.broken = false
    await retry()
    expect(failed()).toBe(false)
    expect(wecom.panels.map((panel) => panel.state)).toEqual(['w2'])
  })
})
