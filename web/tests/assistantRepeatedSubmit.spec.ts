import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import ElementPlus, { ElMessage, ElMessageBox } from 'element-plus'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type { Component } from 'vue'

vi.mock('@/api/myAssistant', async (original) => ({
  ...(await original<typeof import('@/api/myAssistant')>()),
  myAssistant: {
    board: vi.fn(), withdrawGap: vi.fn(), jobs: vi.fn(), cancelJob: vi.fn(), deletePage: vi.fn(),
    notes: vi.fn(), savePage: vi.fn(), regenerateVoice: vi.fn(), importArchive: vi.fn(), exportArchive: vi.fn(),
    reset: vi.fn(), purge: vi.fn(), settings: vi.fn(), saveSettings: vi.fn(), changeMessageRange: vi.fn(), chatChoices: vi.fn(),
  },
}))
vi.mock('@/utils/download', () => ({ saveBlob: vi.fn() }))
vi.mock('@/components/assistant/AssistantAccessLog.vue', () => ({ default: { template: '<div />' } }))

import { myAssistant, type AssistantPrefs, type ImportPlan } from '@/api/myAssistant'
import AssistantBoard from '@/components/assistant/AssistantBoard.vue'
import AssistantJobs from '@/components/assistant/AssistantJobs.vue'
import AssistantNotes from '@/components/assistant/AssistantNotes.vue'
import AssistantResetDialog from '@/components/assistant/AssistantResetDialog.vue'
import AssistantSettings from '@/components/assistant/AssistantSettings.vue'
import AssistantTransfer from '@/components/assistant/AssistantTransfer.vue'
import { i18n } from '@/i18n'
import { saveBlob } from '@/utils/download'
import { button, expectSentOnce, hold, press } from './helpers/repeatedSubmit'

let wrapper: VueWrapper
async function render(component: Component, props: Record<string, unknown> = {}) {
  wrapper = mount(component, { props, global: { plugins: [ElementPlus, i18n] }, attachTo: document.body })
  await flushPromises()
}

beforeEach(() => {
  vi.restoreAllMocks()
  for (const api of Object.values(myAssistant)) vi.mocked(api).mockReset()
  vi.mocked(myAssistant.notes).mockResolvedValue({ items: [], locked: false })
  vi.mocked(myAssistant.chatChoices).mockResolvedValue({ items: [] } as never)
  for (const kind of ['success', 'error'] as const) vi.spyOn(ElMessage, kind).mockReturnValue({ close: () => {} })
})
afterEach(() => { wrapper.unmount(); document.body.innerHTML = '' })

// 这三处确认后按钮不转圈，靠先问一遍挡误点：没点确定就什么都不能发生，也不能报错；做完要重新取列表，免得对着旧状态再点。
it.each([
  { action: 'withdraw a request', component: AssistantBoard, name: 'gap-withdraw', api: 'withdrawGap', list: 'board', sent: 'G001' },
  { action: 'cancel a job', component: AssistantJobs, name: 'cancel-j1', api: 'cancelJob', list: 'jobs', sent: 'j1' },
  { action: 'delete a page', component: AssistantNotes, name: 'remove-0', api: 'deletePage', list: 'notes', sent: '人/李四' },
] as const)('asks before each attempt to $action and refreshes the list afterwards', async ({ component, name, api, list, sent }) => {
  const lists = {
    board: {
      today: '2026-11-18', bot_id: 'b1', approvals: [], approvals_total: 0, counts: { owner: 0, working: 0, others: 0, scheduled: 0, stalled: 0 },
      groups: { owner: [], working: [], others: [], scheduled: [], stalled: [] },
      gaps: [{ id: 'G001', kind: 'business_system', key: 'orders', need: '查订单', status: 'requested', fix: 'request', need_write: false, hint: '', followups: [], request: null, stage: 'others' }],
    },
    jobs: { active: [{ id: 'j1', kind: 'subtask', status: 'queued', title: '退货原因', rounds: 1, created_at: '2026-11-13T01:00:00Z', finished_at: null, has_result: false, brief: '查一下', result: null, blocked_reason: null }], recent: [] },
    notes: { items: [{ path: '人/李四', title: '李四', summary: '', pinned: false, version: 1, size: 1, updated_by: 'assistant', updated_at: '2026-11-12T08:00:00Z' }], locked: false },
  }
  const reads = vi.mocked(myAssistant[list] as () => Promise<unknown>).mockResolvedValue(lists[list])
  const confirm = vi.spyOn(ElMessageBox, 'confirm').mockRejectedValueOnce('cancel').mockRejectedValueOnce('close').mockResolvedValue('confirm' as never)
  await render(component)
  await press(button(name))
  await press(button(name))
  expect(confirm).toHaveBeenCalledTimes(2)
  expect(myAssistant[api]).not.toHaveBeenCalled()
  expect(ElMessage.error).not.toHaveBeenCalled()
  expect(reads).toHaveBeenCalledTimes(1)
  await press(button(name))
  expect(vi.mocked(myAssistant[api]).mock.calls).toEqual([[sent]])
  expect(reads).toHaveBeenCalledTimes(2)
})

describe('assistant knowledge pages', () => {
  it('saves a page once while the first save is still on its way', async () => {
    await render(AssistantNotes)
    await press(button('create'))
    const { editor } = wrapper.vm as unknown as { editor: { path: string; body: string } }
    Object.assign(editor, { path: '项目/续约', body: '明年一月到期。' })
    await expectSentOnce(() => button('save-page'), myAssistant.savePage)
  })

  // 一天只能重新生成三次：多发一次就白费一次。
  it('regenerates the voice page once per confirmation', async () => {
    const confirm = vi.spyOn(ElMessageBox, 'confirm').mockResolvedValue('confirm' as never)
    await render(AssistantNotes)
    await expectSentOnce(() => button('regenerate-voice'), myAssistant.regenerateVoice, { left_today: 2 })
    expect(confirm).toHaveBeenCalledTimes(2)
  })
})

describe('assistant import and export', () => {
  const plan: ImportPlan = {
    dry_run: true, digest: 'd'.repeat(64), ignored: 0, create: [{ path: '人/李四' }], overwrite: [], skip: [], followups: { create: 0, skip: [] },
  }

  it('previews once, imports once per try and does not allow a new preview during the import', async () => {
    await render(AssistantTransfer)
    await press(button('import-open'))
    ;(wrapper.vm as unknown as { pick: (file: File) => void }).pick(new File(['zip'], 'notes.zip'))
    await expectSentOnce(() => button('import-preview'), myAssistant.importArchive, plan)

    const { call, fail } = hold(myAssistant.importArchive)
    const sent = () => call.mock.calls.map(([, options]) => (options as { dryRun: boolean }).dryRun)
    call.mockClear()
    await press(button('import-confirm'))
    await press(button('import-confirm'))
    await press(button('import-preview'))
    expect(sent()).toEqual([false])
    expect(button('import-confirm').classList).toContain('is-loading')
    // 没导成：不用重新预览，直接再确认一次。
    await fail()
    expect(wrapper.emitted('imported')).toBeUndefined()
    const { release } = hold(myAssistant.importArchive)
    await press(button('import-confirm'))
    expect(sent()).toEqual([false, false])
    await release()
    expect(wrapper.emitted('imported')).toHaveLength(1)
  })

  it('downloads one export', async () => {
    await render(AssistantTransfer)
    await expectSentOnce(() => button('export'), myAssistant.exportArchive, new Blob(['zip']))
    expect(saveBlob).toHaveBeenCalledTimes(1)
  })
})

describe('starting the assistant over', () => {
  beforeEach(async () => {
    vi.spyOn(ElMessageBox, 'prompt').mockResolvedValue({ value: '小助', action: 'confirm' } as never)
    await render(AssistantResetDialog, { name: '小助' })
    ;(wrapper.vm as unknown as { open: () => void }).open()
    await flushPromises()
  })

  it('starts fresh once per try and keeps the full wipe out of reach meanwhile', async () => {
    const { call, fail } = hold(myAssistant.reset)
    await press(button('reset-confirm'))
    await press(button('reset-confirm'))
    expect(call).toHaveBeenCalledTimes(1)
    expect(button('reset-confirm').classList).toContain('is-loading')
    expect(button('assistant-purge').disabled).toBe(true)
    await press(button('assistant-purge'))
    expect(ElMessageBox.prompt).not.toHaveBeenCalled()
    await fail()
    expect(wrapper.emitted('started')).toBeUndefined()
    expect(button('assistant-purge').disabled).toBe(false)
    const { release } = hold(myAssistant.reset)
    await press(button('reset-confirm'))
    expect(call).toHaveBeenCalledTimes(2)
    await release({ followups: 1 })
    expect(wrapper.emitted('started')).toEqual([[{ followups: 1 }]])
  })

  it('wipes everything once per try and does not start fresh on top of it', async () => {
    const { call, fail } = hold(myAssistant.purge)
    await press(button('assistant-purge'))
    expect(button('assistant-purge').disabled).toBe(true)
    await press(button('assistant-purge'))
    await press(button('reset-confirm'))
    expect(ElMessageBox.prompt).toHaveBeenCalledTimes(1)
    expect(call).toHaveBeenCalledTimes(1)
    expect(myAssistant.reset).not.toHaveBeenCalled()
    await fail()
    expect(wrapper.emitted('purged')).toBeUndefined()
    const { release } = hold(myAssistant.purge)
    await press(button('assistant-purge'))
    expect(call).toHaveBeenCalledTimes(2)
    await release()
    expect(wrapper.emitted('purged')).toHaveLength(1)
  })
})

describe('assistant settings', () => {
  const prefs: AssistantPrefs = {
    timezone: 'Asia/Shanghai', always_on: false, work_start: '09:30', work_end: '19:00', workdays: [1, 2, 3, 4, 5],
    focus_chats: [], chat_scope: 'all', ignored_chats: [], managed_chats: [],
    digest_times: ['09:00'], quiet_enabled: true, quiet_start: '22:00', quiet_end: '08:00',
    daily_turn_budget: null, platform_daily_turn_budget: 200, effective_daily_turn_budget: 200,
    limits: { focus_chats: 5, ignored_chats: 200, managed_chats: 200, budget_min: 10 }, locked: false,
    authorization: { message_range: 'all', status: 'connected', enforced: true },
    on_shift: true, shift_override: null, shift_override_until: null, cold_start: 'done', today: '2026-11-13',
    quiet_now: false,
  }
  beforeEach(async () => {
    vi.mocked(myAssistant.settings).mockResolvedValue(prefs)
    await render(AssistantSettings, { name: '小助', runtime: null })
  })

  it('saves the changed settings once', async () => {
    ;(wrapper.vm as unknown as { form: { work_start: string } }).form.work_start = '10:00'
    await flushPromises()
    await expectSentOnce(() => button('save-settings'), myAssistant.saveSettings, { ...prefs, work_start: '10:00' })
    expect(ElMessage.success).toHaveBeenCalledTimes(1)
  })

  // 每次改范围都会作废上一次的授权链接：发两次的话，先打开的那条就用不了。
  it('changes the message range once and locks the choice until the link is back', async () => {
    const confirm = vi.spyOn(ElMessageBox, 'confirm').mockResolvedValue('confirm' as never)
    const choice = () => wrapper.get<HTMLInputElement>('[data-test="message-range"] input[value="p2p"]').element
    await wrapper.get('[data-test="message-range"] input[value="group"]').setValue(true)
    const { call, release } = hold(myAssistant.changeMessageRange)
    await press(button('change-range'))
    await press(button('change-range'))
    expect(call.mock.calls).toEqual([['group']])
    expect(confirm).toHaveBeenCalledTimes(1)
    expect(button('change-range').classList).toContain('is-loading')
    expect(choice().disabled).toBe(true)
    await release({ authorization_url: 'https://accounts.example.com/x' })
    expect(button('range-link').getAttribute('href')).toBe('https://accounts.example.com/x')
    expect(choice().disabled).toBe(false)
  })
})
