import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { defineComponent, ref } from 'vue'
import { createMemoryHistory, createRouter } from 'vue-router'
import { statistics } from '@/api/statistics'
import { useListQuery } from '@/composables/useListQuery'
import { i18n } from '@/i18n'
import { setDisplayZone } from '@/utils/displayZone'
import StatisticsView from '@/views/StatisticsView.vue'

vi.mock('@/stores/auth', () => ({ useAuthStore: () => ({ user: { role: 'member' } }) }))

const page = { template: '<div />' }
const routerFor = () => createRouter({ history: createMemoryHistory(), routes: [{ path: '/statistics', component: page }, { path: '/bots', component: page }] })
const link = (range: unknown) => ({ path: '/statistics', query: { range: typeof range === 'string' ? range : JSON.stringify(range) } })

let wrapper: VueWrapper | undefined
beforeEach(() => { sessionStorage.clear(); setDisplayZone('Asia/Shanghai') })
afterEach(() => { wrapper?.unmount(); wrapper = undefined; vi.restoreAllMocks(); vi.unstubAllGlobals() })

describe('a list of values kept in the address', () => {
  const DEFAULT = ['2026-08-01', '2026-08-31']
  const harness = defineComponent({
    setup() { const range = ref<string[]>([...DEFAULT]); return { range, ...useListQuery({ range }) } },
    template: '<div />',
  })
  type Harness = VueWrapper<InstanceType<typeof harness>>

  it('comes back from the shared link and from the list the user returns to', async () => {
    const router = routerFor()
    await router.push('/statistics')
    const first = mount(harness, { global: { plugins: [router] } }) as Harness
    first.vm.range = ['2026-09-01', '2026-09-07']
    first.vm.persist()
    await flushPromises()
    const shared = router.currentRoute.value.fullPath
    first.unmount()

    // 另一个人打开同一个链接：没有本机存下的记录，只有地址。
    sessionStorage.clear()
    const other = routerFor()
    await other.push(shared)
    const second = mount(harness, { global: { plugins: [other] } }) as Harness
    expect(second.vm.range).toEqual(['2026-09-01', '2026-09-07'])
    second.vm.persist()
    second.unmount()

    // 离开再从菜单回来：地址上没有参数，用本机存下的那份。
    await other.push('/bots')
    await other.push('/statistics')
    wrapper = mount(harness, { global: { plugins: [other] } })
    expect((wrapper as Harness).vm.range).toEqual(['2026-09-01', '2026-09-07'])
  })

  it.each([
    ['broken JSON', '["2026-09-01"'],
    ['something that is not a list', '{"start":"2026-09-01"}'],
    ['values that are not text', '[20260901,20260907]'],
    ['a list with one bad value', '["2026-09-01",null]'],
  ])('falls back to the default for %s', async (_name, raw) => {
    const router = routerFor()
    await router.push(link(raw))
    wrapper = mount(harness, { global: { plugins: [router] } })
    expect((wrapper as Harness).vm.range).toEqual(DEFAULT)
  })
})

describe('the statistics page opened from a link', () => {
  async function open(range: unknown) {
    vi.stubGlobal('ResizeObserver', class { observe() {} disconnect() {} })
    const get = vi.spyOn(statistics, 'get').mockImplementation(async params => ({
      start: params.start ?? '2026-08-01', end: params.end ?? '2026-08-31', timezone: params.timezone,
      total: { messages: 0, users: 0, bots: 0, cost_usd: null, cost_usd_measured: 0 }, daily: [], by_bot: [], by_user: [],
    }) as never)
    const router = routerFor()
    await router.push(link(range))
    wrapper = mount(StatisticsView, { global: { plugins: [router, ElementPlus, i18n] } })
    await flushPromises()
    return { get, router }
  }

  it('shows the dates in the link and keeps them there', async () => {
    const { get, router } = await open(['2026-09-01', '2026-09-07'])
    expect(get.mock.calls).toEqual([[{ start: '2026-09-01', end: '2026-09-07', timezone: 'Asia/Shanghai' }]])
    expect(wrapper!.findAll('.date-range input').map(input => (input.element as HTMLInputElement).value)).toEqual(['2026-09-01', '2026-09-07'])
    expect(router.currentRoute.value.query.range).toBe('["2026-09-01","2026-09-07"]')
  })

  it('reloads when the address changes to other dates while the page is open', async () => {
    const { get, router } = await open(['2026-09-01', '2026-09-07'])
    await router.push(link(['2026-07-01', '2026-07-03']))
    await flushPromises()
    expect(get.mock.lastCall).toEqual([{ start: '2026-07-01', end: '2026-07-03', timezone: 'Asia/Shanghai' }])
  })
})
