import { Blob as NodeBlob } from 'node:buffer'
import { mount, flushPromises, type VueWrapper } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import ElementPlus from 'element-plus'
import { i18n } from '@/i18n'
import { ApiError } from '@/api/client'
vi.mock('@/api/workspace', () => ({ workspace: { get: vi.fn().mockResolvedValue({ directory: '/home/ai/a', state: 'ready', branch: 'main' }), list: vi.fn().mockResolvedValue({ entries: [] }), read: vi.fn().mockResolvedValue({ content: 'original', data: 'b3JpZ2luYWw=', hash: 'h1', editable: true, size: 8, eof: true }), write: vi.fn(), gitStatus: vi.fn().mockResolvedValue({ files: [] }), gitDiff: vi.fn().mockResolvedValue({ path: 'notes.md', diff: '+hello', truncated: false }), archives: vi.fn().mockResolvedValue({ items: [{ id: 'a1', path: 'outputs/poster', kind: 'tar', size: 2048, archived_at: '2026-12-01T00:00:00Z', expires_at: '2026-12-31T00:00:00Z', url: 'https://platform.example.com/api/workspace-archives/a1?expires=1&signature=s' }] }), usage: vi.fn() } }))
import { workspace } from '@/api/workspace'
import WorkspaceDrawer from '@/components/WorkspaceDrawer.vue'
const saveButton = (wrapper: VueWrapper) => wrapper.findAll('button').find((b) => b.text() === i18n.global.t('workspaceFiles.save'))!
describe('WorkspaceDrawer', () => {
  beforeEach(() => { vi.clearAllMocks(); vi.stubGlobal('Blob', NodeBlob) })
  it('keeps draft and original hash when concurrent modification rejects saving', async () => {
    vi.mocked(workspace.write).mockRejectedValue(new ApiError(409, 40901, 'File changed'))
    const wrapper = mount(WorkspaceDrawer, { props: { botId: 'b1', visible: true }, global: { plugins: [ElementPlus, i18n] } })
    await flushPromises()
    const vm = wrapper.vm as unknown as { openFile: (p: string) => Promise<void>; draft: string; save: () => Promise<void> }
    await vm.openFile('AGENTS.md')
    vm.draft = 'my edits'
    await vm.save()
    expect(vm.draft).toBe('my edits')
    expect(workspace.write).toHaveBeenCalledWith('b1', { path: 'AGENTS.md', content: 'my edits', expected_hash: 'h1' })
    await flushPromises()
    expect(wrapper.text()).toContain(i18n.global.t('workspaceFiles.conflict'))
    expect(saveButton(wrapper).attributes('disabled')).toBeDefined()
    wrapper.unmount()
  })
  it('lets the draft be saved again after the employee was busy, without claiming the file was changed', async () => {
    const reason = 'AI 员工正在执行任务，结束后可修改或备份文件'
    vi.mocked(workspace.write).mockReset().mockRejectedValueOnce(new ApiError(409, 409, reason)).mockResolvedValueOnce({ hash: 'h2' })
    const wrapper = mount(WorkspaceDrawer, { props: { botId: 'b1', visible: true }, global: { plugins: [ElementPlus, i18n] } })
    await flushPromises()
    const vm = wrapper.vm as unknown as { openFile: (p: string) => Promise<void>; draft: string }
    await vm.openFile('AGENTS.md')
    vm.draft = 'my edits'
    await flushPromises()
    await saveButton(wrapper).trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain(reason)
    expect(wrapper.text()).not.toContain(i18n.global.t('workspaceFiles.conflict'))
    expect(vm.draft).toBe('my edits')
    expect(saveButton(wrapper).attributes('disabled')).toBeUndefined()
    await saveButton(wrapper).trigger('click')
    await flushPromises()
    expect(workspace.write).toHaveBeenCalledTimes(2)
    expect(wrapper.text()).not.toContain(reason)
    wrapper.unmount()
  })
  it('reads all chunks before editing and advances the expected hash after saving', async () => {
    vi.mocked(workspace.read).mockResolvedValueOnce({ content: 'first', data: btoa('first'), hash: 'h1', editable: true, size: 11, eof: false }).mockResolvedValueOnce({ content: 'second', data: btoa('second'), hash: 'h1', editable: true, size: 11, eof: true })
    vi.mocked(workspace.write).mockResolvedValueOnce({ hash: 'h2' }).mockResolvedValueOnce({ hash: 'h3' })
    const wrapper = mount(WorkspaceDrawer, { props: { botId: 'b1', visible: true }, global: { plugins: [ElementPlus, i18n] } })
    await flushPromises()
    const vm = wrapper.vm as unknown as { openFile: (p: string) => Promise<void>; draft: string; save: () => Promise<void> }
    await vm.openFile('notes.txt')
    expect(vm.draft).toBe('firstsecond')
    expect(workspace.read).toHaveBeenLastCalledWith('b1', 'notes.txt', 5)
    vm.draft = 'edit one'
    await vm.save()
    vm.draft = 'edit two'
    await vm.save()
    expect(workspace.write).toHaveBeenLastCalledWith('b1', { path: 'notes.txt', content: 'edit two', expected_hash: 'h2' })
    wrapper.unmount()
  })
  it('shows the diff of a changed file on demand', async () => {
    const wrapper = mount(WorkspaceDrawer, { props: { botId: 'b1', visible: true }, global: { plugins: [ElementPlus, i18n] } })
    await flushPromises()
    const vm = wrapper.vm as unknown as { openDiff: (p: string) => Promise<void> }
    await vm.openDiff('notes.md')
    expect(workspace.gitDiff).toHaveBeenCalledWith('b1', 'notes.md')
    wrapper.unmount()
  })
  it('lists archived deliverables with their download links', async () => {
    const wrapper = mount(WorkspaceDrawer, { props: { botId: 'b1', visible: true }, global: { plugins: [ElementPlus, i18n] } })
    await flushPromises()
    await (wrapper.vm as unknown as { loadArchives: () => Promise<void> }).loadArchives()
    await flushPromises()
    expect(workspace.archives).toHaveBeenCalledWith('b1')
    const link = wrapper.find('a[href^="https://platform.example.com/api/workspace-archives/a1"]')
    expect(link.text()).toBe('outputs/poster/')
    wrapper.unmount()
  })
  it('shows what the working directory holds, the warnings, and the copies left on other nodes', async () => {
    vi.mocked(workspace.usage).mockResolvedValue({
      usage: {
        working_dir: '/home/ai/a', measured_at: '2026-12-12T00:00:00Z', warnings: ['over_relay', 'stale_worktrees'],
        usage: {
          bytes: 6 * 1024 ** 3, files: 81000, transfer_files: 62000, transfer_bytes: 5 * 1024 ** 3, partial: false, disk: { total: 100 * 1024 ** 3, free: 20 * 1024 ** 3 },
          parts: { git: 1024 ** 3, worktrees: 3 * 1024 ** 3, deps: 1024 ** 3, caches: 0, tmp: 0, other: 1024 ** 3 },
          worktrees: { count: 4, stale: 1, stale_bytes: 1024 ** 3, items: [{ name: 'session-1', idle_days: 21, bytes: 1024 ** 3 }] },
        },
      },
      limits: { relay: { files: 50000, bytes: 4 * 1024 ** 3 }, direct: { files: 200000, bytes: 32 * 1024 ** 3 } },
      copies: [{ id: 'c1', bot_id: 'b1', bot_key: 'demo-bot', bot_name: 'Demo', relay_server_id: 'r1', relay_name: 'node-1 / claude', working_dir: '/home/ai/old', stage: 'full', source: 'switch', left_at: '2026-12-10T00:00:00Z', size_bytes: 2048, next_step: 'slim', next_at: '2026-12-17T00:00:00Z', error_code: null }],
    })
    const wrapper = mount(WorkspaceDrawer, { props: { botId: 'b1', visible: true }, global: { plugins: [ElementPlus, i18n] } })
    await flushPromises()
    await (wrapper.vm as unknown as { loadUsage: () => Promise<void> }).loadUsage()
    await flushPromises()
    expect(workspace.usage).toHaveBeenCalledWith('b1')
    expect(wrapper.findAll('[data-test="usage-warning"]')).toHaveLength(2)
    const parts = wrapper.find('[data-test="usage-parts"]').text()
    expect(parts).toContain('3.0 GB')
    expect(wrapper.text()).toContain('session-1')
    const copies = wrapper.find('[data-test="workspace-copies"]')
    expect(copies.text()).toContain('/home/ai/old')
    // 员工管理员只看，不带确认、撤销。
    expect(copies.find('[data-test="copy-drop"]').exists()).toBe(false)
    wrapper.unmount()
  })
})
