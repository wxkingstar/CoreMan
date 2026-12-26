import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus, { ElMessage, ElMessageBox } from 'element-plus'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { i18n } from '@/i18n'

const api = vi.hoisted(() => ({
  attachments: vi.fn(),
  uploadAttachment: vi.fn(),
  deleteAttachment: vi.fn(),
  attachmentUrl: (code: string, id: number) => `/api/admin/work-tasks/${code}/attachments/${id}/download`,
  attachmentThumbUrl: (code: string, id: number) => `/api/admin/work-tasks/${code}/attachments/${id}/thumbnail`,
}))
vi.mock('@/api/workTasks', () => ({ workTasks: api }))
const httpGet = vi.hoisted(() => vi.fn())
vi.mock('@/api/client', () => ({ http: { get: httpGet } }))

import WorkTaskAttachments from '@/components/workTasks/WorkTaskAttachments.vue'

function mountIt() {
  return mount(WorkTaskAttachments, { props: { code: 'T-1' }, global: { plugins: [ElementPlus, i18n] }, attachTo: document.body })
}

function file(name: string, type = ''): File {
  return new File(['x'], name, { type })
}

describe('WorkTaskAttachments', () => {
  beforeEach(() => {
    api.attachments.mockReset()
    api.uploadAttachment.mockReset()
    api.deleteAttachment.mockReset()
    httpGet.mockReset()
  })

  it('图片直接显示缩略图，点缩略图全屏预览；太大的和取不到的照旧显示色块', async () => {
    api.attachments.mockResolvedValue([
      { id: 1, filename: '现场.jpg', content_type: '', size: 2048, from: '李雷', added_at: null, can_delete: true },
      { id: 2, filename: '原图.png', content_type: 'image/png', size: 30 * 1024 * 1024, from: '李雷', added_at: null },
      { id: 3, filename: '坏图.png', content_type: 'image/png', size: 10, from: '李雷', added_at: null },
      { id: 4, filename: '说明.txt', content_type: 'text/plain', size: 10, from: '李雷', added_at: null },
    ])
    httpGet.mockImplementation((url: string) => (url.includes('/3/') ? Promise.reject(new Error('404')) : Promise.resolve({ data: new Blob(['x']) })))
    api.deleteAttachment.mockResolvedValue(null)
    const created = vi.fn(() => 'blob:thumb')
    const revoked = vi.fn()
    Object.assign(URL, { createObjectURL: created, revokeObjectURL: revoked })
    const confirm = vi.spyOn(ElMessageBox, 'confirm').mockResolvedValue('confirm' as never)
    const wrapper = mountIt()
    await flushPromises()
    expect(httpGet.mock.calls.map((c) => c[0])).toEqual([
      '/api/admin/work-tasks/T-1/attachments/1/thumbnail',
      '/api/admin/work-tasks/T-1/attachments/3/thumbnail',
      '/api/admin/work-tasks/T-1/attachments/3/download',
    ])
    expect((created.mock.calls[0] as unknown as [Blob])[0].type).toBe('image/webp')
    const thumbs = wrapper.findAll('[data-test="attachment-thumb"]')
    expect(thumbs).toHaveLength(1)
    expect(thumbs[0].find('img').attributes('src')).toBe('blob:thumb')
    expect(wrapper.findAll('[data-test="attachment-badge"]').map((b) => b.text())).toEqual(['PNG', 'PNG', 'TXT'])
    await thumbs[0].trigger('click')
    await flushPromises()
    expect(document.querySelector('[data-test="attachment-preview-image"]')).not.toBeNull()
    ;(document.querySelector('[data-test="attachment-preview-close"]') as HTMLElement).click()
    await flushPromises()
    revoked.mockClear()
    await wrapper.find('[data-test="attachment-delete"]').trigger('click')
    await flushPromises()
    expect(revoked).toHaveBeenCalledWith('blob:thumb')
    confirm.mockRestore()
    wrapper.unmount()
  })

  it('缩略图同时最多取两张，取完一张再接下一张', async () => {
    api.attachments.mockResolvedValue([1, 2, 3, 4, 5].map((id) => (
      { id, filename: `图${id}.png`, content_type: 'image/png', size: 10, from: '李雷', added_at: null }
    )))
    const pending: Array<() => void> = []
    httpGet.mockImplementation(() => new Promise((resolve) => { pending.push(() => resolve({ data: new Blob(['x']) })) }))
    Object.assign(URL, { createObjectURL: vi.fn(() => 'blob:thumb'), revokeObjectURL: vi.fn() })
    const wrapper = mountIt()
    await flushPromises()
    expect(httpGet).toHaveBeenCalledTimes(2)
    pending.shift()!()
    await flushPromises()
    expect(httpGet).toHaveBeenCalledTimes(3)
    while (pending.length) {
      pending.shift()!()
      await flushPromises()
    }
    expect(httpGet).toHaveBeenCalledTimes(5)
    expect(wrapper.findAll('[data-test="attachment-thumb"]')).toHaveLength(5)
    wrapper.unmount()
  })

  it('缩略图滚到附近才取', async () => {
    const observed: Element[] = []
    let notify: (entries: Array<{ isIntersecting: boolean; target: Element }>) => void = () => {}
    vi.stubGlobal('IntersectionObserver', class {
      constructor(cb: typeof notify) { notify = cb }
      observe(el: Element) { observed.push(el) }
      unobserve() {}
      disconnect() {}
    })
    try {
      api.attachments.mockResolvedValue([
        { id: 1, filename: '现场.jpg', content_type: 'image/jpeg', size: 10, from: '李雷', added_at: null },
      ])
      httpGet.mockResolvedValue({ data: new Blob(['x']) })
      Object.assign(URL, { createObjectURL: vi.fn(() => 'blob:thumb'), revokeObjectURL: vi.fn() })
      const wrapper = mountIt()
      await flushPromises()
      expect(observed.length).toBeGreaterThan(0)
      expect(httpGet).not.toHaveBeenCalled()
      notify([{ isIntersecting: true, target: observed[0] }])
      await flushPromises()
      expect(httpGet).toHaveBeenCalledWith('/api/admin/work-tasks/T-1/attachments/1/thumbnail', expect.anything())
      expect(wrapper.find('[data-test="attachment-thumb"]').exists()).toBe(true)
      wrapper.unmount()
    } finally {
      vi.unstubAllGlobals()
    }
  })

  it('浏览器显示不了的图片退回色块', async () => {
    api.attachments.mockResolvedValue([
      { id: 5, filename: '手机.heic', content_type: '', size: 10, from: '李雷', added_at: null },
    ])
    httpGet.mockResolvedValue({ data: new Blob(['x']) })
    Object.assign(URL, { createObjectURL: vi.fn(() => 'blob:heic'), revokeObjectURL: vi.fn() })
    const wrapper = mountIt()
    await flushPromises()
    await wrapper.find('[data-test="attachment-thumb"] img').trigger('error')
    expect(wrapper.find('[data-test="attachment-thumb"]').exists()).toBe(false)
    expect(wrapper.find('[data-test="attachment-badge"]').text()).toBe('HEIC')
    wrapper.unmount()
  })

  it('标出每个文件的类型', async () => {
    api.attachments.mockResolvedValue([
      { id: 1, filename: '退货率.xlsx', content_type: 'application/octet-stream', size: 2048, from: '李雷', added_at: null },
      { id: 2, filename: '截图', content_type: 'image/png', size: 10, from: '群里发的', added_at: null },
      { id: 3, filename: '合同.PDF', content_type: '', size: 10, from: '任务页上传', added_at: null },
    ])
    const wrapper = mountIt()
    await flushPromises()
    const badges = wrapper.findAll('[data-test="attachment-badge"]').map((b) => b.text())
    const kinds = wrapper.findAll('[data-test="attachment-badge"]').map((b) => b.attributes('title'))
    expect(badges).toEqual(['XLSX', '图片', 'PDF'])
    expect(kinds).toEqual(['表格', '图片', 'PDF 文档'])
    expect(wrapper.find('[data-test="attachment-badge"]').classes()).toContain('k-sheet')
    expect(wrapper.text()).toContain('2.0 KB')
    wrapper.unmount()
  })

  it('拖进来的多个文件逐个上传，完了刷新列表', async () => {
    api.attachments.mockResolvedValueOnce([]).mockResolvedValue([
      { id: 1, filename: 'a.txt', content_type: 'text/plain', size: 1, from: '李雷', added_at: null },
      { id: 2, filename: 'b.zip', content_type: 'application/zip', size: 1, from: '李雷', added_at: null },
    ])
    api.uploadAttachment.mockResolvedValue({})
    const wrapper = mountIt()
    await flushPromises()
    const root = wrapper.find('[data-test="work-task-attachments"]')
    const dataTransfer = { types: ['Files'], files: [file('a.txt'), file('b.zip')], dropEffect: 'none' }
    await root.trigger('dragenter', { dataTransfer })
    expect(root.classes()).toContain('dragging')
    expect(wrapper.text()).toContain('松开即上传')
    await root.trigger('drop', { dataTransfer })
    expect(root.classes()).not.toContain('dragging')
    await flushPromises()
    expect(api.uploadAttachment.mock.calls.map((c) => (c[1] as File).name)).toEqual(['a.txt', 'b.zip'])
    expect(wrapper.findAll('[data-test="attachment-item"]')).toHaveLength(2)
    wrapper.unmount()
  })

  it('拖的不是文件（比如选中的文字）不进拖拽状态', async () => {
    api.attachments.mockResolvedValue([])
    const wrapper = mountIt()
    await flushPromises()
    const root = wrapper.find('[data-test="work-task-attachments"]')
    await root.trigger('dragenter', { dataTransfer: { types: ['text/plain'], files: [] } })
    expect(root.classes()).not.toContain('dragging')
    wrapper.unmount()
  })

  it('一个失败不影响其他文件', async () => {
    api.attachments.mockResolvedValue([])
    api.uploadAttachment.mockRejectedValueOnce(new Error('单个文件不能超过 100MB')).mockResolvedValue({})
    const wrapper = mountIt()
    await flushPromises()
    const input = wrapper.find('[data-test="attachment-picker"]')
    Object.defineProperty(input.element, 'files', { value: [file('big.mp4'), file('ok.md')], configurable: true })
    await input.trigger('change')
    await flushPromises()
    expect(api.uploadAttachment).toHaveBeenCalledTimes(2)
    expect(document.body.textContent).toContain('big.mp4 上传失败：单个文件不能超过 100MB')
    expect(api.attachments).toHaveBeenCalledTimes(2)
    wrapper.unmount()
  })

  it('能删的才有删除按钮，确认后删掉', async () => {
    api.attachments.mockResolvedValue([
      { id: 1, filename: 'mine.txt', content_type: 'text/plain', size: 1, from: '李雷', added_at: null, can_delete: true },
      { id: 2, filename: 'theirs.txt', content_type: 'text/plain', size: 1, from: '韩梅梅', added_at: null, can_delete: false },
    ])
    api.deleteAttachment.mockResolvedValue(null)
    const confirm = vi.spyOn(ElMessageBox, 'confirm').mockResolvedValue('confirm' as never)
    const wrapper = mountIt()
    await flushPromises()
    const buttons = wrapper.findAll('[data-test="attachment-delete"]')
    expect(buttons).toHaveLength(1)
    await buttons[0].trigger('click')
    await flushPromises()
    expect(confirm).toHaveBeenCalledWith(expect.stringContaining('mine.txt'), expect.any(String), expect.any(Object))
    expect(api.deleteAttachment).toHaveBeenCalledWith('T-1', 1)
    expect(wrapper.findAll('[data-test="attachment-item"]').map((x) => x.text())).toEqual([expect.stringContaining('theirs.txt')])
    confirm.mockRestore()
    wrapper.unmount()
  })

  it('取消确认就不删', async () => {
    api.attachments.mockResolvedValue([
      { id: 1, filename: 'mine.txt', content_type: 'text/plain', size: 1, from: '李雷', added_at: null, can_delete: true },
    ])
    const confirm = vi.spyOn(ElMessageBox, 'confirm').mockRejectedValue('cancel')
    const wrapper = mountIt()
    await flushPromises()
    await wrapper.find('[data-test="attachment-delete"]').trigger('click')
    await flushPromises()
    expect(api.deleteAttachment).not.toHaveBeenCalled()
    expect(wrapper.findAll('[data-test="attachment-item"]')).toHaveLength(1)
    confirm.mockRestore()
    wrapper.unmount()
  })

  it('图片点文件名全屏预览，Esc 关闭', async () => {
    api.attachments.mockResolvedValue([
      { id: 7, filename: '截图.png', content_type: 'application/octet-stream', size: 10, from: '李雷', added_at: null },
    ])
    httpGet.mockResolvedValue({ data: new Blob(['png']) })
    const created = vi.fn(() => 'blob:preview')
    const revoked = vi.fn()
    Object.assign(URL, { createObjectURL: created, revokeObjectURL: revoked })
    const wrapper = mountIt()
    await flushPromises()
    await wrapper.find('[data-test="attachment-name"]').trigger('click')
    await flushPromises()
    expect(httpGet).toHaveBeenCalledWith('/api/admin/work-tasks/T-1/attachments/7/download', expect.objectContaining({ responseType: 'blob' }))
    expect((created.mock.calls[created.mock.calls.length - 1] as unknown as [Blob])[0].type).toBe('image/png')
    const img = document.querySelector('[data-test="attachment-preview-image"]') as HTMLImageElement
    expect(img.getAttribute('src')).toBe('blob:preview')
    window.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape' }))
    await flushPromises()
    expect(document.querySelector('[data-test="attachment-preview"]')).toBeNull()
    expect(revoked).toHaveBeenCalledWith('blob:preview')
    wrapper.unmount()
  })

  it('文本按纯文本显示（点预览图标打开），点关闭按钮关掉', async () => {
    api.attachments.mockResolvedValue([
      { id: 8, filename: 'notes.md', content_type: 'text/markdown', size: 10, from: '李雷', added_at: null },
    ])
    httpGet.mockResolvedValue({ data: '<b>hi</b>' })
    const wrapper = mountIt()
    await flushPromises()
    await wrapper.find('[data-test="attachment-preview-button"]').trigger('click')
    await flushPromises()
    const pre = document.querySelector('[data-test="attachment-preview-text"]') as HTMLElement
    expect(pre.textContent).toBe('<b>hi</b>')
    expect(pre.querySelector('b')).toBeNull()
    ;(document.querySelector('[data-test="attachment-preview-close"]') as HTMLElement).click()
    await flushPromises()
    expect(document.querySelector('[data-test="attachment-preview"]')).toBeNull()
    wrapper.unmount()
  })

  it('不能预览的类型没有预览图标，照旧下载', async () => {
    api.attachments.mockResolvedValue([
      { id: 9, filename: '报表.xlsx', content_type: '', size: 10, from: '李雷', added_at: null },
    ])
    httpGet.mockReset()
    const wrapper = mountIt()
    await flushPromises()
    expect(wrapper.find('[data-test="attachment-preview-button"]').exists()).toBe(false)
    const link = wrapper.find('[data-test="attachment-name"]')
    const event = new MouseEvent('click', { cancelable: true, bubbles: true })
    link.element.dispatchEvent(event)
    await flushPromises()
    expect(event.defaultPrevented).toBe(false)
    expect(httpGet).not.toHaveBeenCalled()
    expect(document.querySelector('[data-test="attachment-preview"]')).toBeNull()
    wrapper.unmount()
  })

  it('缩略图取不到时退回原图', async () => {
    api.attachments.mockResolvedValue([
      { id: 3, filename: '现场.png', content_type: 'image/png', size: 10, from: '李雷', added_at: null },
    ])
    httpGet.mockRejectedValueOnce(new Error('415')).mockResolvedValue({ data: new Blob(['png']) })
    Object.assign(URL, { createObjectURL: vi.fn(() => 'blob:orig'), revokeObjectURL: vi.fn() })
    const wrapper = mountIt()
    await flushPromises()
    expect(httpGet.mock.calls.map((c) => c[0])).toEqual([
      '/api/admin/work-tasks/T-1/attachments/3/thumbnail',
      '/api/admin/work-tasks/T-1/attachments/3/download',
    ])
    expect(wrapper.find('[data-test="attachment-thumb"]').exists()).toBe(true)
    wrapper.unmount()
  })

  it('原图太大时缩略图取不到就不再下原图', async () => {
    api.attachments.mockResolvedValue([
      { id: 4, filename: '大图.jpg', content_type: 'image/jpeg', size: 15 * 1024 * 1024, from: '李雷', added_at: null },
    ])
    httpGet.mockRejectedValue(new Error('415'))
    const wrapper = mountIt()
    await flushPromises()
    expect(httpGet.mock.calls.map((c) => c[0])).toEqual(['/api/admin/work-tasks/T-1/attachments/4/thumbnail'])
    expect(wrapper.find('[data-test="attachment-thumb"]').exists()).toBe(false)
    wrapper.unmount()
  })

  const row = { id: 1, filename: '说明.txt', content_type: 'text/plain', size: 10, from: '李雷', added_at: null, can_delete: true }

  it('列表取不到时写明原因、能重试，不当成没有附件', async () => {
    api.attachments.mockRejectedValueOnce(new Error('网络不通')).mockResolvedValueOnce([row])
    const wrapper = mountIt()
    await flushPromises()
    expect(wrapper.text()).toContain(i18n.global.t('common.loadFailed'))
    expect(wrapper.text()).toContain('网络不通')
    await wrapper.findAll('button').find((b) => b.text() === i18n.global.t('workspace.retry'))!.trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('说明.txt')
    expect(wrapper.text()).not.toContain('网络不通')
    wrapper.unmount()
  })

  it('上传后重新取列表失败，已经列出的附件还在', async () => {
    api.attachments.mockResolvedValueOnce([row]).mockRejectedValueOnce(new Error('网络不通'))
    api.uploadAttachment.mockResolvedValue(null)
    vi.spyOn(ElMessage, 'success').mockReturnValueOnce({ close: () => {} })
    const wrapper = mountIt()
    await flushPromises()
    const picker = wrapper.find('[data-test="attachment-picker"]')
    Object.defineProperty(picker.element, 'files', { value: [file('新.txt')], configurable: true })
    await picker.trigger('change')
    await flushPromises()
    expect(api.attachments).toHaveBeenCalledTimes(2)
    expect(wrapper.text()).toContain('说明.txt')
    expect(wrapper.text()).toContain('网络不通')
    wrapper.unmount()
  })

  it('删除失败时说明原因，文件还在、还能再删', async () => {
    api.attachments.mockResolvedValue([row])
    api.deleteAttachment.mockRejectedValueOnce(new Error('没有权限删除'))
    const confirm = vi.spyOn(ElMessageBox, 'confirm').mockResolvedValue('confirm' as never)
    const error = vi.spyOn(ElMessage, 'error').mockReturnValue({ close: () => {} })
    const wrapper = mountIt()
    await flushPromises()
    await wrapper.get('[data-test="attachment-delete"]').trigger('click')
    await flushPromises()
    expect(error).toHaveBeenCalledWith('没有权限删除')
    expect(wrapper.text()).toContain('说明.txt')
    expect(wrapper.get('[data-test="attachment-delete"]').attributes('disabled')).toBeUndefined()
    confirm.mockRestore(); error.mockRestore()
    wrapper.unmount()
  })
})
