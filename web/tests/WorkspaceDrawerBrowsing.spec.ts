import { Blob as NodeBlob } from 'node:buffer'
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import ElementPlus, { ElMessageBox } from 'element-plus'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { ApiError } from '@/api/client'

vi.mock('@/api/workspace', () => ({ workspace: {
  get: vi.fn(), list: vi.fn(), read: vi.fn(), write: vi.fn(), initialize: vi.fn(),
  gitStatus: vi.fn(), gitDiff: vi.fn(), archives: vi.fn(), usage: vi.fn(),
} }))
import { workspace, type GitStatus, type WorkspaceEntry, type WorkspaceFile } from '@/api/workspace'
import { i18n } from '@/i18n'
import WorkspaceDrawer from '@/components/WorkspaceDrawer.vue'

const api = vi.mocked(workspace)
const t = (key: string) => i18n.global.t(`workspaceFiles.${key}`)
const dir = (path: string): WorkspaceEntry => ({ name: path.split('/').pop()!, path, type: 'directory', size: 0 })
const doc = (path: string): WorkspaceEntry => ({ name: path.split('/').pop()!, path, type: 'file', size: 5 })
const textFile = (content: string, hash = 'h1'): WorkspaceFile => ({ content, data: btoa(content), hash, editable: true, size: content.length, eof: true })
const tree: Record<string, WorkspaceEntry[]> = {
  '': [dir('docs'), doc('notes.md'), doc('todo.md')],
  docs: [dir('docs/api'), doc('docs/guide.md')],
  'docs/api': [doc('docs/api/index.md')],
}

let wrapper: VueWrapper
async function open() {
  wrapper = mount(WorkspaceDrawer, { props: { botId: 'b1', visible: true }, global: { plugins: [ElementPlus, i18n] }, attachTo: document.body })
  await flushPromises()
}
const button = (text: string, scope = '.el-drawer') => wrapper.get(scope).findAll('button').find((b) => b.text() === text)
async function click(text: string, scope?: string) {
  expect(button(text, scope), text).toBeDefined()
  await button(text, scope)!.trigger('click')
  await flushPromises()
}
const listed = () => wrapper.findAll('.file-list button').map((b) => b.text())
const entry = async (name: string) => {
  await wrapper.findAll('.file-list button').find((b) => b.text().endsWith(name))!.trigger('click')
  await flushPromises()
}
const folder = () => wrapper.get('.workspace-files-pane .file-toolbar code').text()
const editor = () => wrapper.get<HTMLTextAreaElement>('textarea[data-test="workspace-editor"]')
const tab = async (label: string) => {
  await wrapper.findAll('[role="tab"]').find((x) => x.text() === t(label))!.trigger('click')
  await flushPromises()
}
const alerts = () => wrapper.findAll('.el-alert').map((a) => a.text())
const pane = (name: string) => wrapper.get(`#pane-${name}`)

let blobs: Record<string, Blob> = {}
const downloads: { name: string; blob: Blob }[] = []

describe('WorkspaceDrawer used from its buttons', () => {
  beforeEach(() => {
    vi.resetAllMocks()
    vi.stubGlobal('Blob', NodeBlob)
    api.get.mockResolvedValue({ directory: '/home/ai/demo', state: 'ready' })
    api.list.mockImplementation(async (_id, path = '') => ({ entries: tree[path] ?? [] }))
    api.read.mockImplementation(async (_id, path) => textFile(`body of ${path}`, `hash-${path}`))
    blobs = {}
    downloads.length = 0
    // jsdom 没有对象 URL，也不会真的下载：记下链接指向的内容和文件名。
    let seq = 0
    URL.createObjectURL = vi.fn((blob: Blob) => { const url = `blob:demo/${++seq}`; blobs[url] = blob; return url }) as typeof URL.createObjectURL
    URL.revokeObjectURL = vi.fn((url: string) => { delete blobs[url] })
    vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(function (this: HTMLAnchorElement) { downloads.push({ name: this.download, blob: blobs[this.href]! }) })
  })
  afterEach(() => {
    wrapper.unmount()
    vi.useRealTimers()
    vi.restoreAllMocks()
    vi.unstubAllGlobals()
  })

  it('walks into folders and back up, listing each one', async () => {
    await open()
    expect(folder()).toBe('/')
    expect(listed()).toEqual(['▸ docs', 'notes.md', 'todo.md'])
    expect(button(t('parent'))!.attributes('disabled')).toBeDefined()
    await entry('docs')
    expect(folder()).toBe('/docs')
    expect(listed()).toEqual(['▸ api', 'guide.md'])
    await entry('api')
    expect(folder()).toBe('/docs/api')
    expect(listed()).toEqual(['index.md'])
    await click(t('parent'))
    expect(folder()).toBe('/docs')
    // 刷新停在当前目录，不跳回根目录。
    api.list.mockResolvedValueOnce({ entries: [doc('docs/new.md')], truncated: true })
    await click(t('refresh'), '.workspace-files-pane')
    expect(folder()).toBe('/docs')
    expect(listed()).toEqual(['new.md'])
    expect(alerts()).toContain(t('truncated'))
    await click(t('parent'))
    expect(folder()).toBe('/')
    expect(listed()).toEqual(['▸ docs', 'notes.md', 'todo.md'])
    expect(alerts()).toEqual([])
  })

  it('stays in the current folder and says why when a folder cannot be listed', async () => {
    await open()
    api.list.mockRejectedValueOnce(new ApiError(502, 502, '节点离线'))
    await entry('docs')
    expect(alerts()).toEqual(['节点离线'])
    expect(folder()).toBe('/')
    expect(listed()).toEqual(['▸ docs', 'notes.md', 'todo.md'])
  })

  it('opens a listed file for editing', async () => {
    await open()
    await entry('docs')
    await entry('guide.md')
    expect(wrapper.get('.file-editor strong').text()).toBe('docs/guide.md')
    expect(editor().element.value).toBe('body of docs/guide.md')
  })

  it('downloads the whole file under its own name, and the draft separately', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout'] })
    const part = (data: string, eof: boolean): WorkspaceFile => ({ content: null, data: btoa(data), hash: 'h1', editable: false, size: 8, eof })
    await open()
    await entry('docs')
    api.read.mockResolvedValueOnce(part('\x00\xffab', false))
    await entry('guide.md')
    expect(pane('files').text()).toContain(t('readOnly'))
    api.read.mockResolvedValueOnce(part('\x00\xffab', false)).mockResolvedValueOnce(part('cd', false)).mockResolvedValueOnce(part('ef', true))
    await click(t('download'))
    // 每一段都接着前面已读完的位置取。
    expect(api.read.mock.calls.slice(-2)).toEqual([['b1', 'docs/guide.md', 4], ['b1', 'docs/guide.md', 6]])
    expect(downloads.map((d) => d.name)).toEqual(['guide.md'])
    expect([...new Uint8Array(await downloads[0]!.blob.arrayBuffer())]).toEqual([0, 255, 97, 98, 99, 100, 101, 102])
    expect(Object.keys(blobs)).toHaveLength(1)
    vi.advanceTimersByTime(1000)
    expect(Object.keys(blobs)).toHaveLength(0)

    await click(t('parent'))
    await entry('notes.md')
    expect(button(t('downloadDraft'))).toBeUndefined()
    await editor().setValue('草稿内容')
    await click(t('downloadDraft'))
    expect(downloads[1]!.name).toBe('notes.md')
    expect(await downloads[1]!.blob.text()).toBe('草稿内容')
    // 「下载」给的是节点上的原文，不是没保存的草稿。
    await click(t('download'))
    expect(await downloads[2]!.blob.text()).toBe('body of notes.md')
  })

  it.each([['chart.PNG', 'image/png'], ['photo.jpg', 'image/jpeg'], ['anim.gif', 'image/gif'], ['cover.webp', 'image/webp']])('previews %s as an image', async (name, type) => {
    api.list.mockResolvedValue({ entries: [doc(name), doc('notes.md')] })
    await open()
    api.read.mockResolvedValueOnce({ content: null, data: btoa('IMG'), hash: 'h', editable: false, size: 3, eof: true })
    await entry(name)
    const shown = blobs[wrapper.get<HTMLImageElement>('.file-editor img').element.src]!
    expect(shown.type).toBe(type)
    expect(await shown.text()).toBe('IMG')
    // 换到别的文件后释放图片，不再显示。
    await entry('notes.md')
    expect(wrapper.find('.file-editor img').exists()).toBe(false)
    expect(Object.keys(blobs)).toHaveLength(0)
  })

  it('does not fetch an image over 10 MB just to preview it', async () => {
    api.list.mockResolvedValue({ entries: [doc('scan.png')] })
    await open()
    api.read.mockResolvedValueOnce({ content: null, data: btoa('IMG'), hash: 'h', editable: false, size: 10 * 1024 * 1024 + 1, eof: false })
    await entry('scan.png')
    expect(pane('files').text()).toContain(t('readOnly'))
    expect(wrapper.find('.file-editor img').exists()).toBe(false)
    expect(api.read).toHaveBeenCalledTimes(1)
  })

  it('loads the Git tab when it is opened and shows the diff of the clicked file', async () => {
    const status: GitStatus = {
      initialized: true, remote: 'https://git.example.com/team/demo.git', branch: 'feature', upstream: 'origin/feature', ahead: 2,
      head: { hash: 'abc1234', subject: 'add report', date: '2026-12-01' },
      files: [{ path: 'a.md', status: '??' }, { path: 'b.md', status: ' D' }, { path: 'c.md', status: 'R ' }, { path: 'd.md', status: 'A ' }, { path: 'e.md', status: ' M' }, { path: 'drafts/', status: '??' }],
      truncated: true,
    }
    api.gitStatus.mockResolvedValue(status)
    api.gitDiff.mockImplementation(async (_id, path) => ({ path, truncated: true, diff: '--- a/e.md\n+++ b/e.md\n@@ -1 +1 @@\n-old line\n+new line\n same' }))
    await open()
    expect(api.gitStatus).not.toHaveBeenCalled()
    await tab('git')
    expect(api.gitStatus).toHaveBeenCalledWith('b1')
    const summary = pane('git').get('.git-summary').text()
    for (const text of ['https://git.example.com/team/demo.git', 'feature', 'origin/feature', '2 个提交未推送', 'abc1234', 'add report']) expect(summary).toContain(text)
    expect(pane('git').findAll('.git-file').map((f) => [f.get('.git-path').text(), f.get('.git-kind').text()])).toEqual([
      ['a.md', t('gitUntracked')], ['b.md', t('gitDeleted')], ['c.md', t('gitRenamed')], ['d.md', t('gitAdded')], ['e.md', t('gitModified')], ['drafts/', t('gitUntracked')],
    ])
    // 未跟踪的整个目录没有单文件差异可看，点不了。
    expect(pane('git').findAll('.git-file').map((f) => f.attributes('disabled') !== undefined)).toEqual([false, false, false, false, false, true])
    expect(pane('git').text()).toContain(t('truncated'))
    expect(pane('git').text()).toContain(t('gitSelect'))
    await pane('git').findAll('.git-file')[4]!.trigger('click')
    await flushPromises()
    expect(api.gitDiff).toHaveBeenCalledWith('b1', 'e.md')
    expect(pane('git').get('.file-editor strong').text()).toBe('e.md')
    expect(pane('git').findAll('.git-diff span').map((l) => [l.text(), l.classes()[0]])).toEqual([
      ['--- a/e.md', 'diff-meta'], ['+++ b/e.md', 'diff-meta'], ['@@ -1 +1 @@', 'diff-hunk'], ['-old line', 'diff-del'], ['+new line', 'diff-add'], ['same', undefined],
    ])
    expect(pane('git').text()).toContain(t('gitDiffTruncated'))
    // 刷新后还在改动列表里的文件保留差异；已提交的就收起来，免得看着旧差异。
    await click(t('refresh'), '#pane-git')
    expect(pane('git').find('.git-diff').exists()).toBe(true)
    api.gitStatus.mockResolvedValue({ ...status, files: [] })
    await click(t('refresh'), '#pane-git')
    expect(pane('git').find('.git-diff').exists()).toBe(false)
    expect(pane('git').text()).toContain(t('gitClean'))
  })

  it('explains in the Git tab that the directory is not a repository yet', async () => {
    api.gitStatus.mockResolvedValue({ initialized: false })
    await open()
    await tab('git')
    expect(pane('git').text()).toContain(t('gitNotRepo'))
  })

  it('loads archived items when that tab is opened', async () => {
    api.archives.mockResolvedValue({ items: [{ id: 'a1', path: 'outputs/poster', kind: 'tar', size: 2048, archived_at: '2026-12-01T00:00:00Z', expires_at: '2026-12-31T00:00:00Z', url: 'https://platform.example.com/a1' }] })
    await open()
    expect(api.archives).not.toHaveBeenCalled()
    await tab('archives')
    expect(api.archives).toHaveBeenCalledWith('b1')
    expect(pane('archives').get('a[href="https://platform.example.com/a1"]').text()).toBe('outputs/poster/')
    api.archives.mockResolvedValue({ items: [] })
    await click(t('refresh'), '#pane-archives')
    expect(pane('archives').text()).toContain(t('archivesEmpty'))
  })

  it('loads the disk usage when that tab is opened', async () => {
    const limits = { relay: { files: 50000, bytes: 4 * 1024 ** 3 }, direct: { files: 200000, bytes: 32 * 1024 ** 3 } }
    api.usage.mockResolvedValue({ usage: null, limits, copies: [] })
    await open()
    expect(api.usage).not.toHaveBeenCalled()
    await tab('usage')
    expect(api.usage).toHaveBeenCalledWith('b1')
    expect(pane('usage').text()).toContain(t('usageEmpty'))
    api.usage.mockResolvedValue({ limits, copies: [], usage: { working_dir: '/home/ai/demo', measured_at: '2026-12-12T00:00:00Z', warnings: [], usage: {
      bytes: 6 * 1024 ** 3, files: 81000, transfer_files: 62000, transfer_bytes: 5 * 1024 ** 3, partial: false, disk: {}, parts: { git: 3 * 1024 ** 3 }, worktrees: { count: 0, stale: 0, stale_bytes: 0, items: [] },
    } } })
    await click(t('refresh'), '#pane-usage')
    expect(pane('usage').get('[data-test="usage-parts"]').text()).toContain('3.0 GB')
  })

  it('initializes a directory that is not ready and then shows its files', async () => {
    api.get.mockResolvedValue({ directory: '/home/ai/demo', state: 'failed', error: '克隆失败' })
    api.list.mockResolvedValue({ entries: [] })
    await open()
    expect(alerts()).toEqual(['克隆失败'])
    expect(listed()).toEqual([])
    // 第一次重试仍失败：原因要显示，按钮留着可以再点。
    api.initialize.mockRejectedValueOnce(new ApiError(502, 502, '节点离线'))
    await click(t('retry'))
    expect(alerts()).toEqual(['节点离线'])
    expect(button(t('retry'))!.classes()).not.toContain('is-loading')
    api.initialize.mockImplementationOnce(async () => {
      api.get.mockResolvedValue({ directory: '/home/ai/demo', state: 'ready' })
      api.list.mockResolvedValue({ entries: [doc('AGENTS.md')] })
      return { directory: '/home/ai/demo', state: 'ready' }
    })
    await click(t('retry'))
    expect(api.initialize).toHaveBeenLastCalledWith('b1')
    expect(wrapper.get('.workspace-status').text()).toContain(t('states.ready'))
    expect(listed()).toEqual(['AGENTS.md'])
    expect(alerts()).toEqual([])
    expect(button(t('retry'))).toBeUndefined()
  })

  it('offers the same button while the directory has never been prepared', async () => {
    api.get.mockResolvedValue({ directory: '/home/ai/demo', state: 'pending' })
    await open()
    await click(t('retry'))
    expect(api.initialize).toHaveBeenCalledWith('b1')
  })

  it('stops refreshing and releases the image when the page is left', async () => {
    vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval'] })
    api.list.mockResolvedValue({ entries: [doc('chart.png')] })
    await open()
    api.read.mockResolvedValueOnce({ content: null, data: btoa('IMG'), hash: 'h', editable: false, size: 3, eof: true })
    await entry('chart.png')
    expect(Object.keys(blobs)).toHaveLength(1)
    const before = api.get.mock.calls.length
    wrapper.unmount()
    vi.advanceTimersByTime(9000)
    expect(api.get).toHaveBeenCalledTimes(before)
    expect(Object.keys(blobs)).toHaveLength(0)
  })

  it('keeps refreshing the state every 3 seconds until the drawer is closed', async () => {
    vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval'] })
    api.get.mockResolvedValue({ directory: '/home/ai/demo', state: 'initializing' })
    await open()
    expect(button(t('retry'))).toBeUndefined()
    expect(wrapper.get('.workspace-status').text()).toContain(t('states.initializing'))
    api.get.mockResolvedValue({ directory: '/home/ai/demo', state: 'ready' })
    vi.advanceTimersByTime(3000)
    await flushPromises()
    expect(wrapper.get('.workspace-status').text()).toContain(t('states.ready'))
    // 一次查询失败不打断后面的刷新，也不弹错误。
    api.get.mockRejectedValueOnce(new ApiError(502, 502, '节点离线')).mockResolvedValue({ directory: '/home/ai/demo', state: 'migrating' })
    vi.advanceTimersByTime(3000)
    await flushPromises()
    expect(alerts()).toEqual([])
    vi.advanceTimersByTime(3000)
    await flushPromises()
    expect(wrapper.get('.workspace-status').text()).toContain(t('states.migrating'))
    await wrapper.setProps({ visible: false })
    const before = api.get.mock.calls.length
    vi.advanceTimersByTime(9000)
    await flushPromises()
    expect(api.get).toHaveBeenCalledTimes(before)
  })

  it('asks before opening another file over unsaved edits', async () => {
    const confirm = vi.spyOn(ElMessageBox, 'confirm').mockRejectedValueOnce('cancel')
    await open()
    await entry('notes.md')
    expect(confirm).not.toHaveBeenCalled()
    await editor().setValue('my edits')
    await entry('todo.md')
    expect(confirm).toHaveBeenLastCalledWith(t('discard'))
    expect(api.read).toHaveBeenCalledTimes(1)
    expect(wrapper.get('.file-editor strong').text()).toBe('notes.md')
    expect(editor().element.value).toBe('my edits')
    confirm.mockResolvedValueOnce('confirm' as never)
    await entry('todo.md')
    expect(wrapper.get('.file-editor strong').text()).toBe('todo.md')
    expect(editor().element.value).toBe('body of todo.md')
    // 新打开的文件没有改动，再换文件不用问。
    await entry('notes.md')
    expect(confirm).toHaveBeenCalledTimes(2)
  })

  it.each([
    ['the footer button', () => click(i18n.global.t('common.close'))],
    ['the corner cross', async () => { await wrapper.get('.el-drawer__close-btn').trigger('click'); await flushPromises() }],
  ])('asks before closing over unsaved edits with %s', async (_name, close) => {
    const confirm = vi.spyOn(ElMessageBox, 'confirm').mockRejectedValueOnce('cancel')
    await open()
    await entry('notes.md')
    await editor().setValue('my edits')
    await close()
    expect(confirm).toHaveBeenLastCalledWith(t('discard'))
    expect(wrapper.emitted('update:visible')).toBeUndefined()
    expect(editor().element.value).toBe('my edits')
    confirm.mockResolvedValueOnce('confirm' as never)
    await close()
    expect(wrapper.emitted('update:visible')).toContainEqual([false])
  })

  it('stays open while a save is still on its way', async () => {
    const confirm = vi.spyOn(ElMessageBox, 'confirm').mockResolvedValue('confirm' as never)
    let done!: (value: { hash: string }) => void
    api.write.mockImplementation(() => new Promise((resolve) => { done = resolve }))
    await open()
    await entry('notes.md')
    await editor().setValue('my edits')
    await click(t('save'))
    await wrapper.get('.el-drawer__close-btn').trigger('click')
    await flushPromises()
    expect(confirm).not.toHaveBeenCalled()
    expect(wrapper.emitted('update:visible')).toBeUndefined()
    done({ hash: 'h2' })
    await flushPromises()
    await wrapper.get('.el-drawer__close-btn').trigger('click')
    await flushPromises()
    expect(wrapper.emitted('update:visible')).toContainEqual([false])
  })

  it('closes without asking once the edits are saved', async () => {
    const confirm = vi.spyOn(ElMessageBox, 'confirm').mockRejectedValue('cancel')
    api.write.mockResolvedValue({ hash: 'h2' })
    await open()
    await entry('notes.md')
    await editor().setValue('my edits')
    await click(t('save'))
    expect(api.write).toHaveBeenCalledWith('b1', { path: 'notes.md', content: 'my edits', expected_hash: 'hash-notes.md' })
    await click(i18n.global.t('common.close'))
    expect(confirm).not.toHaveBeenCalled()
    expect(wrapper.emitted('update:visible')).toContainEqual([false])
  })

  it('explains a save conflict and stops further saves until the file is reopened', async () => {
    vi.spyOn(ElMessageBox, 'confirm').mockResolvedValue('confirm' as never)
    api.write.mockRejectedValue(new ApiError(409, 40901, 'File changed'))
    await open()
    await entry('notes.md')
    await editor().setValue('my edits')
    expect(button(t('save'))!.attributes('disabled')).toBeUndefined()
    await click(t('save'))
    expect(alerts()).toEqual(['File changed', t('conflict')])
    expect(wrapper.get('.file-editor .el-alert').text()).toBe(t('conflict'))
    expect(button(t('save'))!.attributes('disabled')).toBeDefined()
    await click(t('save'))
    expect(api.write).toHaveBeenCalledTimes(1)
    expect(editor().element.value).toBe('my edits')
    expect(button(t('downloadDraft'))).toBeDefined()
    await entry('notes.md')
    expect(wrapper.find('.file-editor .el-alert').exists()).toBe(false)
    await editor().setValue('merged edits')
    expect(button(t('save'))!.attributes('disabled')).toBeUndefined()
  })

  it('lets the user retry a save that failed for another reason', async () => {
    api.write.mockRejectedValueOnce(new ApiError(502, 502, '节点离线')).mockResolvedValueOnce({ hash: 'h2' })
    await open()
    await entry('notes.md')
    await editor().setValue('my edits')
    await click(t('save'))
    expect(alerts()).toEqual(['节点离线'])
    await click(t('save'))
    expect(api.write).toHaveBeenCalledTimes(2)
    expect(alerts()).toEqual([])
    expect(button(t('save'))!.attributes('disabled')).toBeDefined()
  })

  it('refuses to stitch a file together when it changes between two chunks', async () => {
    await open()
    await entry('notes.md')
    api.read
      .mockResolvedValueOnce({ content: 'first', data: btoa('first'), hash: 'h1', editable: true, size: 11, eof: false })
      .mockResolvedValueOnce({ content: 'second', data: btoa('second'), hash: 'h2', editable: true, size: 11, eof: true })
    await entry('todo.md')
    expect(alerts()).toEqual([t('conflict')])
    // 仍停在原来的文件上，拼坏的内容不进编辑框。
    expect(wrapper.get('.file-editor strong').text()).toBe('notes.md')
    expect(editor().element.value).toBe('body of notes.md')
  })
})
