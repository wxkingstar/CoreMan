import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import ElementPlus, { ElMessage, ElMessageBox } from 'element-plus'
import { createPinia, setActivePinia } from 'pinia'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'

vi.mock('@/api/admin', () => ({
  repoGates: { list: vi.fn(), save: vi.fn(), remove: vi.fn() },
  users: { list: vi.fn().mockResolvedValue({ items: [], total: 0, page: 1, per_page: 20 }) },
}))

import { repoGates } from '@/api/admin'
import { ApiError } from '@/api/client'
import type { RepoGateOut } from '@/api/types'
import { i18n } from '@/i18n'
import RepoGatesView from '@/views/RepoGatesView.vue'

const t = i18n.global.t
const api = vi.mocked(repoGates)
const REPO = 'example-org/web-app'
const OTHER = 'example-org/api'
const step = (env: string) => ({ env, workflow: `${env}.yml`, inputs: {} })
const gate = (over: Partial<RepoGateOut> = {}): RepoGateOut => ({
  repo: REPO, kind: 'external', note: '主站', approvers: [{ id: 'u1', name: '甲', active: true }],
  releases: [step('test'), step('stage'), step('prod')], watch_live: true, by_hand: false, updated_by: 'me', updated_at: '2026-12-09T00:00:00Z', ...over,
})
type Form = { repo: string; approvers: string[]; note: string; watchLive: boolean; releases: { env: string }[] }

let wrapper: VueWrapper
let error: ReturnType<typeof vi.spyOn>
let success: ReturnType<typeof vi.spyOn>

// 弹窗挂在 body 上，从 document 里找。
const el = <T extends HTMLElement = HTMLElement>(name: string) => document.querySelector<T>(`[data-test="${name}"]`)
const click = async (name: string) => { el(name)!.click(); await flushPromises() }
const form = () => (wrapper.vm as unknown as { form: Form }).form
const repoInput = () => el('form-repo')!.querySelector('input')!
const dialogOpen = () => wrapper.findComponent({ name: 'ElDialog' }).props('modelValue')
const typeRepo = async (value: string) => {
  repoInput().value = value
  repoInput().dispatchEvent(new Event('input'))
  await flushPromises()
}
async function render() {
  wrapper = mount(RepoGatesView, { global: { plugins: [ElementPlus, i18n] }, attachTo: document.body })
  await flushPromises()
}

beforeEach(() => {
  vi.restoreAllMocks()
  setActivePinia(createPinia())
  api.list.mockReset().mockResolvedValue([gate()])
  api.save.mockReset().mockResolvedValue(gate())
  api.remove.mockReset().mockResolvedValue(null)
  error = vi.spyOn(ElMessage, 'error').mockReturnValue({ close: () => {} })
  success = vi.spyOn(ElMessage, 'success').mockReturnValue({ close: () => {} })
})
afterEach(() => { wrapper.unmount(); document.body.innerHTML = '' })

it('keeps the registration when the deletion is cancelled', async () => {
  const confirm = vi.spyOn(ElMessageBox, 'confirm').mockRejectedValue('cancel')
  await render()
  await click(`delete-${REPO}`)
  expect(String(confirm.mock.calls[0][0])).toBe(t('repoGates.deleteConfirm', { repo: REPO }))
  expect(api.remove).not.toHaveBeenCalled()
  expect(error).not.toHaveBeenCalled()
  expect(el(`row-${REPO}`)).not.toBeNull()
})

it('deletes the confirmed registration and reloads the list', async () => {
  vi.spyOn(ElMessageBox, 'confirm').mockResolvedValue('confirm' as never)
  // 要删的不是第一行，删错行才看得出来。
  api.list.mockResolvedValueOnce([gate({ repo: OTHER }), gate()]).mockResolvedValue([gate({ repo: OTHER })])
  await render()
  await click(`delete-${REPO}`)
  expect(api.remove).toHaveBeenCalledTimes(1)
  expect(api.remove).toHaveBeenCalledWith(REPO)
  expect(success).toHaveBeenCalledWith(t('common.deleted'))
  expect(el(`row-${OTHER}`)).not.toBeNull()
  expect(el(`row-${REPO}`)).toBeNull()
})

it('shows why a deletion failed and keeps the row', async () => {
  vi.spyOn(ElMessageBox, 'confirm').mockResolvedValue('confirm' as never)
  api.remove.mockRejectedValue(new ApiError(404, 404, '没有这条登记'))
  await render()
  await click(`delete-${REPO}`)
  expect(error).toHaveBeenCalledWith('没有这条登记')
  expect(success).not.toHaveBeenCalled()
  expect(el(`row-${REPO}`)).not.toBeNull()
})

it('keeps the form open with the reason when saving is refused, so it can be fixed and saved again', async () => {
  api.save.mockRejectedValueOnce(new ApiError(422, 422, '放行人里有不存在的用户'))
  await render()
  await click(`edit-${REPO}`)
  form().note = '新的备注'
  await flushPromises()
  await click('save-repo-gate')
  expect(error).toHaveBeenCalledWith('放行人里有不存在的用户')
  expect(success).not.toHaveBeenCalled()
  expect(dialogOpen()).toBe(true)
  expect(el('form-note')!.querySelector('input')!.value).toBe('新的备注')
  await click('save-repo-gate')
  expect(api.save).toHaveBeenCalledTimes(2)
  expect(success).toHaveBeenCalledWith(t('common.saved'))
  expect(dialogOpen()).toBe(false)
})

it('sends one request when saving is triggered again before the first finishes', async () => {
  let finish!: (value: RepoGateOut) => void
  api.save.mockReturnValue(new Promise((resolve) => { finish = resolve }))
  await render()
  await click(`edit-${REPO}`)
  await click('save-repo-gate')
  // 加载中的按钮自己会吞掉点击；直接触发组件事件，验证页面也不会重复提交。
  wrapper.findAllComponents({ name: 'ElButton' }).find((b) => b.attributes('data-test') === 'save-repo-gate')!.vm.$emit('click')
  await flushPromises()
  expect(api.save).toHaveBeenCalledTimes(1)
  finish(gate())
  await flushPromises()
  expect(dialogOpen()).toBe(false)
})

it('registers a repository from its pasted link', async () => {
  await render()
  await click('create-repo-gate')
  form().approvers = ['u1']
  await typeRepo(' https://github.com/example-org/web-app ')
  el('form-watch-live')!.querySelector<HTMLElement>('.el-switch')!.click()
  await flushPromises()
  await click('save-repo-gate')
  expect(api.save).toHaveBeenCalledWith('example-org/web-app', expect.objectContaining({ approvers: ['u1'], watch_live: true }))
})

it('hides release steps and the live check for the default entry and never submits the live check', async () => {
  await render()
  await click('create-repo-gate')
  form().approvers = ['u1']
  await typeRepo(REPO)
  expect(el('form-releases')).not.toBeNull()
  el('form-watch-live')!.querySelector<HTMLElement>('.el-switch')!.click()
  await flushPromises()
  expect(form().watchLive).toBe(true)
  await typeRepo(' * ')
  expect(el('form-releases')).toBeNull()
  expect(el('form-watch-live')).toBeNull()
  await click('save-repo-gate')
  expect(api.save).toHaveBeenCalledWith('*', expect.objectContaining({ approvers: ['u1'], releases: [], watch_live: false }))
})

it('removes exactly the chosen release step', async () => {
  await render()
  await click(`edit-${REPO}`)
  await click('remove-release-1')
  await click('save-repo-gate')
  expect(api.save.mock.calls[0][1].releases).toEqual([step('test'), step('prod')])
})

it('stops offering another environment after five steps', async () => {
  await render()
  await click(`edit-${REPO}`)
  await click('add-release')
  expect(el('add-release')).not.toBeNull()
  await click('add-release')
  expect(form().releases).toHaveLength(5)
  expect(el('add-release')).toBeNull()
})

it('locks the repository name only while editing', async () => {
  await render()
  await click(`edit-${REPO}`)
  expect(repoInput().value).toBe(REPO)
  expect(repoInput().disabled).toBe(true)
  await click('create-repo-gate')
  expect(repoInput().value).toBe('')
  expect(repoInput().disabled).toBe(false)
})

it('says why the list could not be loaded and loads it on retry', async () => {
  api.list.mockRejectedValueOnce(new Error('服务暂时不可用'))
  await render()
  expect(error).toHaveBeenCalledWith('服务暂时不可用')
  const alert = wrapper.get('.cm-state .el-alert')
  expect(alert.text()).toContain(t('common.loadFailed'))
  expect(alert.text()).toContain('服务暂时不可用')
  await alert.get('button').trigger('click')
  await flushPromises()
  expect(wrapper.find('.cm-state .el-alert').exists()).toBe(false)
  expect(el(`row-${REPO}`)).not.toBeNull()
})

it('drops release steps once the repository is applied by hand', async () => {
  await render()
  await click(`edit-${REPO}`)
  expect(el('form-releases')).not.toBeNull()
  el('form-by-hand')!.querySelector<HTMLElement>('.el-switch')!.click()
  await flushPromises()
  expect(el('form-releases')).toBeNull()
  await click('save-repo-gate')
  expect(api.save).toHaveBeenCalledWith(REPO, expect.objectContaining({ by_hand: true, releases: [] }))
})
