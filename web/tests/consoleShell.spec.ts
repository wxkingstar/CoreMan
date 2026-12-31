import { readFileSync } from 'node:fs'
import { flushPromises } from '@vue/test-utils'
import { AxiosError, type InternalAxiosRequestConfig } from 'axios'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type { App } from 'vue'

// 从 index.html 和它引入的启动文件开始跑整个管理台，只有网络是假的：装了哪些插件、挂在哪、顶栏按钮接没接上，只有这样才看得见。
const html = new DOMParser().parseFromString(readFileSync('index.html', 'utf8'), 'text/html')
type Reply = { status?: number, data?: unknown }
let server: Record<string, Reply>
let sent: string[]

const signedIn = (role: string): Reply => ({ data: {
  id: 'me', login_name: 'demo', display_name: 'Demo', role, locale: 'zh', email: null, avatar_url: null, source: 'sync', team_id: null,
} })

async function respond(config: InternalAxiosRequestConfig) {
  const request = `${(config.method ?? 'get').toUpperCase()} ${config.url}`
  sent.push(request)
  const { status = 200, data = null } = server[request] ?? { status: 404 }
  const response = { data: { code: status, data, message: `demo ${status}` }, status, statusText: '', headers: {}, config }
  if (status >= 400) throw new AxiosError(`demo ${status}`, undefined, config, null, response)
  return response
}

const one = (selector: string) => document.querySelector<HTMLElement>(selector)
const all = (selector: string) => Array.from(document.querySelectorAll<HTMLElement>(selector))
const textOf = (el: Element | null | undefined) => el?.textContent?.trim()
// 页面是按需加载的，慢机器上第一次打开要等一会儿。
const within = { timeout: 10_000 }
const messages = () => all('.el-message').map(textOf)

function closePage(): void {
  (one('#app') as (HTMLElement & { __vue_app__?: App }) | null)?.__vue_app__?.unmount()
  document.body.innerHTML = ''
  document.documentElement.className = ''
  document.documentElement.lang = ''
}

/** 打开一个地址。每次都重新加载全部模块，和浏览器打开或刷新页面一样。 */
async function open(path: string) {
  closePage()
  document.body.innerHTML = html.body.innerHTML
  window.history.replaceState(null, '', path)
  vi.resetModules()
  const { http } = await import('@/api/client')
  http.defaults.adapter = respond as never
  await import('@/main')
  const { router } = await import('@/router')
  // 不用 isReady：路由没装上时它永远不返回，等到超时也看不出原因。
  await vi.waitFor(() => expect(router.currentRoute.value.matched).not.toEqual([]), { ...within, interval: 5 })
  await flushPromises()
  return router
}

beforeEach(() => {
  sent = []
  server = {
    'GET /api/admin/auth/me': signedIn('member'),
    'POST /api/admin/auth/logout': {},
    'GET /api/auth/providers': { data: { wecom: false, feishu: false, password: true } },
    'GET /api/admin/work-tasks': { data: { items: [], counts: {}, needs_me: 0 } },
  }
  localStorage.clear()
  sessionStorage.clear()
})
afterEach(closePage)

describe('opening the console', () => {
  it('shows a working login page when nobody is signed in', async () => {
    server['GET /api/admin/auth/me'] = { status: 401 }
    const router = await open('/bots')
    // 用例里用 import 代替浏览器执行这个标签，所以要核对它指的就是同一个文件。
    expect(html.querySelector('script[type="module"]')?.getAttribute('src')).toBe('/src/main.ts')
    expect(router.currentRoute.value.fullPath).toBe('/login?redirect=/bots')
    // 按钮是组件库渲染的、文字是译好的：缺了组件库或语言包，这里就不成立。
    expect(textOf(one('#app .login-card button.el-button[data-test="submit"]'))).toBe('登录')
    expect(one('#app input[data-test="username"]')).not.toBeNull()
    expect(document.documentElement.lang).toBe('zh-CN')
  })

  it('opens in the language chosen last time', async () => {
    server['GET /api/admin/auth/me'] = { status: 401 }
    localStorage.setItem('coreman.locale', 'ja')
    await open('/login')
    expect(document.documentElement.lang).toBe('ja')
    expect(textOf(one('[data-test="submit"]'))).toBe('ログイン')
  })
})

describe('signing out', () => {
  // 只剩统一登录时登录页会自动跳去统一登录；退出后跳过去等于马上又登录回来。
  it('ends on the login page and stays there even when single sign-on is the only way in', async () => {
    server['GET /api/auth/providers'] = { data: { wecom: false, feishu: false, password: false, oidc: 'Demo SSO' } }
    const router = await open('/release-notes')
    one('[aria-label="退出登录"]')!.click()
    await vi.waitFor(() => expect(router.currentRoute.value.name).toBe('login'), within)
    await vi.waitFor(() => expect(one('.login-tools')).not.toBeNull(), within)
    await flushPromises()
    expect(sent).toContain('POST /api/admin/auth/logout')
    expect(router.currentRoute.value.query.logout).toBe('1')
    expect(one('[data-test="sso-only"]')).not.toBeNull()
    // 人已经退出：再去别的页面仍然停在登录页。
    await router.push('/release-notes')
    expect(router.currentRoute.value.name).toBe('login')
  })
})

// 窄屏下左侧菜单是隐藏的，这个抽屉是唯一的导航入口。
describe('navigation drawer on narrow screens', () => {
  const drawer = () => one('.el-drawer.mobile-navigation')
  const shown = () => !!drawer() && drawer()!.closest<HTMLElement>('.el-overlay')!.style.display !== 'none'

  async function openDrawer() {
    one('.mobile-toggle')!.click()
    await vi.waitFor(() => expect(shown()).toBe(true), within)
  }

  it('opens from the menu button and folds away after moving to another page', async () => {
    const router = await open('/nowhere')
    expect(shown()).toBe(false)
    await openDrawer()
    const entry = all('.mobile-navigation .el-menu-item').find(el => textOf(el) === '版本更新')
    entry!.click()
    await vi.waitFor(() => expect(router.currentRoute.value.path).toBe('/release-notes'), within)
    await vi.waitFor(() => expect(shown()).toBe(false), within)
  })

  it('folds away from its own close button without leaving the page', async () => {
    const router = await open('/nowhere')
    await openDrawer()
    one('.mobile-navigation [aria-label="关闭导航"]')!.click()
    await vi.waitFor(() => expect(shown()).toBe(false), within)
    expect(router.currentRoute.value.path).toBe('/nowhere')
  })
})

describe('jumping to a task', () => {
  const box = () => one('[data-test="task-jump-input"]')
  async function press(key: string, ctrlKey = false) {
    window.dispatchEvent(new KeyboardEvent('keydown', { key, ctrlKey }))
    await flushPromises()
  }

  it('opens from the search box in the header and from the shortcut on any page', async () => {
    await open('/nowhere')
    expect(box()).toBeNull()
    one('[data-test="task-search"]')!.click()
    await flushPromises()
    expect(box()).not.toBeNull()
    await press('Escape')
    expect(box()).toBeNull()
    await press('k', true)
    expect(box()).not.toBeNull()
  })

  it('is not offered before signing in', async () => {
    server['GET /api/admin/auth/me'] = { status: 401 }
    await open('/login')
    await press('k', true)
    expect(box()).toBeNull()
  })
})

// 任务列表和任务页在路由上登记过才会「回到原处」；位置怎么算见 usePageMemory.spec。
describe('going back and forth between tasks', () => {
  it('opens a task at the top and marks the row it was opened from after going back', async () => {
    server['GET /api/admin/work-tasks'] = { data: { items: [{ id: 7, code: 'T-7', title: '示例任务', status: 'todo', priority: 'normal' }], counts: {}, needs_me: 1 } }
    const scrollTo = vi.fn()
    vi.stubGlobal('scrollTo', scrollTo)
    try {
      const router = await open('/work-tasks')
      await vi.waitFor(() => expect(one('.tasks-table .el-table__row')).not.toBeNull(), within)
      // 打开列表本身也会滚到顶部，那一次不算。
      scrollTo.mockClear()
      one('.tasks-table .el-table__row strong')!.click()
      await vi.waitFor(() => expect(router.currentRoute.value.path).toBe('/work-tasks/T-7'), within)
      await vi.waitFor(() => expect(scrollTo).toHaveBeenCalledWith(expect.objectContaining({ top: 0 })), within)
      router.back()
      await vi.waitFor(() => expect(router.currentRoute.value.path).toBe('/work-tasks'), within)
      await vi.waitFor(() => expect(textOf(one('.cm-flash'))).toContain('T-7'), within)
    } finally {
      vi.unstubAllGlobals()
    }
  })
})

describe('dark mode', () => {
  const dark = () => document.documentElement.classList.contains('dark')
  const toggle = () => one('.header [aria-label="切换浅色 / 深色"]')!

  it('switches from the header and is remembered the next time the page opens', async () => {
    await open('/nowhere')
    expect(dark()).toBe(false)
    toggle().click()
    await flushPromises()
    expect(dark()).toBe(true)
    expect(toggle().getAttribute('aria-pressed')).toBe('true')
    await open('/nowhere')
    expect(dark()).toBe(true)
    expect(toggle().getAttribute('aria-pressed')).toBe('true')
    toggle().click()
    expect(dark()).toBe(false)
    await open('/nowhere')
    expect(dark()).toBe(false)
  })

  // 手机浏览器的地址栏颜色取自这个标签，跟着深浅色一起变才不会割裂。
  it('keeps the browser bar colour in step', async () => {
    document.head.insertAdjacentHTML('beforeend', '<meta name="theme-color" content=""><style data-test="theme">'
      + ':root { --cm-topbar: #ffffff } :root.dark { --cm-topbar: #101010 }</style>')
    const colour = () => one('meta[name="theme-color"]')!.getAttribute('content')
    try {
      await open('/nowhere')
      expect(colour()).toBe('#ffffff')
      toggle().click()
      await flushPromises()
      expect(colour()).toBe('#101010')
    } finally {
      for (const el of all('meta[name="theme-color"], style[data-test="theme"]')) el.remove()
    }
  })
})

describe('pages limited to some roles', () => {
  it('sends a member who opens a manager page back home with the reason', async () => {
    const router = await open('/settings')
    expect(router.currentRoute.value.name).toBe('home')
    expect(messages()).toContain('没有权限访问该页面')
  })

  // 初始设置不在菜单里，下面逐项对菜单的用例看不到它。
  it('keeps the first-run setup page to platform administrators', async () => {
    server['GET /api/admin/auth/me'] = signedIn('ai_committee')
    const router = await open('/setup')
    expect(router.currentRoute.value.name).toBe('home')
    expect(messages()).toContain('没有权限访问该页面')
  })

  it('lets an allowed role in', async () => {
    server['GET /api/admin/auth/me'] = signedIn('platform_admin')
    const router = await open('/settings')
    expect(router.currentRoute.value.name).toBe('settings')
    expect(one('.settings-view')).not.toBeNull()
    expect(messages()).not.toContain('没有权限访问该页面')
  })

  // 菜单和页面各写了一份角色限制：看得见就要进得去，进得去就要看得见。
  it.each(['member', 'team_lead', 'ai_committee', 'platform_admin'])('lists exactly the pages open to %s in the menu', async (role) => {
    server['GET /api/admin/auth/me'] = signedIn(role)
    // 知识库对成员开放后才列出来；没开放时进去也只有一句说明。
    server['GET /api/knowledge'] = { data: { open: true } }
    const router = await open('/nowhere')
    const { MENU } = await import('@/layouts/AdminLayout.vue')
    const { i18n } = await import('@/i18n')
    const pages = MENU.map(item => ({ label: i18n.global.t(`menu.${item.key}`), page: router.resolve(item.path) }))
    expect(pages.filter(({ page }) => page.name === 'not-found')).toEqual([])
    const allowed = pages.filter(({ page }) => !page.meta.roles || page.meta.roles.includes(role)).map(({ label }) => label)
    const listed = all('.desktop-nav .el-menu-item').map(textOf)
    expect(listed.sort()).toEqual([i18n.global.t('menu.home'), ...allowed].sort())
  })
})
