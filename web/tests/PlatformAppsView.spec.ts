import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus, { ElMessage, ElMessageBox } from 'element-plus'
import { createPinia, setActivePinia } from 'pinia'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

// vi.mock() factories are hoisted above module-scope consts, so a plain top-level
// `const mockApp = {...}` would throw "Cannot access before initialization" once
// referenced below. vi.hoisted() runs first and makes its return value safe to use
// inside the factory.
const { mockApp } = vi.hoisted(() => ({
  mockApp: { id: 'p1', platform: 'wecom', name: '通讯录', capabilities: ['contact_sync', 'login'], corp_id: 'ww1', app_id: '1000002',
    secret: 'su••••ue', callback_token: null, callback_aes_key: null, extra: {}, enabled: true, version: 3, created_at: '', updated_at: '' },
}))

vi.mock('@/api/admin', () => ({
  platformApps: {
    list: vi.fn().mockResolvedValue({ items: [mockApp], total: 1, page: 1, per_page: 50 }),
    runs: vi.fn().mockResolvedValue([]),
    update: vi.fn().mockImplementation(async (_id: string, body: Record<string, unknown>, version: number) => ({ ...mockApp, ...body, version: version + 1 })),
    sync: vi.fn().mockResolvedValue({ run_id: 9 }),
    test: vi.fn().mockResolvedValue({ ok: true, message: 'ok' }),
    create: vi.fn(), remove: vi.fn(), get: vi.fn(),
  },
  syncRuns: { get: vi.fn().mockResolvedValue({ id: 9, status: 'success', started_at: '', finished_at: '', stats: { created: 1 }, error: null, triggered_by: null }) },
}))

import { platformApps, syncRuns } from '@/api/admin'
import { i18n } from '@/i18n'
import PlatformAppFormDialog from '@/components/platformApps/PlatformAppFormDialog.vue'
import PlatformAppsView from '@/views/PlatformAppsView.vue'

describe('PlatformAppsView', () => {
  beforeEach(() => setActivePinia(createPinia()))
  afterEach(() => {
    vi.useRealTimers()
  })

  it('lists apps, toggles enabled with version and runs sync polling', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
    const wrapper = mount(PlatformAppsView, { global: { plugins: [ElementPlus, i18n] } })
    await flushPromises()
    expect(wrapper.text()).toContain('通讯录')
    await wrapper.get('[data-test="toggle-p1"]').trigger('click')
    await flushPromises()
    expect(platformApps.update).toHaveBeenCalledWith('p1', expect.objectContaining({ enabled: false, secret: 'su••••ue' }), 3)
    await wrapper.get('[data-test="sync-p1"]').trigger('click')
    await flushPromises()
    expect(platformApps.sync).toHaveBeenCalledWith('p1')
    await vi.advanceTimersByTimeAsync(2100)
    expect(syncRuns.get).toHaveBeenCalledWith(9)
    wrapper.unmount()
  })

  // onBeforeUnmount 只能清掉已排队的定时器；在飞的请求回来后不能再 setTimeout，也不能弹消息。
  it('stops polling and stays silent when unmounted while a poll request is in flight', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
    const info = vi.spyOn(ElMessage, 'info').mockReturnValue({ close: () => {} })
    const success = vi.spyOn(ElMessage, 'success').mockReturnValue({ close: () => {} })
    const error = vi.spyOn(ElMessage, 'error').mockReturnValue({ close: () => {} })
    let finish: (run: unknown) => void = () => {}
    vi.mocked(syncRuns.get).mockClear()
    vi.mocked(syncRuns.get).mockImplementationOnce(() => new Promise((resolve) => { finish = resolve }) as never)
    const wrapper = mount(PlatformAppsView, { global: { plugins: [ElementPlus, i18n] } })
    await flushPromises()
    await wrapper.get('[data-test="sync-p1"]').trigger('click')
    await flushPromises()
    expect(info).toHaveBeenCalled()
    await vi.advanceTimersByTimeAsync(2100)
    expect(syncRuns.get).toHaveBeenCalledTimes(1)
    wrapper.unmount()
    finish({ id: 9, status: 'running', started_at: '', finished_at: null, stats: {}, error: null, triggered_by: null })
    await flushPromises()
    await vi.advanceTimersByTimeAsync(10000)
    expect(syncRuns.get).toHaveBeenCalledTimes(1)
    expect(success).not.toHaveBeenCalled()
    expect(error).not.toHaveBeenCalled()
    info.mockRestore()
    success.mockRestore()
    error.mockRestore()
  })

  it('ignores a second save while the first one is still in flight', async () => {
    let finish: (app: unknown) => void = () => {}
    vi.mocked(platformApps.create).mockImplementationOnce(() => new Promise((resolve) => { finish = resolve }) as never)
    const wrapper = mount(PlatformAppsView, { global: { plugins: [ElementPlus, i18n] }, attachTo: document.body })
    await flushPromises()
    await wrapper.get('[data-test="create-app"]').trigger('click')
    await flushPromises()
    const vm = wrapper.findComponent(PlatformAppFormDialog).vm as unknown as { form: { name: string; corp_id: string | null; secret: string }; submitForm: () => Promise<void>; saving: boolean }
    Object.assign(vm.form, { name: '登录应用', corp_id: 'ww2', secret: 'secret-value' })
    await flushPromises()
    const first = vm.submitForm()
    const second = vm.submitForm()
    await flushPromises()
    expect(vm.saving).toBe(true)
    finish({ ...mockApp, id: 'p2' })
    await Promise.all([first, second])
    await flushPromises()
    expect(platformApps.create).toHaveBeenCalledTimes(1)
    expect(vm.saving).toBe(false)
    wrapper.unmount()
  })

  it('names the app in the delete confirmation and deletes only after it is confirmed', async () => {
    const confirm = vi.spyOn(ElMessageBox, 'confirm').mockRejectedValueOnce('cancel')
    const wrapper = mount(PlatformAppsView, { global: { plugins: [ElementPlus, i18n] } })
    await flushPromises()
    await wrapper.get('[data-test="delete-p1"]').trigger('click')
    await flushPromises()
    expect(String(confirm.mock.calls[0][0])).toContain('「通讯录」')
    expect(platformApps.remove).not.toHaveBeenCalled()
    confirm.mockResolvedValueOnce('confirm' as never)
    await wrapper.get('[data-test="delete-p1"]').trigger('click')
    await flushPromises()
    expect(platformApps.remove).toHaveBeenCalledWith('p1')
    confirm.mockRestore()
    wrapper.unmount()
  })

  it('switches an app once however often the switch is pressed', async () => {
    let finish!: (app: typeof mockApp) => void
    vi.mocked(platformApps.update).mockClear()
    vi.mocked(platformApps.update).mockImplementationOnce(() => new Promise((resolve) => { finish = resolve }) as never)
    const wrapper = mount(PlatformAppsView, { global: { plugins: [ElementPlus, i18n] } })
    await flushPromises()
    const toggle = () => wrapper.get('[data-test="toggle-p1"]')
    await toggle().trigger('click')
    await toggle().trigger('click')
    expect(platformApps.update).toHaveBeenCalledTimes(1)
    expect(toggle().classes()).toContain('is-disabled')
    finish({ ...mockApp, enabled: false, version: 4 }); await flushPromises()
    expect(toggle().classes()).not.toContain('is-disabled')
    expect(toggle().classes()).not.toContain('is-checked')
    wrapper.unmount()
  })
})
