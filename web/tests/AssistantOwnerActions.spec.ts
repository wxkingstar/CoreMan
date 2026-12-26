import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import ElementPlus, { ElMessage, ElMessageBox } from 'element-plus'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type { Component } from 'vue'

vi.mock('@/api/myAssistant', async (original) => ({
  ...(await original<typeof import('@/api/myAssistant')>()),
  myAssistant: {
    board: vi.fn(), declineGap: vi.fn(), grantGap: vi.fn(), requestGap: vi.fn(),
    notes: vi.fn(), page: vi.fn(), pageLinks: vi.fn(), renamePage: vi.fn(), savePage: vi.fn(),
    importArchive: vi.fn(),
  },
}))

import { ApiError } from '@/api/client'
import { myAssistant, type Board, type BoardGap, type ImportPlan, type NoteEntry, type NotePage } from '@/api/myAssistant'
import AssistantBoard from '@/components/assistant/AssistantBoard.vue'
import AssistantNotes from '@/components/assistant/AssistantNotes.vue'
import AssistantTransfer from '@/components/assistant/AssistantTransfer.vue'
import { i18n } from '@/i18n'

const t = i18n.global.t
let wrapper: VueWrapper
async function render(component: Component) {
  wrapper = mount(component, { global: { plugins: [ElementPlus, i18n] } })
  await flushPromises()
}
const click = async (selector: string) => { await wrapper.get(selector).trigger('click'); await flushPromises() }

beforeEach(() => {
  vi.restoreAllMocks()
  for (const api of Object.values(myAssistant)) vi.mocked(api).mockReset()
  for (const kind of ['success', 'warning', 'error'] as const) vi.spyOn(ElMessage, kind).mockReturnValue({ close: () => {} })
})
afterEach(() => wrapper.unmount())

describe('gaps on the assistant board', () => {
  const gap = (over: Partial<BoardGap>): BoardGap => ({
    id: 'G001', kind: 'business_system', key: 'orders', need: '查订单', status: 'open', fix: 'self_grant', need_write: false,
    hint: '', followups: [], request: null, stage: 'owner', ...over,
  })
  const board: Board = {
    today: '2026-11-18', bot_id: 'b1', approvals: [], approvals_total: 0,
    counts: { owner: 0, working: 0, others: 0, scheduled: 0, stalled: 0 },
    groups: { owner: [], working: [], others: [], scheduled: [], stalled: [] },
    gaps: [gap({}), gap({ id: 'G002', fix: 'request' })],
  }

  // 开通权限、不再提醒、向管理员申请都有后果：点了取消或右上角关掉，必须什么都没发生，再点一次仍能照常做。
  it.each([
    { action: 'grant', button: '[data-test="gap-G001"] [data-test="gap-grant"]', box: 'confirm', api: 'grantGap', sent: ['G001'] },
    { action: 'decline', button: '[data-test="gap-G001"] [data-test="gap-decline"]', box: 'confirm', api: 'declineGap', sent: ['G001'] },
    { action: 'request', button: '[data-test="gap-G002"] [data-test="gap-request"]', box: 'prompt', api: 'requestGap', sent: ['G002', '核对退款'] },
  ] as const)('does nothing when the confirmation is cancelled: $action', async ({ button, box, api, sent }) => {
    vi.mocked(myAssistant.board).mockResolvedValue(board)
    vi.mocked(myAssistant[api]).mockResolvedValue({ status: 'resolved' } as never)
    vi.spyOn(ElMessageBox, box).mockRejectedValueOnce('cancel').mockRejectedValueOnce('close').mockResolvedValueOnce({ value: ' 核对退款 ', action: 'confirm' } as never)
    await render(AssistantBoard)
    await click(button)
    await click(button)
    expect(ElMessageBox[box]).toHaveBeenCalledTimes(2)
    expect(myAssistant[api]).not.toHaveBeenCalled()
    expect(myAssistant.board).toHaveBeenCalledTimes(1)
    for (const kind of ['success', 'warning', 'error'] as const) expect(ElMessage[kind]).not.toHaveBeenCalled()
    await click(button)
    expect(vi.mocked(myAssistant[api]).mock.calls).toEqual([sent])
    expect(myAssistant.board).toHaveBeenCalledTimes(2)
  })
})

describe('knowledge pages', () => {
  const entry: NoteEntry = {
    path: '规则/口吻', title: '口吻', summary: '口吻规则', pinned: true, version: 3, size: 120,
    updated_by: 'assistant', updated_at: '2026-11-12T08:00:00Z',
  }
  const page: NotePage = { ...entry, body: '回复要短。' }
  const field = (label: string) => wrapper.findAll('[data-test="editor"] .el-form-item')
    .find((item) => item.get('.el-form-item__label').text() === t('assistant.notes.' + label))!
    .get<HTMLInputElement | HTMLTextAreaElement>('input, textarea')

  beforeEach(async () => {
    vi.mocked(myAssistant.notes).mockResolvedValue({ items: [entry], locked: false })
    vi.mocked(myAssistant.page).mockResolvedValue(page)
    vi.mocked(myAssistant.pageLinks).mockResolvedValue({ path: entry.path, linked_from: [], links_to: [], unresolved: [] })
    vi.mocked(myAssistant.savePage).mockResolvedValue({ ...entry, version: 4 })
    await render(AssistantNotes)
  })

  // 路径已经有一页时后端拒绝新建：写好的内容要留在编辑框里，换个路径就能再存。
  it('keeps what was written when a new page takes a path already in use', async () => {
    await click('[data-test="create"]')
    await field('path').setValue('项目/续约')
    await field('body').setValue('明年一月到期。')
    vi.mocked(myAssistant.savePage).mockRejectedValueOnce(new ApiError(409, 409, '这个路径已经有一页了，请从列表里打开它再改'))
    await click('[data-test="save-page"]')
    expect(ElMessage.error).toHaveBeenCalledWith('这个路径已经有一页了，请从列表里打开它再改')
    expect(field('path').element.value).toBe('项目/续约')
    expect(field('body').element.value).toBe('明年一月到期。')
    expect(myAssistant.page).not.toHaveBeenCalled()

    await field('path').setValue('项目/续约 2027')
    await click('[data-test="save-page"]')
    expect(myAssistant.savePage).toHaveBeenLastCalledWith(expect.objectContaining({ path: '项目/续约 2027', body: '明年一月到期。', version: 0 }))
    expect(wrapper.find('[data-test="editor"]').exists()).toBe(false)
  })

  it('edits the page being read, starting from the version on screen', async () => {
    await click('[data-test="open-0"]')
    await click('[data-test="viewer-edit"]')
    expect(field('path').element.value).toBe('规则/口吻')
    // 改路径走改名：在这里改会另存成一页，旧的那页还留着。
    expect(field('path').element.disabled).toBe(true)
    expect(field('body').element.value).toBe('回复要短。')
    await field('body').setValue('回复要短，先说结论。')
    await click('[data-test="save-page"]')
    expect(myAssistant.savePage).toHaveBeenCalledWith({
      path: '规则/口吻', body: '回复要短，先说结论。', summary: '口吻规则', title: '口吻', pinned: true, version: 3,
    })
  })

  it.each([
    ['cancelled', () => Promise.reject('cancel')],
    ['dismissed', () => Promise.reject('close')],
    ['left as it was', () => Promise.resolve({ value: ' 规则/口吻 ', action: 'confirm' })],
    ['cleared', () => Promise.resolve({ value: '  ', action: 'confirm' })],
  ])('does not rename a page when the new path is %s', async (_name, answer) => {
    vi.spyOn(ElMessageBox, 'prompt').mockImplementation(answer as never)
    await click('[data-test="open-0"]')
    await click('[data-test="viewer-rename"]')
    expect(ElMessageBox.prompt).toHaveBeenCalledTimes(1)
    expect(myAssistant.renamePage).not.toHaveBeenCalled()
    for (const kind of ['success', 'warning', 'error'] as const) expect(ElMessage[kind]).not.toHaveBeenCalled()
    expect(wrapper.get('[data-test="viewer"]').text()).toContain('规则/口吻')
  })

  it('says why a page could not be renamed and leaves it open', async () => {
    vi.spyOn(ElMessageBox, 'prompt').mockResolvedValue({ value: '人/李四', action: 'confirm' } as never)
    vi.mocked(myAssistant.renamePage).mockRejectedValue(new ApiError(409, 409, '这个路径已经有一页了'))
    await click('[data-test="open-0"]')
    await click('[data-test="viewer-rename"]')
    expect(myAssistant.renamePage).toHaveBeenCalledWith('规则/口吻', '人/李四')
    expect(ElMessage.error).toHaveBeenCalledWith('这个路径已经有一页了')
    expect(ElMessage.success).not.toHaveBeenCalled()
    expect(wrapper.get('[data-test="viewer"]').text()).toContain('规则/口吻')
  })
})

describe('importing knowledge pages', () => {
  const plan: ImportPlan = {
    dry_run: true, digest: 'd'.repeat(64), ignored: 0, create: [{ path: '人/李四' }], overwrite: [], skip: [], followups: { create: 0, skip: [] },
  }
  /** 像在系统文件框里选文件那样：文件框里换上所选文件，再发出 change。 */
  async function choose(...files: File[]) {
    const input = wrapper.get('[data-test="import-file"]')
    Object.defineProperty(input.element, 'files', { configurable: true, value: files })
    await input.trigger('change')
  }

  it('previews the file picked in the file box and drops the preview when another one is picked', async () => {
    const first = new File(['1'], 'first.zip'), second = new File(['2'], 'second.zip')
    vi.mocked(myAssistant.importArchive).mockResolvedValue(plan)
    await render(AssistantTransfer)
    await click('[data-test="import-open"]')
    await choose(first)
    await click('[data-test="import-preview"]')
    expect(ElMessage.warning).not.toHaveBeenCalled()
    expect(vi.mocked(myAssistant.importArchive).mock.calls).toEqual([[first, { dryRun: true, overwrite: false }]])
    expect(vi.mocked(myAssistant.importArchive).mock.calls[0][0]).toBe(first)
    expect(wrapper.get('[data-test="import-plan"]').text()).toContain('人/李四')

    await choose(second)
    expect(wrapper.find('[data-test="import-plan"]').exists()).toBe(false)
    await click('[data-test="import-preview"]')
    expect(vi.mocked(myAssistant.importArchive).mock.calls[1][0]).toBe(second)

    // 再打开文件框点了取消：没有文件了，不能拿上一个去预览。
    await choose()
    await click('[data-test="import-preview"]')
    expect(ElMessage.warning).toHaveBeenCalledWith(t('assistant.notes.importChoose'))
    expect(myAssistant.importArchive).toHaveBeenCalledTimes(2)
  })

  // 收起再打开，文件框是空的：不能拿看不见的上一个文件去预览。
  it('forgets the picked file when the import panel is cancelled', async () => {
    await render(AssistantTransfer)
    await click('[data-test="import-open"]')
    await choose(new File(['1'], 'first.zip'))
    await click('[data-test="import-cancel"]')
    await click('[data-test="import-open"]')
    await click('[data-test="import-preview"]')
    expect(ElMessage.warning).toHaveBeenCalledWith(t('assistant.notes.importChoose'))
    expect(myAssistant.importArchive).not.toHaveBeenCalled()
  })
})
