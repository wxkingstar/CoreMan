import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { defineComponent, ref } from 'vue'
import { createRouter, createWebHistory, type Router } from 'vue-router'

/**
 * jsdom 不排版，这里给它一个假的窗口：页面多高、滚到哪、每一行在页面的什么位置都由用例定
 * （同一件事列出两次时，第二行写成 T-20#2），
 * 滚动和真浏览器一样会被页面高度截短，页面变高时通知正在观察的人。
 */
const VIEWPORT = 800
let page: { height: number, scrollY: number, rows: Record<string, number> }
let observers: Set<() => void>

function scrollTo(left: number | ScrollToOptions, top?: number): void {
  const target = typeof left === 'number' ? top : left.top
  if (target !== undefined) page.scrollY = Math.min(Math.max(target, 0), page.height - VIEWPORT)
}
function grow(height: number): void {
  page.height = height
  for (const notify of observers) notify()
}

let router: Router
let wrapper: VueWrapper
let contentReady: () => void

/** 打开一个地址，等于浏览器重新加载：模块全新，`navigation` 是浏览器报的导航类型。 */
async function open(path: string | null, navigation: NavigationTimingType = 'navigate') {
  vi.resetModules()
  vi.spyOn(performance, 'getEntriesByType').mockReturnValue([{ type: navigation } as unknown as PerformanceEntry])
  const { installPageMemory, pageScrollBehavior, usePageMemory } = await import('@/composables/usePageMemory')
  const List = defineComponent({
    setup() {
      const loaded = ref(1)
      const memory = usePageMemory(() => ({ loaded: loaded.value }))
      const saved = memory.recall()
      if (saved) loaded.value = saved.loaded
      contentReady = memory.ready
      return { loaded, keys: Object.keys(page.rows) }
    },
    template: `<button data-test="more" @click="loaded += 1">{{ loaded }}</button>
      <router-link v-for="key in keys" :key="key" :data-row="key" :data-back-key="key.split('#')[0]" :to="'/tasks/' + key.split('#')[0]">{{ key }}</router-link>`,
  })
  const plain = { template: '<div />' }
  if (path !== null) window.history.replaceState(null, '', path)
  router = createRouter({
    history: createWebHistory(),
    scrollBehavior: pageScrollBehavior(['list', 'task']),
    routes: [
      { path: '/tasks', name: 'list', component: List },
      { path: '/tasks/:code', name: 'task', component: plain },
      { path: '/other', name: 'other', component: plain },
    ],
  })
  installPageMemory(router)
  wrapper = mount({ template: '<router-view />' }, { global: { plugins: [router] }, attachTo: document.body })
  await router.isReady()
  await flushPromises()
}

const loaded = () => wrapper.get('[data-test="more"]').text()

async function click(key: string) {
  await wrapper.get(`[data-row="${key}"]`).trigger('click')
  await flushPromises()
}

/** 时间往前走：从这以后页面自己的定时器都由用例控制。 */
async function pass(ms: number) {
  if (!vi.isFakeTimers()) vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
  await vi.advanceTimersByTimeAsync(ms)
  await flushPromises()
}

/** 列表的内容取回来并画好了。 */
async function showContent() {
  await pass(0)
  contentReady()
  await pass(100)
}

/** 按浏览器的返回。jsdom 的回退也排在定时器里，所以先接管时间再走一步。 */
async function back() {
  await pass(0)
  window.history.back()
  await pass(1)
}

beforeEach(() => {
  page = { height: 5000, scrollY: 0, rows: { 'T-1': 100, 'T-20': 2000 } }
  observers = new Set()
  sessionStorage.clear()
  vi.stubGlobal('scrollTo', scrollTo)
  vi.spyOn(window, 'scrollY', 'get').mockImplementation(() => page.scrollY)
  vi.spyOn(Element.prototype, 'getBoundingClientRect').mockImplementation(function (this: Element) {
    const top = page.rows[this.getAttribute('data-row') ?? ''] ?? 0
    return { top: top - page.scrollY } as DOMRect
  })
  vi.stubGlobal('ResizeObserver', class {
    constructor(private notify: () => void) {}
    observe() { observers.add(this.notify) }
    disconnect() { observers.delete(this.notify) }
  })
})
afterEach(() => {
  wrapper.unmount()
  router.options.history.destroy()
  vi.useRealTimers()
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
})

/** 列表多加载一屏、往下滚，再点开 T-20。 */
async function openRowFarDown() {
  await open('/tasks')
  await wrapper.get('[data-test="more"]').trigger('click')
  page.scrollY = 1800
  await click('T-20')
  expect(router.currentRoute.value.path).toBe('/tasks/T-20')
}

describe('returning to a list', () => {
  it('starts a newly opened task at the top', async () => {
    await openRowFarDown()
    expect(page.scrollY).toBe(0)
  })

  it('puts the clicked row back where it was on the screen, even after the list has shifted', async () => {
    await openRowFarDown()
    // 离开期间列表顶上多了东西，那一行往下挪了 40。
    page.rows = { 'T-1': 140, 'T-20': 2040 }
    await back()
    expect(loaded()).toBe('2')
    await showContent()
    expect(page.scrollY).toBe(1840)
    expect(wrapper.get('[data-row="T-20"]').element.getBoundingClientRect().top).toBe(200)
  })

  // 内容分几次排版，刚出来时页面不够高，滚不到原来的位置。
  it('keeps correcting while the content is still growing, and gives way once the user scrolls', async () => {
    await openRowFarDown()
    page.height = 1000
    await back()
    await showContent()
    expect(page.scrollY).toBe(200)
    grow(5000)
    expect(page.scrollY).toBe(1800)
    window.dispatchEvent(new Event('wheel'))
    page.scrollY = 500
    grow(6000)
    expect(page.scrollY).toBe(500)
    await pass(5000)
    expect(page.scrollY).toBe(500)
  })

  // 手机上没有滚轮；用键盘翻页、拖滚动条也算用户自己动了。
  it.each(['touchstart', 'keydown', 'mousedown'])('gives way on %s too', async (event) => {
    await openRowFarDown()
    await back()
    await showContent()
    expect(page.scrollY).toBe(1800)
    window.dispatchEvent(new Event(event))
    page.scrollY = 500
    grow(6000)
    expect(page.scrollY).toBe(500)
  })

  // 同一件事可能在页面上列两处：回到点的那一处，不是第一处。
  it('returns to the very row that was clicked when the task is listed twice', async () => {
    page.rows = { 'T-20': 100, 'T-20#2': 2000 }
    await open('/tasks')
    page.scrollY = 1800
    await click('T-20#2')
    page.rows = { 'T-20': 100, 'T-20#2': 2040 }
    await back()
    await showContent()
    expect(page.scrollY).toBe(1840)
  })

  it('stops correcting a few seconds after returning', async () => {
    await openRowFarDown()
    await back()
    await showContent()
    await pass(3000)
    expect(page.scrollY).toBe(1800)
    page.scrollY = 500
    grow(6000)
    expect(page.scrollY).toBe(500)
  })

  it('goes back to the old scroll position when no row was clicked', async () => {
    await open('/tasks')
    page.scrollY = 1800
    await router.push('/tasks/T-1')
    await flushPromises()
    page.height = 1000
    await back()
    await showContent()
    grow(5000)
    expect(page.scrollY).toBe(1800)
  })

  it('waits for the content before scrolling, but not forever', async () => {
    await openRowFarDown()
    await back()
    await pass(2000)
    expect(page.scrollY).toBe(0)
    await pass(2000)
    expect(page.scrollY).toBe(1800)
  })

  // 飞书等内置浏览器按返回会整页重载：没有 popstate，只能看浏览器报的导航类型。
  it('also works when the browser reloads the whole page on back', async () => {
    await openRowFarDown()
    wrapper.unmount()
    router.options.history.destroy()
    const popped = new Promise((resolve) => window.addEventListener('popstate', resolve, { once: true }))
    window.history.back()
    await popped
    page = { height: 5000, scrollY: 0, rows: { 'T-1': 140, 'T-20': 2040 } }
    await open(null, 'back_forward')
    expect(loaded()).toBe('2')
    await showContent()
    expect(page.scrollY).toBe(1840)
  })

  it('starts over when the list is opened again instead of returned to', async () => {
    await open('/other')
    await router.push('/tasks')
    await flushPromises()
    await wrapper.get('[data-test="more"]').trigger('click')
    page.scrollY = 1800
    await click('T-20')
    // 一路退回列表之前，再从菜单重新打开：落在同一个历史位置上，但这次不是返回。
    await back()
    await showContent()
    expect(loaded()).toBe('2')
    await back()
    expect(router.currentRoute.value.path).toBe('/other')
    await router.push('/tasks')
    await flushPromises()
    expect(loaded()).toBe('1')
    await showContent()
    expect(page.scrollY).toBe(0)
  })
})

describe('other pages', () => {
  it('stay where they are when opened and return to their position at once', async () => {
    await open('/other')
    page.scrollY = 600
    await router.push('/tasks/T-1')
    await flushPromises()
    expect(page.scrollY).toBe(0)
    await back()
    expect(router.currentRoute.value.path).toBe('/other')
    expect(page.scrollY).toBe(600)
  })

  it('leave the list alone when only its filters change', async () => {
    await open('/tasks')
    page.scrollY = 600
    await router.replace('/tasks?keyword=demo')
    await flushPromises()
    expect(page.scrollY).toBe(600)
  })
})
