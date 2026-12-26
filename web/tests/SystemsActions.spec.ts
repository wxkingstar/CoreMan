import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import ElementPlus, { ElMessage, ElMessageBox } from 'element-plus'
import { createPinia, setActivePinia } from 'pinia'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

vi.mock('@/api/admin', () => ({ bots: { list: vi.fn() } }))
vi.mock('@/api/skills', () => ({ allSkills: vi.fn() }))
vi.mock('@/api/infrastructure', async (importOriginal) => ({
  ...await importOriginal<typeof import('@/api/infrastructure')>(),
  systems: { providers: vi.fn(), list: vi.fn(), create: vi.fn(), update: vi.fn(), remove: vi.fn(), catalog: vi.fn() },
  systemBatches: { list: vi.fn(), stop: vi.fn(), items: vi.fn() },
  systemAccess: { list: vi.fn(), decide: vi.fn() },
}))

import { bots } from '@/api/admin'
import { http } from '@/api/client'
import { systemAccess, systemBatches, systems, type BusinessSystem, type SystemAccessRequest, type SystemBatch, type SystemBatchItem } from '@/api/infrastructure'
import { allSkills } from '@/api/skills'
import { i18n } from '@/i18n'
import SystemAccessRequestsPanel from '@/views/SystemAccessRequestsPanel.vue'
import SystemBatchesPanel from '@/views/SystemBatchesPanel.vue'
import SystemsView from '@/views/SystemsView.vue'

const t = i18n.global.t
const plugins = [ElementPlus, i18n]
const page = <T>(items: T[], total = items.length) => ({ items, total, page: 1, per_page: 50 })
function deferred<T>() {
  let resolve!: (value: T) => void, reject!: (reason: unknown) => void
  const promise = new Promise<T>((yes, no) => { resolve = yes; reject = no })
  return { promise, resolve, reject }
}
// 关掉的确认框要等收起动画结束才离开页面，所以取最后打开的那个。
const box = () => [...document.querySelectorAll<HTMLElement>('.el-message-box')].pop()
async function answer(choice: 'confirm' | 'cancel') {
  box()!.querySelector<HTMLButtonElement>(`.el-message-box__btns button${choice === 'confirm' ? '.el-button--primary' : ':not(.el-button--primary)'}`)!.click()
  await flushPromises()
}
const el = <T extends HTMLElement = HTMLElement>(name: string) => document.querySelector<T>(`[data-test="${name}"]`)
const click = async (target: HTMLElement) => { target.click(); await flushPromises() }
const buttons = (text: string, root: ParentNode = document) => [...root.querySelectorAll<HTMLButtonElement>('button')].filter((b) => b.textContent?.trim() === text)
const turn = (to: number, root: ParentNode = document) => click([...root.querySelectorAll<HTMLElement>('.el-pager li')].find((li) => li.textContent?.trim() === String(to))!)

// 遮罩的收起动画在测试环境里走不完，这里直接把「是否在加载」写到元素上。
const loading = (element: HTMLElement, { value }: { value: boolean }) => { element.dataset.loading = String(value) }
let wrapper: VueWrapper
async function show(view: typeof SystemsView | typeof SystemBatchesPanel | typeof SystemAccessRequestsPanel) {
  wrapper = mount(view as typeof SystemsView, { global: { plugins, directives: { loading } }, attachTo: document.body })
  await flushPromises()
}

beforeEach(() => {
  vi.resetAllMocks()
  setActivePinia(createPinia())
  for (const kind of ['success', 'warning', 'error'] as const) vi.spyOn(ElMessage, kind).mockReturnValue({ close: () => {} })
})
afterEach(() => { wrapper.unmount(); ElMessageBox.close(); vi.useRealTimers(); vi.restoreAllMocks(); document.body.innerHTML = '' })

describe('business systems', () => {
  const orders: BusinessSystem = { key: 'orders', name: 'Orders', description: '', base_url: 'https://orders.example.com', openapi_url: '', enabled: true, sort_order: 0, default_for_all_bots: false, allowed_bot_ids: null, version: 4 }
  const stock: BusinessSystem = { ...orders, key: 'stock', name: 'Stock', version: 1 }
  const restrict = () => click([...document.querySelectorAll<HTMLElement>('.el-dialog .el-form-item')].find((item) => item.querySelector('.el-form-item__label')?.textContent === t('infra.restrictBots'))!.querySelector<HTMLElement>('.el-switch')!)
  const save = () => click(el('save-system')!)
  const editorOpen = () => wrapper.getComponent({ name: 'ElDialog' }).props('modelValue')

  beforeEach(() => {
    vi.mocked(systems.list).mockResolvedValue(page([orders, stock]))
    vi.mocked(systems.providers).mockResolvedValue([{ id: 'builtin', max_token_ttl_seconds: null }])
    vi.mocked(systems.update).mockResolvedValue({ ...orders, version: 5 })
    vi.mocked(allSkills).mockResolvedValue([])
    vi.mocked(bots.list).mockResolvedValue(page([{ id: 'b1', name: 'demo-bot' }, { id: 'b2', name: 'other-bot' }]) as never)
  })

  // 收紧名单会当场收回名单外员工的授权，以后再放开也不会恢复：确认框是唯一的提醒。
  it('warns before restricting a system to a list of employees, and saves nothing when cancelled', async () => {
    await show(SystemsView)
    await click(buttons(t('common.edit'))[0])
    await restrict()
    await click([...document.querySelectorAll<HTMLElement>('.el-select-dropdown__item')].find((o) => o.textContent?.trim() === 'other-bot')!)
    await save()
    expect(box()?.textContent).toContain(t('infra.reclaimWarning'))
    expect(systems.update).not.toHaveBeenCalled()
    await answer('cancel')
    expect(systems.update).not.toHaveBeenCalled()
    expect(ElMessage.success).not.toHaveBeenCalled()
    expect(ElMessage.error).not.toHaveBeenCalled()
    expect(editorOpen()).toBe(true)

    await save()
    await answer('confirm')
    expect(systems.update).toHaveBeenCalledTimes(1)
    expect(systems.update).toHaveBeenCalledWith(expect.objectContaining({ key: 'orders', version: 4 }), expect.objectContaining({ allowed_bot_ids: ['b2'] }))
    expect(ElMessage.success).toHaveBeenCalledWith(t('common.saved'))
    expect(editorOpen()).toBe(false)
  })

  // 本来就有名单的，再从里面去掉人一样会收回授权。
  it('warns as well when an existing list is saved again', async () => {
    vi.mocked(systems.list).mockResolvedValue(page([{ ...orders, allowed_bot_ids: ['b1', 'b2'] }]))
    await show(SystemsView)
    await click(buttons(t('common.edit'))[0])
    await save()
    expect(box()?.textContent).toContain(t('infra.reclaimWarning'))
    expect(systems.update).not.toHaveBeenCalled()
    await answer('confirm')
    expect(systems.update).toHaveBeenCalledWith(expect.anything(), expect.objectContaining({ allowed_bot_ids: ['b1', 'b2'] }))
  })

  it('saves a system open to every employee without that warning', async () => {
    await show(SystemsView)
    await click(buttons(t('common.edit'))[0])
    await save()
    expect(box()).toBeUndefined()
    expect(systems.update).toHaveBeenCalledWith(expect.objectContaining({ key: 'orders' }), expect.objectContaining({ allowed_bot_ids: null }))
  })

  it('tells a working connection from a failing one', async () => {
    const post = vi.spyOn(http, 'post')
      .mockResolvedValueOnce({ data: { code: 0, data: { success: true, status_code: 200, message: '身份校验通过' } } })
      .mockResolvedValueOnce({ data: { code: 0, data: { success: false, status_code: 401, message: '业务系统不认这个令牌' } } })
      .mockResolvedValueOnce({ data: { code: 0, data: { success: false, status_code: 0, message: '连不上' } } })
    await show(SystemsView)
    const test = () => click(buttons(t('infra.testAccess'))[1])
    await test()
    expect(post).toHaveBeenCalledWith('/api/admin/systems/test-access', { system_key: 'stock' })
    expect(vi.mocked(ElMessage.success).mock.calls).toEqual([['身份校验通过 (HTTP 200)']])
    expect(ElMessage.warning).not.toHaveBeenCalled()
    await test()
    await test()
    expect(vi.mocked(ElMessage.warning).mock.calls).toEqual([['业务系统不认这个令牌 (HTTP 401)'], ['连不上 (HTTP —)']])
    expect(ElMessage.success).toHaveBeenCalledTimes(1)
  })

  // 停用的、没有地址的，以及令牌由外部签发又没填测试地址的，都没法测。
  it('offers the connection test only for systems that can be tested', async () => {
    const external = { token_provider: 'partner', access_test_url: '' }
    vi.mocked(systems.list).mockResolvedValue(page([
      orders, { ...orders, key: 'off', enabled: false }, { ...orders, key: 'no-url', base_url: '' },
      { ...orders, key: 'external', ...external }, { ...orders, key: 'external-url', ...external, access_test_url: 'https://orders.example.com/me' },
      { ...orders, key: 'builtin', ...external, token_provider: 'builtin' },
    ]))
    await show(SystemsView)
    expect(buttons(t('infra.testAccess')).map((b) => b.disabled)).toEqual([false, true, true, true, false, false])
  })

  it('runs one connection test at a time and can be tried again after an error', async () => {
    const first = deferred<never>()
    const post = vi.spyOn(http, 'post').mockReturnValueOnce(first.promise).mockResolvedValue({ data: { code: 0, data: { success: true, status_code: 200, message: 'ok' } } })
    await show(SystemsView)
    const [ordersTest, stockTest] = buttons(t('infra.testAccess'))
    await click(ordersTest)
    expect(ordersTest.classList).toContain('is-loading')
    expect(stockTest.classList).not.toContain('is-loading')
    await click(stockTest)
    expect(post).toHaveBeenCalledTimes(1)
    first.reject({ response: { status: 502, data: { code: 502, message: '测试服务暂时不可用' } } }); await flushPromises()
    expect(ElMessage.error).toHaveBeenCalledWith('测试服务暂时不可用')
    expect(ordersTest.classList).not.toContain('is-loading')
    await click(stockTest)
    expect(post).toHaveBeenLastCalledWith('/api/admin/systems/test-access', { system_key: 'stock' })
    expect(ElMessage.success).toHaveBeenCalledWith('ok (HTTP 200)')
  })
})

describe('batch writes', () => {
  const batch = (id: string): SystemBatch => ({
    id, phase: 'running', pause_reason: null, stopping: false, bot_id: 'b1', bot_name: 'demo-bot', user_id: 'u1', user_name: 'Alex',
    system: 'stock', system_name: 'Stock', operation_id: 'updateItem', operation_summary: 'Update an item', risk: 'write',
    count: 10, ok: 3, failed: 0, unknown: 0, skipped: 0, pending: 7, duration_seconds: null, created_at: '2026-10-01T00:00:00Z', started_at: null, finished_at: null,
  })
  const entry = (seq: number): SystemBatchItem => ({ seq, target: `SKU-${seq}`, path_params: null, query: null, body: null, before: null, status: 'ok', status_code: 200, brief: null, started_at: null, finished_at: null })
  const listed = () => [...document.querySelectorAll('[data-test^="batch-status-"]')].map((tag) => tag.getAttribute('data-test')!.slice('batch-status-'.length))

  it('keeps the list and stays quiet when a background refresh fails, then tries again', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
    vi.mocked(systemBatches.list).mockResolvedValue(page([batch('one')]))
    await show(SystemBatchesPanel)
    const table = () => el('batch-status-one')!.closest<HTMLElement>('.el-table')!.dataset.loading
    expect(table()).toBe('false')
    const refresh = deferred<never>()
    vi.mocked(systemBatches.list).mockReset().mockReturnValueOnce(refresh.promise).mockResolvedValue(page([batch('two')]))
    await vi.advanceTimersByTimeAsync(5000)
    expect(systemBatches.list).toHaveBeenCalledTimes(1)
    // 每 5 秒闪一次遮罩会挡住正在看的人。
    expect(table()).toBe('false')
    refresh.reject(new Error('连接中断')); await flushPromises()
    expect(ElMessage.error).not.toHaveBeenCalled()
    expect(wrapper.text()).not.toContain(t('common.loadFailed'))
    expect(listed()).toEqual(['one'])
    await vi.advanceTimersByTimeAsync(5000)
    expect(listed()).toEqual(['two'])
  })

  it('says why when a refresh someone asked for fails, and recovers on retry', async () => {
    vi.mocked(systemBatches.list).mockResolvedValueOnce(page([batch('one')])).mockRejectedValueOnce(new Error('数据库暂时连不上')).mockResolvedValue(page([batch('one')]))
    await show(SystemBatchesPanel)
    await click(el('refresh-batches')!)
    expect(ElMessage.error).toHaveBeenCalledWith('数据库暂时连不上')
    expect(wrapper.text()).toContain('数据库暂时连不上')
    await click(buttons(t('workspace.retry'))[0])
    expect(wrapper.text()).not.toContain('数据库暂时连不上')
    expect(listed()).toEqual(['one'])
  })

  it('drops the error by itself once a background refresh gets through', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
    vi.mocked(systemBatches.list).mockResolvedValueOnce(page([batch('one')])).mockRejectedValueOnce(new Error('数据库暂时连不上')).mockResolvedValue(page([batch('two')]))
    await show(SystemBatchesPanel)
    await click(el('refresh-batches')!)
    expect(wrapper.text()).toContain('数据库暂时连不上')
    await vi.advanceTimersByTimeAsync(5000)
    expect(wrapper.text()).not.toContain('数据库暂时连不上')
    expect(listed()).toEqual(['two'])
  })

  it('turns pages, and ignores an earlier page that answers or fails late', async () => {
    vi.mocked(systemBatches.list).mockImplementation(async (to = 1) => page([batch(`page-${to}`)], 90))
    await show(SystemBatchesPanel)
    await turn(3)
    expect(systemBatches.list).toHaveBeenLastCalledWith(3, 20)
    expect(listed()).toEqual(['page-3'])

    const slow = deferred<never>(), broken = deferred<never>()
    vi.mocked(systemBatches.list).mockReturnValueOnce(slow.promise)
    await turn(4)
    vi.mocked(systemBatches.list).mockReturnValueOnce(broken.promise)
    await turn(5)
    await turn(2)
    slow.resolve(page([batch('page-4')], 90) as never)
    broken.reject(new Error('请求超时')); await flushPromises()
    expect(listed()).toEqual(['page-2'])
    expect(ElMessage.error).not.toHaveBeenCalled()
    expect(wrapper.text()).not.toContain('请求超时')
  })

  describe('items of one batch', () => {
    const drawer = () => document.querySelector<HTMLElement>('.el-drawer')!
    const targets = () => [...drawer().querySelectorAll('.el-table__body tbody tr')].map((row) => row.querySelectorAll('td')[1]?.textContent?.trim())
    const only = (key: string) => click([...drawer().querySelectorAll<HTMLElement>('[data-test="batch-items-filter"] label')].find((label) => label.textContent?.includes(t(`systemBatches.itemFilter.${key}`)))!)
    beforeEach(() => {
      vi.mocked(systemBatches.list).mockResolvedValue(page([batch('one'), batch('two')]))
      vi.mocked(systemBatches.items).mockImplementation(async (_id, to = 1) => page([entry(to)], 160))
    })

    it('turns pages within the chosen filter and starts over when the filter or the batch changes', async () => {
      await show(SystemBatchesPanel)
      await click(el('batch-items-one')!)
      await only('failed')
      await turn(2, drawer())
      expect(systemBatches.items).toHaveBeenLastCalledWith('one', 2, 50, 'failed')
      expect(targets()).toEqual(['SKU-2'])
      await only('unknown')
      expect(systemBatches.items).toHaveBeenLastCalledWith('one', 1, 50, 'unknown')
      await turn(3, drawer())
      await click(el('refresh-batch-items')!)
      expect(systemBatches.items).toHaveBeenLastCalledWith('one', 3, 50, 'unknown')
      await click(el('batch-items-two')!)
      expect(systemBatches.items).toHaveBeenLastCalledWith('two', 1, 50, undefined)
    })

    // 别的批次的明细留在屏幕上，会被当成这个批次写的。
    it('clears the previous batch while the next one loads, and loads again when reopened', async () => {
      await show(SystemBatchesPanel)
      await click(el('batch-items-one')!)
      const busy = () => drawer().querySelector<HTMLElement>('.el-table')!.dataset.loading
      expect(targets()).toEqual(['SKU-1'])
      expect(busy()).toBe('false')
      const next = deferred<never>()
      vi.mocked(systemBatches.items).mockReturnValueOnce(next.promise)
      await click(el('batch-items-two')!)
      expect(targets()).toEqual([])
      expect(busy()).toBe('true')
      next.resolve(page([entry(9)]) as never); await flushPromises()
      expect(targets()).toEqual(['SKU-9'])
      expect(busy()).toBe('false')

      wrapper.getComponent({ name: 'ElDrawer' }).vm.$emit('update:modelValue', false); await flushPromises()
      vi.mocked(systemBatches.items).mockResolvedValue(page([entry(10)]))
      await click(el('batch-items-two')!)
      expect(targets()).toEqual(['SKU-10'])
    })

    it('says why the items could not be loaded and loads them on retry', async () => {
      vi.mocked(systemBatches.items).mockRejectedValueOnce(new Error('明细已经清理'))
      await show(SystemBatchesPanel)
      await click(el('batch-items-one')!)
      expect(drawer().textContent).toContain('明细已经清理')
      // 失败时不能显示成「没有明细」。
      expect(drawer().textContent).not.toContain(t('systemBatches.noItems'))
      await click(buttons(t('workspace.retry'), drawer())[0])
      expect(drawer().textContent).not.toContain('明细已经清理')
      expect(targets()).toEqual(['SKU-1'])
    })

    it('ignores a slower answer for the filter chosen before', async () => {
      await show(SystemBatchesPanel)
      await click(el('batch-items-one')!)
      const slow = deferred<never>(), broken = deferred<never>()
      vi.mocked(systemBatches.items).mockReturnValueOnce(slow.promise)
      await only('failed')
      vi.mocked(systemBatches.items).mockReturnValueOnce(broken.promise)
      await only('unknown')
      vi.mocked(systemBatches.items).mockResolvedValueOnce(page([entry(77)]))
      await only('skipped')
      slow.resolve(page([entry(66)]) as never)
      broken.reject(new Error('请求超时')); await flushPromises()
      expect(targets()).toEqual(['SKU-77'])
      expect(drawer().textContent).not.toContain('请求超时')
    })
  })
})

describe('system access requests', () => {
  const request = (id: string, over: Partial<SystemAccessRequest> = {}): SystemAccessRequest => ({
    id, bot_id: 'b1', bot_name: 'demo-bot', system_key: 'orders', system_name: 'Orders', write: false, reason: '查订单状态', requester: 'Alex',
    status: 'pending', decision_note: null, created_at: '2026-11-18T00:00:00Z', decided_at: null, ...over,
  })

  it('will not send a rejection until a reason is typed in', async () => {
    vi.mocked(systemAccess.list).mockResolvedValue(page([request('r1')]))
    vi.mocked(systemAccess.decide).mockResolvedValue({ id: 'r1', status: 'rejected' })
    await show(SystemAccessRequestsPanel)
    await click(el('reject-r1')!)
    const input = box()!.querySelector<HTMLInputElement>('input')!
    const type = async (text: string) => { input.value = text; input.dispatchEvent(new Event('input')); await flushPromises() }
    for (const blank of ['', '   ']) {
      await type(blank)
      await answer('confirm')
      expect(box()?.textContent).toContain(t('systemAccess.rejectRequired'))
      expect(systemAccess.decide).not.toHaveBeenCalled()
    }
    await type(' 请改用只读权限 ')
    await answer('confirm')
    expect(systemAccess.decide).toHaveBeenCalledWith('r1', 'reject', '请改用只读权限')
    expect(ElMessage.success).toHaveBeenCalledWith(t('systemAccess.rejected'))
  })

  it('does nothing when the approval is cancelled, and handles one request at a time', async () => {
    vi.mocked(systemAccess.list).mockResolvedValue(page([request('r1'), request('r2', { bot_name: 'other-bot' })]))
    const first = deferred<{ id: string; status: 'approved' }>()
    vi.mocked(systemAccess.decide).mockReturnValueOnce(first.promise)
    await show(SystemAccessRequestsPanel)
    await click(el('approve-r1')!)
    await answer('cancel')
    expect(systemAccess.decide).not.toHaveBeenCalled()
    await click(el('approve-r1')!)
    await answer('confirm')
    // 上一条还没有结果：再点另一条不弹框，也不发请求。
    await click(el('approve-r2')!)
    expect(document.body.textContent).not.toContain(t('systemAccess.approveConfirm', { name: 'other-bot' }))
    expect(systemAccess.decide).toHaveBeenCalledTimes(1)
    first.resolve({ id: 'r1', status: 'approved' }); await flushPromises()
    expect(ElMessage.success).toHaveBeenCalledTimes(1)
  })

  // 两个人同时处理：后点的人要知道没有生效，列表也要换成最新的，不能还显示待处理。
  it('says a request was already handled by someone else and shows the current list', async () => {
    vi.mocked(systemAccess.list).mockResolvedValueOnce(page([request('r1'), request('r2')])).mockResolvedValue(page([request('r2')]))
    vi.mocked(systemAccess.decide).mockRejectedValueOnce(new Error('这条申请已经处理过')).mockResolvedValue({ id: 'r2', status: 'approved' })
    await show(SystemAccessRequestsPanel)
    await click(el('approve-r1')!)
    await answer('confirm')
    expect(ElMessage.error).toHaveBeenCalledWith('这条申请已经处理过')
    expect(ElMessage.success).not.toHaveBeenCalled()
    expect(el('approve-r1')).toBeNull()
    // 剩下的还能继续处理。
    await click(el('approve-r2')!)
    await answer('confirm')
    expect(systemAccess.decide).toHaveBeenLastCalledWith('r2', 'approve', '')
    expect(ElMessage.success).toHaveBeenCalledWith(t('systemAccess.approved'))
  })

  it('turns pages, and starts from the first page after switching the filter', async () => {
    vi.mocked(systemAccess.list).mockImplementation(async (_status, to = 1) => page([request(`page-${to}`)], 120))
    await show(SystemAccessRequestsPanel)
    await turn(2)
    expect(systemAccess.list).toHaveBeenLastCalledWith('pending', 2)
    expect(el('approve-page-2')).not.toBeNull()
    await click([...document.querySelectorAll<HTMLElement>('[data-test="access-filter"] label')].find((label) => label.textContent?.includes(t('systemAccess.all')))!)
    expect(systemAccess.list).toHaveBeenLastCalledWith('all', 1)
  })

  it('says why the list could not be loaded and loads it on retry', async () => {
    vi.mocked(systemAccess.list).mockRejectedValueOnce(new Error('数据库暂时连不上')).mockResolvedValue(page([request('r1')]))
    await show(SystemAccessRequestsPanel)
    expect(ElMessage.error).toHaveBeenCalledWith('数据库暂时连不上')
    expect(wrapper.text()).toContain('数据库暂时连不上')
    // 失败时不能显示成「没有申请」。
    expect(wrapper.text()).not.toContain(t('systemAccess.empty'))
    await click(buttons(t('workspace.retry'))[0])
    expect(wrapper.text()).not.toContain('数据库暂时连不上')
    expect(el('approve-r1')).not.toBeNull()
  })

  it('ignores an earlier page that answers or fails late', async () => {
    vi.mocked(systemAccess.list).mockImplementation(async (_status, to = 1) => page([request(`page-${to}`)], 240))
    await show(SystemAccessRequestsPanel)
    const slow = deferred<never>(), broken = deferred<never>()
    vi.mocked(systemAccess.list).mockReturnValueOnce(slow.promise)
    await turn(2)
    vi.mocked(systemAccess.list).mockReturnValueOnce(broken.promise)
    await turn(3)
    await turn(4)
    slow.resolve(page([request('page-2')], 240) as never)
    broken.reject(new Error('请求超时')); await flushPromises()
    expect(el('approve-page-4')).not.toBeNull()
    expect(el('approve-page-2')).toBeNull()
    expect(ElMessage.error).not.toHaveBeenCalled()
  })
})
