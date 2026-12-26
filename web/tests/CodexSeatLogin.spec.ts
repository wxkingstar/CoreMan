import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { createPinia, setActivePinia } from 'pinia'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { http } from '@/api/client'
import RuntimeSeatsDialog from '@/components/RuntimeSeatsDialog.vue'
import { i18n } from '@/i18n'

const CODE = 'T4RE-EK8H2'
const seat = (login: string, account = '') => ({ id: 'aaaaaaaaaaaa', label: '备用', account, login, active: false })
const first = { id: 'default', label: '', account: 'a@example.com', login: 'ready', active: true }

let wrapper: ReturnType<typeof mount> | undefined

// el-dialog 渲染到 body 下，元素都从 document 里找。
const q = <T extends Element = HTMLElement>(selector: string) => document.querySelector(selector) as T | null
async function click(selector: string) {
  q<HTMLButtonElement>(selector)!.click()
  await flushPromises()
}

/** 打开弹框并点「登录」；started 是服务端返回的登录信息。 */
async function openLogin(provider: string, started: Record<string, unknown>) {
  const post = vi.spyOn(http, 'post').mockImplementation(async (url: string) => ({
    data: { code: 0, data: url.endsWith('/login') ? started : { seats: [first, seat('ready', 'b@example.com')] } },
  }))
  const capabilities = { [provider]: { installed: true, login: 'ready', seat_switch_v1: true, seats: [first, seat('required')] } }
  wrapper = mount(RuntimeSeatsDialog, {
    props: { node: { id: 'n1', name: 'node-1', capabilities, backends: [] } as never, visible: true },
    global: { plugins: [ElementPlus, i18n] }, attachTo: document.body,
  })
  await flushPromises()
  await click('[data-test="login-aaaaaaaaaaaa"]')
  return post
}

describe('Codex seat sign-in', () => {
  beforeEach(() => { setActivePinia(createPinia()) })
  afterEach(() => {
    wrapper?.unmount()
    vi.restoreAllMocks()
  })

  it('shows the one-time code to type in the browser and asks for nothing back', async () => {
    const post = await openLogin('codex', { session_id: 's1', authorization_url: 'https://auth.example.com/codex/device', user_code: CODE, needs_code: false, expires_in: 900 })
    expect(post.mock.lastCall![0]).toMatch(/\/n1\/codex\/seats\/aaaaaaaaaaaa\/login$/)
    expect(q('[data-test="seat-login-link"]')!.getAttribute('href')).toBe('https://auth.example.com/codex/device')
    // 说明要讲清楚代码往哪填、多久过期。
    expect(document.body.textContent).toContain('输入下面的一次性代码')
    expect(document.body.textContent).toContain('15 分钟内有效')
    const row = q('[data-test="seat-user-code"]')
    expect(row?.textContent).toContain('一次性代码')
    expect(row?.textContent).toContain(CODE)
    expect(q('[data-test="seat-login-code"]')).toBeNull()

    // 浏览器里授权完直接点完成，不用填任何东西。
    const finish = q<HTMLButtonElement>('[data-test="seat-login-finish"]')!
    expect(finish.disabled).toBe(false)
    expect(finish.textContent).toContain('我已完成')
    await click('[data-test="seat-login-finish"]')
    expect(post.mock.lastCall![0]).toMatch(/\/n1\/codex\/seats\/aaaaaaaaaaaa\/login\/complete$/)
    expect(post.mock.lastCall![1]).toEqual({ session_id: 's1' })
    expect(q('[data-test="seats-codex"]')!.textContent).toContain('b@example.com')
  })

  it('leaves the one-time code out when the provider asks for a browser code instead', async () => {
    await openLogin('claude', { session_id: 's2', authorization_url: 'https://auth.example.com/authorize', user_code: '', needs_code: true, expires_in: 900 })
    expect(q('[data-test="seat-login-link"]')).not.toBeNull()
    expect(q('[data-test="seat-user-code"]')).toBeNull()
    expect(q('[data-test="seat-login-code"]')).not.toBeNull()
    expect(document.body.textContent).toContain('把页面上显示的认证码粘贴到下面')
    expect(document.body.textContent).not.toContain('输入下面的一次性代码')
    expect(q<HTMLButtonElement>('[data-test="seat-login-finish"]')!.disabled).toBe(true)
  })
})
