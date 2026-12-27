import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import ElementPlus, { ElMessage, ElMessageBox } from 'element-plus'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

vi.mock('@/api/admin', () => ({
  announcements: { list: vi.fn(), create: vi.fn(), update: vi.fn(), toggle: vi.fn(), remove: vi.fn() },
  bots: { list: vi.fn() },
  relays: { list: vi.fn() },
}))

import { announcements, bots, relays } from '@/api/admin'
import { ApiError } from '@/api/client'
import type { AnnouncementOut } from '@/api/types'
import { i18n } from '@/i18n'
import AnnouncementsView from '@/views/AnnouncementsView.vue'

const ROW: AnnouncementOut = {
  id: 'a1', scope: 'global', relay_server_id: null, relay_name: null, bot_id: null, bot_key: null, bot_name: null,
  content: '周末维护', is_active: true, start_at: null, end_at: null, time_status: 'active',
  created_by: 'u1', created_at: '2026-09-12T00:00:00Z', updated_at: '2026-09-12T00:00:00Z',
}
const t = (key: string) => i18n.global.t(key)
const rejected = () => new ApiError(422, 422, '请求参数有误', [{ loc: ['body', 'content'], msg: 'Value error, 内容含有不支持的字符', type: 'value_error' }])
const page = <T>(items: T[]) => ({ items, total: items.length, page: 1, per_page: 200 }) as never

let wrapper: VueWrapper
const errors = () => vi.mocked(ElMessage.error).mock.calls.map(([message]) => message)
const isOpen = () => wrapper.findComponent({ name: 'ElDialog' }).props('modelValue') as boolean
async function click(selector: string) {
  await wrapper.get(selector).trigger('click')
  await flushPromises()
}
async function open() {
  wrapper = mount(AnnouncementsView, { global: { plugins: [ElementPlus, i18n] }, attachTo: document.body })
  await flushPromises()
}
async function startNew(content = '周末维护') {
  await open()
  await click('[data-test="create-announcement"]')
  if (content) await wrapper.get('[data-test="form-content"] textarea').setValue(content)
}
async function setBound(which: 'start' | 'end', value: Date) {
  wrapper.get(`[data-test="form-${which}"]`).findComponent({ name: 'ElDatePicker' }).vm.$emit('update:modelValue', value)
  await flushPromises()
}

beforeEach(() => {
  for (const fn of [...Object.values(announcements), bots.list, relays.list]) vi.mocked(fn as () => unknown).mockReset()
  vi.mocked(announcements.list).mockResolvedValue([ROW])
  vi.mocked(bots.list).mockResolvedValue(page([{ id: 'b1', bot_key: 'demo_bot', name: '示例助手' }]))
  vi.mocked(relays.list).mockResolvedValue(page([{ id: 'r1', name: 'demo-node' }]))
  vi.spyOn(ElMessage, 'success').mockReturnValue({ close: () => {} })
  vi.spyOn(ElMessage, 'error').mockReturnValue({ close: () => {} })
})
afterEach(() => {
  wrapper.unmount()
  document.body.innerHTML = ''
  vi.restoreAllMocks()
})

describe('AnnouncementsView feedback', () => {
  it('refuses a window that ends before it starts, and accepts it once corrected', async () => {
    vi.mocked(announcements.create).mockResolvedValue(ROW)
    await startNew()
    const start = new Date('2026-09-10T08:00:00Z')
    await setBound('start', start)
    await setBound('end', new Date('2026-09-10T07:59:00Z'))
    await click('[data-test="save-announcement"]')
    expect(errors()).toEqual([t('announcements.invalidWindow')])
    expect(announcements.create).not.toHaveBeenCalled()
    expect(isOpen()).toBe(true)

    // 起止相同不算倒置，后端也接受。
    const end = new Date(start)
    await setBound('end', end)
    await click('[data-test="save-announcement"]')
    expect(vi.mocked(announcements.create).mock.calls[0]![0]).toMatchObject({ start_at: start.toISOString(), end_at: end.toISOString() })
    expect(isOpen()).toBe(false)
  })

  it.each([
    { scope: 'bot' as const, target: 'b1', body: { scope: 'bot', bot_id: 'b1', relay_server_id: null } },
    { scope: 'relay' as const, target: 'r1', body: { scope: 'relay', bot_id: null, relay_server_id: 'r1' } },
  ])('asks which $scope the announcement is for before sending it', async ({ scope, target, body }) => {
    vi.mocked(announcements.create).mockResolvedValue(ROW)
    await startNew()
    await wrapper.get(`[data-test="form-scope"] input[value="${scope}"]`).setValue(true)
    await click('[data-test="save-announcement"]')
    // 表单项的报错经过防抖才画出来。
    await vi.waitFor(() => expect(wrapper.get('[data-test="form-target"]').text()).toContain(t('announcements.targetRequired')))
    expect(announcements.create).not.toHaveBeenCalled()

    wrapper.get('[data-test="form-target"]').findComponent({ name: 'ElSelect' }).vm.$emit('update:modelValue', target)
    await flushPromises()
    await click('[data-test="save-announcement"]')
    expect(announcements.create).toHaveBeenCalledWith(expect.objectContaining(body))
  })

  it('asks for the text before sending an empty announcement', async () => {
    await startNew('')
    await click('[data-test="save-announcement"]')
    await vi.waitFor(() => expect(wrapper.get('[data-test="form-content"]').text()).toContain(t('announcements.contentRequired')))
    expect(announcements.create).not.toHaveBeenCalled()
  })

  it('shows a rejected save next to the field and keeps the text for another try', async () => {
    vi.mocked(announcements.create).mockRejectedValueOnce(rejected())
    await startNew()
    await click('[data-test="save-announcement"]')
    expect(errors()).toEqual([i18n.global.t('common.fieldError', { field: t('announcements.content'), detail: '内容含有不支持的字符' })])
    expect(ElMessage.success).not.toHaveBeenCalled()
    await vi.waitFor(() => expect(wrapper.get('[data-test="form-content"] .el-form-item__error').text()).toBe('内容含有不支持的字符'))
    expect(isOpen()).toBe(true)
    expect((wrapper.get('[data-test="form-content"] textarea').element as HTMLTextAreaElement).value).toBe('周末维护')

    // 没改就再存一次，同样的原因也要重新标在字段上。
    vi.mocked(announcements.create).mockRejectedValueOnce(rejected()).mockResolvedValue(ROW)
    await click('[data-test="save-announcement"]')
    expect(errors()).toHaveLength(2)
    expect(wrapper.get('[data-test="form-content"]').classes()).toContain('is-error')
    await click('[data-test="save-announcement"]')
    expect(ElMessage.success).toHaveBeenCalledWith(t('common.saved'))
    expect(isOpen()).toBe(false)
  })

  it('starts clean after a rejected draft was abandoned', async () => {
    vi.mocked(announcements.create).mockRejectedValueOnce(rejected())
    await startNew()
    await setBound('start', new Date('2026-09-10T08:00:00Z'))
    await setBound('end', new Date('2026-09-10T09:00:00Z'))
    await click('[data-test="save-announcement"]')
    await vi.waitFor(() => expect(wrapper.get('[data-test="form-content"]').text()).toContain('内容含有不支持的字符'))
    await wrapper.findAll('.el-dialog__footer button').find((b) => b.text() === t('common.cancel'))!.trigger('click')
    await click('[data-test="create-announcement"]')
    await vi.waitFor(() => expect(wrapper.get('[data-test="form-content"]').text()).not.toContain('内容含有不支持的字符'))

    vi.mocked(announcements.create).mockResolvedValue(ROW)
    await wrapper.get('[data-test="form-content"] textarea').setValue('改期通知')
    await click('[data-test="save-announcement"]')
    expect(vi.mocked(announcements.create).mock.calls.slice(-1)[0]![0]).toMatchObject({ content: '改期通知', start_at: null, end_at: null })
  })

  it('reports a failed switch or delete instead of leaving the user to guess', async () => {
    vi.mocked(announcements.toggle).mockRejectedValue(new Error('公告已被删除'))
    vi.mocked(announcements.remove).mockRejectedValue(new Error('没有权限删除公告'))
    vi.spyOn(ElMessageBox, 'confirm').mockResolvedValue('confirm' as never)
    await open()
    await click('[data-test="toggle-a1"]')
    expect(errors()).toEqual(['公告已被删除'])
    expect(wrapper.get('[data-test="toggle-a1"]').text()).toBe(t('common.disable'))
    await click('[data-test="delete-a1"]')
    expect(errors()).toEqual(['公告已被删除', '没有权限删除公告'])
    expect(ElMessage.success).not.toHaveBeenCalled()
    expect(wrapper.find('[data-test="row-a1"]').exists()).toBe(true)
  })

  it('explains a failed list and recovers on retry', async () => {
    vi.mocked(announcements.list).mockRejectedValueOnce(new Error('数据库连接超时'))
    await open()
    const state = wrapper.get('.cm-state')
    expect(state.text()).toContain('数据库连接超时')
    expect(errors()).toEqual(['数据库连接超时'])
    await state.get('button').trigger('click')
    await flushPromises()
    expect(state.text()).toBe('')
    expect(wrapper.find('[data-test="row-a1"]').exists()).toBe(true)
  })

  it('says why no targets can be chosen while the list itself still shows', async () => {
    vi.mocked(relays.list).mockRejectedValue(new Error('没有权限查看运行时'))
    await open()
    expect(errors()).toEqual(['没有权限查看运行时'])
    expect(wrapper.find('[data-test="row-a1"]').exists()).toBe(true)
  })
})
