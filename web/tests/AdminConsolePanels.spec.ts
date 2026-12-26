import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import ElementPlus, { ElMessage } from 'element-plus'
import { createPinia } from 'pinia'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { createMemoryHistory, createRouter } from 'vue-router'

import { bots, chatLogs, departments, settings } from '@/api/admin'
import { assistantsAdmin, type ExtensionTarget } from '@/api/assistantsAdmin'
import { ApiError } from '@/api/client'
import type { ChatLogOut } from '@/api/types'
import { workTasks } from '@/api/workTasks'
import AssistantExtensions from '@/components/AssistantExtensions.vue'
import AssistantPlatformSettings from '@/components/AssistantPlatformSettings.vue'
import TaskJumpDialog, { TASK_JUMP_HOLD_MS } from '@/components/TaskJumpDialog.vue'
import { i18n } from '@/i18n'
import { taskJumpOpen } from '@/utils/taskJump'
import ChatLogsView from '@/views/ChatLogsView.vue'

const t = i18n.global.t
let wrapper: VueWrapper
beforeEach(() => {
  vi.restoreAllMocks()
  vi.spyOn(ElMessage, 'error').mockReturnValue({ close: () => {} })
})
afterEach(() => { wrapper.unmount(); vi.useRealTimers() })

describe('assistant extensions', () => {
  // 带配置的扩展只有平台管理员能撤回：给别人摆出按钮，点了也只会被后端拒绝。
  it('offers to revoke only the releases this person may revoke', async () => {
    const target = (name: string, over: Partial<ExtensionTarget>): ExtensionTarget => ({
      skill_id: name, system_key: null, kind: 'git', name, revision: 1, problem: null,
      release: { id: 'r-' + name, digest: 'a'.repeat(64), size: 1, tools: [], background: false, valid: true }, ...over,
    })
    vi.spyOn(assistantsAdmin, 'extensions').mockResolvedValue({ targets: [
      target('managed', { can_revoke: false }), target('plain', { can_revoke: true }),
      target('unmarked', {}), target('draft', { can_revoke: true, release: null }),
    ] })
    wrapper = mount(AssistantExtensions, { global: { plugins: [ElementPlus, i18n] } })
    await flushPromises()
    const rows = wrapper.findAll('article')
    expect(rows.map((row) => [row.get('strong').text().split(' ')[0], row.find('[data-test="revoke"]').exists()])).toEqual([
      ['managed', false], ['plain', true],
      // 后端没说不能撤回就是能撤回；还没发布的没有东西可撤。
      ['unmarked', true], ['draft', false],
    ])
    // 没有撤回按钮的那一个仍然看得出是发布着的。
    expect(rows[0].text()).toContain(t('assistant.extensions.published'))
  })
})

describe('assistant platform settings', () => {
  // 读不到现有设置时表单里是默认值：照着它改，等于照着错的现状改。
  it('cannot be edited or saved while the current settings are unknown', async () => {
    vi.spyOn(settings, 'get').mockRejectedValue(new Error('设置读取失败'))
    const update = vi.spyOn(settings, 'update').mockResolvedValue({} as never)
    vi.spyOn(departments, 'tree').mockResolvedValue([])
    wrapper = mount(AssistantPlatformSettings, { props: { isPlatformAdmin: false }, global: { plugins: [ElementPlus, i18n] } })
    await flushPromises()
    expect(ElMessage.error).toHaveBeenCalledWith('设置读取失败')
    const controls = wrapper.findAll<HTMLInputElement>('input, textarea, button')
    expect(controls.length).toBeGreaterThan(8)
    expect(controls.filter((control) => !control.element.disabled)).toEqual([])
    await wrapper.get('[data-test="save-assistant-platform"]').trigger('click'); await flushPromises()
    expect(update).not.toHaveBeenCalled()
  })
})

describe('chat log detail', () => {
  const log = {
    id: 9, bot_id: 'b1', bot_key: 'demo', bot_name: '演示员工', platform: 'feishu', user_id: 'u1', user_login: 'zhangsan', user_name: '张三',
    chat_type: 'single', chat_id: 'c1', session_key: 'c1', relay_session_id: null, model: 'm', stream_id: 's', task_id: 1, message_type: 'text',
    message_preview: '查一下订单', response_preview: null, tools_used: [], status: 'error', error_code: null, latency_ms: 1, input_tokens: null,
    output_tokens: null, cache_read_tokens: null, cache_creation_tokens: null, request_at: '2026-09-11T00:00:00Z', response_at: null,
    message_content: '查一下订单', response_content: null, error_message: null,
  } as unknown as ChatLogOut
  const drawer = () => document.querySelector('[data-test="drawer"]')!.textContent!

  /** 在列表里点开这一条。 */
  async function openDetail() {
    vi.spyOn(chatLogs, 'list').mockResolvedValue({ items: [log], total: 1, page: 1, per_page: 50 })
    vi.spyOn(bots, 'list').mockResolvedValue({ items: [], total: 0, page: 1, per_page: 200 })
    wrapper = mount(ChatLogsView, { attachTo: document.body, global: { plugins: [ElementPlus, i18n, createPinia()] } })
    await flushPromises()
    await wrapper.get('[data-test="row-9"]').trigger('click'); await flushPromises()
  }

  it.each([
    ['code and reason', { error_code: 'relay_timeout', error_message: '运行时 600 秒没有回应' }, ['relay_timeout', '运行时 600 秒没有回应']],
    ['only a code', { error_code: 'relay_timeout' }, ['relay_timeout']],
    ['only a reason', { error_message: '运行时 600 秒没有回应' }, ['运行时 600 秒没有回应']],
    ['a turn that timed out', { status: 'timeout', error_message: '运行时 600 秒没有回应' }, ['运行时 600 秒没有回应']],
  ])('says why a turn failed: %s', async (_name, over, expected) => {
    vi.spyOn(chatLogs, 'get').mockResolvedValue({ ...log, ...over } as ChatLogOut)
    await openDetail()
    expect(chatLogs.get).toHaveBeenCalledWith(9)
    expect(drawer()).toContain(t('chatLogs.error'))
    for (const text of expected) expect(drawer()).toContain(text)
  })

  it('shows no error section for a turn without one', async () => {
    vi.spyOn(chatLogs, 'get').mockResolvedValue({ ...log, status: 'success', response_content: '共 3 单' })
    await openDetail()
    expect(drawer()).toContain('共 3 单')
    expect(drawer()).not.toContain(t('chatLogs.error'))
  })

  it('says so when the detail cannot be loaded', async () => {
    vi.spyOn(chatLogs, 'get').mockRejectedValue(new Error('读不到这条记录'))
    await openDetail()
    expect(ElMessage.error).toHaveBeenCalledWith('读不到这条记录')
  })

  // 上一条的内容留在抽屉里，会被当成这一条的。
  it('does not keep showing the previous turn when the next one cannot be loaded', async () => {
    vi.spyOn(chatLogs, 'get').mockResolvedValueOnce({ ...log, status: 'success', response_content: '共 3 单' }).mockRejectedValueOnce(new Error('读不到这条记录'))
    await openDetail()
    expect(drawer()).toContain('共 3 单')
    await wrapper.get('[data-test="row-9"]').trigger('click'); await flushPromises()
    expect(ElMessage.error).toHaveBeenCalledWith('读不到这条记录')
    expect(drawer()).not.toContain('共 3 单')
  })
})

describe('task jump dialog', () => {
  const query = <T extends Element>(name: string) => document.querySelector<T>(`[data-test="task-jump-${name}"]`)
  const hint = () => query('hint')!.textContent!.trim()
  const key = (init: KeyboardEventInit) => new KeyboardEvent('keydown', { bubbles: true, cancelable: true, ...init })
  async function type(value: string) {
    const input = query<HTMLInputElement>('input')!
    input.value = value
    input.dispatchEvent(new Event('input')); await flushPromises()
  }
  const enter = async (init: KeyboardEventInit = {}) => { query('input')!.dispatchEvent(key({ key: 'Enter', ...init })); await flushPromises() }
  const open = async () => { taskJumpOpen.value = true; await flushPromises() }
  const escape = async () => { window.dispatchEvent(key({ key: 'Escape' })); await flushPromises() }
  /** 停留时间过完：该跳的这时已经跳了。 */
  const hold = async () => { await vi.advanceTimersByTimeAsync(TASK_JUMP_HOLD_MS + 1); await flushPromises() }
  /** 查询什么时候有结果由用例决定。 */
  function pending() {
    let resolve!: (task: { code: string; title: string }) => void, reject!: (e: Error) => void
    vi.mocked(workTasks.get).mockReturnValueOnce(new Promise((ok, no) => { resolve = ok as never; reject = no }))
    return { resolve, reject }
  }
  const path = () => router.currentRoute.value.fullPath
  let router: ReturnType<typeof createRouter>

  beforeEach(async () => {
    vi.spyOn(workTasks, 'get')
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
    const page = { template: '<div />' }
    router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/', component: page }, { path: '/work-tasks/:code', name: 'work-task', component: page }] })
    wrapper = mount(TaskJumpDialog, { attachTo: document.body, global: { plugins: [ElementPlus, i18n, router] } })
    await open()
  })
  afterEach(() => { taskJumpOpen.value = false })

  // 中文输入法里按回车是选词，不是提交。
  it('waits for the input method to finish before reading the number', async () => {
    vi.mocked(workTasks.get).mockResolvedValue({ code: 'T-15', title: '登录页' } as never)
    await type('renwu')
    await enter({ isComposing: true })
    expect(hint()).toBe(t('taskJump.hint'))
    await type('15')
    await enter({ isComposing: true })
    expect(workTasks.get).not.toHaveBeenCalled()
    await enter()
    expect(workTasks.get).toHaveBeenCalledTimes(1)
    expect(query('found')!.textContent).toContain('登录页')
  })

  it('ignores Enter while empty, and again while the task is being looked up', async () => {
    await enter()
    expect(hint()).toBe(t('taskJump.hint'))
    pending()
    await type('15')
    await enter()
    await enter()
    expect(workTasks.get).toHaveBeenCalledTimes(1)
  })

  it('does not jump when the task is found after the dialog was closed', async () => {
    const lookup = pending()
    await type('15')
    await enter()
    await escape()
    lookup.resolve({ code: 'T-15', title: '登录页' }); await flushPromises()
    await hold()
    expect(path()).toBe('/')
    await open()
    expect(query('found')).toBeNull()
    expect(query<HTMLInputElement>('input')!.value).toBe('')
  })

  it('does not show the failure of a lookup from before the dialog was reopened', async () => {
    const earlier = pending(), current = pending()
    await type('15')
    await enter()
    await escape()
    await open()
    await type('16')
    await enter()
    earlier.reject(new ApiError(404, 404, 'not found')); await flushPromises()
    expect(hint()).toBe(t('taskJump.hint'))
    current.resolve({ code: 'T-16', title: '订单页' }); await flushPromises()
    await hold()
    expect(path()).toBe('/work-tasks/T-16')
  })

  it('shows what went wrong instead of claiming the task does not exist, and can try again', async () => {
    vi.mocked(workTasks.get).mockRejectedValueOnce(new ApiError(503, 503, '服务正在重启，请稍后再试')).mockResolvedValueOnce({ code: 'T-15', title: '登录页' } as never)
    await type('15')
    await enter()
    expect(hint()).toBe('服务正在重启，请稍后再试')
    await enter()
    await hold()
    expect(path()).toBe('/work-tasks/T-15')
  })

  it('closes when the backdrop is pressed, but not when the dialog itself is', async () => {
    const press = async (target: Element) => { target.dispatchEvent(new MouseEvent('mousedown', { bubbles: true })); await flushPromises() }
    await press(query('hint')!)
    expect(query('mask')).not.toBeNull()
    await press(query('mask')!)
    expect(query('mask')).toBeNull()
  })
})
