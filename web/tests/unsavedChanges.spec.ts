import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import ElementPlus, { ElMessageBox } from 'element-plus'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { defineComponent, ref } from 'vue'
import { createMemoryHistory, createRouter } from 'vue-router'

vi.mock('@/api/cron', () => ({ cron: { notificationChats: vi.fn().mockResolvedValue([]), create: vi.fn(), update: vi.fn(), precheck: vi.fn() } }))
vi.mock('@/api/admin', () => ({ users: { get: vi.fn() } }))

import { cron } from '@/api/cron'
import CronEditorDialog from '@/components/cron/CronEditorDialog.vue'
import { useUnsavedChanges } from '@/composables/useUnsavedChanges'
import { i18n } from '@/i18n'

const WARNING = '还有未保存的修改，确定离开并放弃吗？'
const opened: VueWrapper[] = []
let confirm: ReturnType<typeof vi.spyOn>

beforeEach(() => {
  vi.clearAllMocks()
  confirm = vi.spyOn(ElMessageBox, 'confirm')
})
afterEach(() => {
  opened.splice(0).forEach((wrapper) => wrapper.unmount())
  vi.restoreAllMocks()
  document.body.innerHTML = ''
})

/** 浏览器关页面、刷新时发的事件：被拦下来才会弹出浏览器自己的确认。 */
function closesPage(): boolean {
  return window.dispatchEvent(new Event('beforeunload', { cancelable: true }))
}

describe('useUnsavedChanges', () => {
  const dirty = ref(false)
  let guard: ReturnType<typeof useUnsavedChanges>
  const Editor = defineComponent({ setup() { guard = useUnsavedChanges(() => dirty.value) }, template: '<p>编辑中</p>' })

  async function openEditor() {
    const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/edit', component: Editor }, { path: '/list', component: { template: '<p>列表</p>' } }] })
    await router.push('/edit')
    const wrapper = mount({ template: '<router-view />' }, { global: { plugins: [ElementPlus, i18n, router] } })
    opened.push(wrapper)
    await flushPromises()
    return { wrapper, router }
  }
  beforeEach(() => { dirty.value = false })

  it('asks only when there is something to lose, and follows the answer', async () => {
    await openEditor()
    expect(await guard.confirmDiscard()).toBe(true)
    expect(confirm).not.toHaveBeenCalled()
    dirty.value = true
    confirm.mockRejectedValueOnce('cancel').mockResolvedValueOnce('confirm')
    expect(await guard.confirmDiscard()).toBe(false)
    expect(confirm.mock.calls[0][0]).toBe(WARNING)
    expect(await guard.confirmDiscard()).toBe(true)
  })

  it('holds back navigation until the edits are given up', async () => {
    const { wrapper, router } = await openEditor()
    dirty.value = true
    confirm.mockRejectedValueOnce('cancel').mockResolvedValueOnce('confirm')
    await router.push('/list')
    expect(router.currentRoute.value.path).toBe('/edit')
    expect(wrapper.text()).toBe('编辑中')
    await router.push('/list')
    expect(router.currentRoute.value.path).toBe('/list')
    expect(confirm).toHaveBeenCalledTimes(2)
  })

  it('lets an untouched page go without asking', async () => {
    const { router } = await openEditor()
    await router.push('/list')
    expect(router.currentRoute.value.path).toBe('/list')
    expect(confirm).not.toHaveBeenCalled()
  })

  it('stops the browser from closing the page with edits, and no longer does so once the editor is gone', async () => {
    const { wrapper } = await openEditor()
    expect(closesPage()).toBe(true)
    dirty.value = true
    expect(closesPage()).toBe(false)
    wrapper.unmount()
    expect(closesPage()).toBe(true)
  })
})

describe('scheduled task editor', () => {
  // 弹窗要等收起动画走完才真正关掉，这里不能用测试库默认的动画替身。
  async function openEditor() {
    const wrapper = mount(CronEditorDialog, { props: { botOptions: [] }, global: { plugins: [ElementPlus, i18n], stubs: { transition: false } }, attachTo: document.body })
    opened.push(wrapper as unknown as VueWrapper)
    await wrapper.vm.open()
    await flushPromises()
    return wrapper
  }
  const isOpen = (wrapper: { find: VueWrapper['find'] }) => wrapper.find('form.cron-form').exists()
  const closers = [
    ['cancel button', '.el-dialog__footer button:first-child'],
    ['close icon', '.el-dialog__headerbtn'],
  ] as const

  it.each(closers)('asks before throwing away a half-written task (%s)', async (_name, selector) => {
    const wrapper = await openEditor()
    await wrapper.get('form.cron-form input').setValue('每日播报')
    confirm.mockRejectedValueOnce('cancel')
    await wrapper.get(selector).trigger('click')
    await flushPromises()
    expect(confirm.mock.calls[0][0]).toBe(WARNING)
    expect((wrapper.get('form.cron-form input').element as HTMLInputElement).value).toBe('每日播报')
    expect(closesPage()).toBe(false)
    confirm.mockResolvedValueOnce('confirm')
    await wrapper.get(selector).trigger('click')
    await vi.waitFor(() => expect(isOpen(wrapper)).toBe(false), { timeout: 5000 })
    expect(cron.create).not.toHaveBeenCalled()
    // 已经说过放弃了：编辑器组件还挂在页面上，但离开页面不该再问一遍。
    expect(closesPage()).toBe(true)
  })

  it.each(closers)('closes an untouched editor at once (%s)', async (_name, selector) => {
    const wrapper = await openEditor()
    await wrapper.get(selector).trigger('click')
    await vi.waitFor(() => expect(isOpen(wrapper)).toBe(false), { timeout: 5000 })
    expect(confirm).not.toHaveBeenCalled()
  })
})
