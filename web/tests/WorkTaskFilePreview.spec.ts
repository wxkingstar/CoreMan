import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { i18n } from '@/i18n'

const api = vi.hoisted(() => ({
  attachments: vi.fn(),
  uploadAttachment: vi.fn(),
  attachmentUrl: (code: string, id: number) => `/files/${code}/${id}`,
  attachmentThumbUrl: (code: string, id: number) => `/files/${code}/${id}/thumbnail`,
}))
vi.mock('@/api/workTasks', () => ({ workTasks: api }))
const httpGet = vi.hoisted(() => vi.fn())
vi.mock('@/api/client', () => ({ http: { get: httpGet } }))

import WorkTaskAttachments from '@/components/workTasks/WorkTaskAttachments.vue'

const t = i18n.global.t
const MB = 1024 * 1024
let wrapper: VueWrapper
/** 交给浏览器显示的内容，按生成对象链接的先后。 */
let shown: Blob[]

async function open(...files: [filename: string, contentType: string][]) {
  api.attachments.mockResolvedValue(files.map(([filename, content_type], i) => (
    { id: i + 1, filename, content_type, size: 10, from: '李雷', added_at: null }
  )))
  wrapper = mount(WorkTaskAttachments, { props: { code: 'T-1' }, global: { plugins: [ElementPlus, i18n] }, attachTo: document.body })
  await flushPromises()
}
async function preview(filename: string) {
  await wrapper.findAll('[data-test="attachment-name"]').find(a => a.text() === filename)!.trigger('click')
  await flushPromises()
}
// 预览框挂在 body 上，不在组件自己的节点里。
const box = () => document.querySelector<HTMLElement>('[data-test="attachment-preview"]')
const part = <T extends Element = HTMLElement>(selector: string) => box()?.querySelector<T>(selector) ?? null
const failure = () => part('[data-test="attachment-preview-failed"]')

beforeEach(() => {
  vi.resetAllMocks()
  shown = []
  Object.assign(URL, {
    createObjectURL: (blob: Blob) => `blob:shown-${shown.push(blob)}`,
    revokeObjectURL: vi.fn(),
  })
  // 下载接口一律回 octet-stream，和上传时写的类型无关。
  httpGet.mockResolvedValue({ data: new Blob(['x'], { type: 'application/octet-stream' }) })
})
afterEach(() => {
  wrapper.unmount()
  document.body.innerHTML = ''
})

describe('PDF、视频、音频在页面上打开', () => {
  it.each([
    ['合同.pdf', 'iframe', 'application/pdf', ''],
    ['扫描件.PDF', 'iframe', 'application/pdf', ''],
    ['录屏.mov', 'video', 'video/quicktime', ''],
    ['录音.mp3', 'audio', 'audio/mpeg', ''],
    // 群里发来的录屏常常没有扩展名，只能照上传时的类型。
    ['录屏', 'video', 'video/webm', 'video/webm'],
  ])('%s 用 %s 显示', async (filename, tag, type, uploadedAs) => {
    // 类型要按文件补回来，浏览器才认。
    await open([filename, uploadedAs || 'application/octet-stream'])
    await preview(filename)
    expect(httpGet).toHaveBeenCalledWith('/files/T-1/1', expect.objectContaining({ responseType: 'blob' }))
    expect(part(tag)?.getAttribute('src')).toBe('blob:shown-1')
    expect(shown.map(b => b.type)).toEqual([type])
    if (tag !== 'iframe') expect(part(tag)?.hasAttribute('controls')).toBe(true)
  })
})

describe('网页内容不会被当成网页打开', () => {
  // 类型是上传的人写的，内嵌框和本站同源，所以只按 PDF 交给浏览器。
  it('名字是 PDF、类型写成网页的，仍按 PDF 显示', async () => {
    await open(['合同.pdf', 'text/html'])
    await preview('合同.pdf')
    expect(part('iframe')).not.toBeNull()
    expect(shown.map(b => b.type)).toEqual(['application/pdf'])
  })

  it('网页文件只显示源码文字', async () => {
    httpGet.mockResolvedValue({ data: '<h1 id="page">你好</h1>' })
    await open(['a.html', 'text/html'])
    await preview('a.html')
    expect(part('[data-test="attachment-preview-text"]')?.textContent).toBe('<h1 id="page">你好</h1>')
    expect(part('#page')).toBeNull()
    expect(part('iframe')).toBeNull()
    expect(shown).toEqual([])
  })
})

describe('预览不了的时候', () => {
  it('取不到文件：说明原因并给下载链接，关掉后别的文件照样能看', async () => {
    httpGet.mockRejectedValueOnce(new Error('404'))
    await open(['合同.pdf', ''], ['说明.pdf', ''])
    await preview('合同.pdf')
    expect(failure()?.textContent).toContain(t('workTasks.attachments.previewFailed'))
    expect(failure()?.querySelector('a')?.getAttribute('href')).toBe('/files/T-1/1')
    expect(part('iframe')).toBeNull()
    part('[data-test="attachment-preview-close"]')!.click()
    await flushPromises()
    await preview('说明.pdf')
    expect(failure()).toBeNull()
    expect(part('iframe')).not.toBeNull()
  })

  it.each([['图.png', 'img'], ['录屏.mkv', 'video'], ['录音.flac', 'audio']])('浏览器放不了 %s：换成说明和下载链接', async (filename, tag) => {
    await open([filename, ''])
    await preview(filename)
    expect(failure()).toBeNull()
    part(tag)!.dispatchEvent(new Event('error'))
    await flushPromises()
    expect(part(tag)).toBeNull()
    expect(failure()?.querySelector('a')?.getAttribute('href')).toBe('/files/T-1/1')
  })

  it('文本超过 1MB 只显示开头并说明，刚好 1MB 的显示全文', async () => {
    const notice = t('workTasks.attachments.previewTruncated')
    const body = () => part('[data-test="attachment-preview-text"]')?.textContent ?? ''
    httpGet.mockResolvedValueOnce({ data: `first${'a'.repeat(MB)}last` }).mockResolvedValueOnce({ data: 'a'.repeat(MB) })
    await open(['大.log', ''], ['小.log', ''])
    await preview('大.log')
    expect(body().length).toBe(MB)
    expect(body().startsWith('first')).toBe(true)
    expect(box()?.textContent).toContain(notice)
    part('[data-test="attachment-preview-close"]')!.click()
    await flushPromises()
    await preview('小.log')
    expect(body().length).toBe(MB)
    expect(box()?.textContent).not.toContain(notice)
  })

  it('点空白处关闭，点在内容上不关', async () => {
    httpGet.mockResolvedValue({ data: 'hello' })
    await open(['说明.txt', ''])
    await preview('说明.txt')
    part('[data-test="attachment-preview-text"]')!.click()
    await flushPromises()
    expect(box()).not.toBeNull()
    part('[data-test="attachment-preview-stage"]')!.click()
    await flushPromises()
    expect(box()).toBeNull()
  })
})

describe('选文件上传', () => {
  it('点上传框打开选文件', async () => {
    await open()
    const opened = vi.fn()
    wrapper.get('[data-test="attachment-picker"]').element.addEventListener('click', opened)
    await wrapper.get('[data-test="attachment-drop"]').trigger('click')
    expect(opened).toHaveBeenCalledTimes(1)
  })

  it('拖进来经过里面的元素时一直提示，拖走才收起，也不上传', async () => {
    await open()
    const root = wrapper.get('[data-test="work-task-attachments"]')
    const dataTransfer = { types: ['Files'], files: [], dropEffect: 'none' }
    const drop = wrapper.get('[data-test="attachment-drop"]')
    // 光标移到里面的元素上时，先进里面、再离开外面，各报一次。
    await root.trigger('dragenter', { dataTransfer })
    await drop.trigger('dragenter', { dataTransfer })
    await root.trigger('dragleave', { dataTransfer })
    expect(root.classes()).toContain('dragging')
    expect(drop.text()).toContain(t('workTasks.attachments.dropNow'))
    await drop.trigger('dragleave', { dataTransfer })
    expect(root.classes()).not.toContain('dragging')
    expect(drop.text()).toContain(t('workTasks.attachments.drop'))
    expect(drop.text()).not.toContain(t('workTasks.attachments.dropNow'))
    // 再拖一次照样提示。
    await root.trigger('dragenter', { dataTransfer })
    expect(root.classes()).toContain('dragging')
    expect(api.uploadAttachment).not.toHaveBeenCalled()
  })

  it('松手放下之后再拖进来又拖走，提示照样收起', async () => {
    await open()
    const root = wrapper.get('[data-test="work-task-attachments"]')
    const dataTransfer = { types: ['Files'], files: [], dropEffect: 'none' }
    await root.trigger('dragenter', { dataTransfer })
    await root.trigger('drop', { dataTransfer })
    expect(root.classes()).not.toContain('dragging')
    await root.trigger('dragenter', { dataTransfer })
    await root.trigger('dragleave', { dataTransfer })
    expect(root.classes()).not.toContain('dragging')
  })
})
