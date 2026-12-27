import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus, { ElMessage, ElMessageBox } from 'element-plus'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
const { row } = vi.hoisted(() => ({ row: {
  id: 'j1', bot_id: 'b1', name: '日报', cron_expression: '0 9 * * *', timezone: 'Asia/Shanghai', prompt: 'report',
  system_prompt: null, precheck_script: null, precheck_timeout_seconds: 30, enabled: true, expires_at: null,
  target_users: [], target_chats: [], notify_emails: [], notify_webhook: false, has_webhook_url: false, version: 3, created_by: 'u1',
  can_edit: true, next_run_at: '2026-09-14T01:00:00Z', force_run_at: null, running_task_id: null, last_status: null,
} }))
vi.mock('@/api/cron', () => ({ cron: {
  list: vi.fn().mockResolvedValue({ items: [row], total: 1 }), create: vi.fn().mockResolvedValue(row),
  update: vi.fn().mockResolvedValue(row), run: vi.fn().mockResolvedValue(row), cancel: vi.fn(), disable: vi.fn(), remove: vi.fn(),
  notificationChats: vi.fn().mockResolvedValue(['chat-1']),
  testNotification: vi.fn().mockResolvedValue({ outbox_ids: [1], errors: {} }),
  notificationTests: vi.fn().mockResolvedValue([{ id: 1, platform: 'wecom', channel: 'webhook', status: 'pending', attempts: 0, error: null }]),
  runs: vi.fn().mockResolvedValue({ items: [], total: 0 }), precheck: vi.fn(),
} }))
vi.mock('@/api/admin', () => ({ bots: { list: vi.fn().mockResolvedValue({ items: [{ id: 'b1', name: '销售' }] }) }, users: { get: vi.fn() } }))
import { cron } from '@/api/cron'
import { i18n } from '@/i18n'
import CronView from '@/views/CronView.vue'
describe('CronView', () => {
  beforeEach(() => vi.clearAllMocks())
  afterEach(() => vi.unstubAllGlobals())
  it('manual run passes the current version and history loads on demand', async () => {
    const wrapper = mount(CronView, { global: { plugins: [ElementPlus, i18n] } })
    await flushPromises()
    expect(cron.runs).not.toHaveBeenCalled()
    await wrapper.get('[data-test="run-j1"]').trigger('click'); await flushPromises()
    expect(cron.run).toHaveBeenCalledWith(expect.objectContaining({ id: 'j1', version: 3 }))
    await wrapper.get('[data-test="history-j1"]').trigger('click'); await flushPromises()
    expect(cron.runs).toHaveBeenCalledWith('j1', 1)
    wrapper.unmount()
  })
  it('cannot edit another creator task or immediately run an active one', async () => {
    vi.mocked(cron.list).mockResolvedValueOnce({ items: [{ ...row, can_edit: false, running_task_id: 9 }], total: 1 } as never)
    const wrapper = mount(CronView, { global: { plugins: [ElementPlus, i18n] } })
    await flushPromises()
    expect(wrapper.find('[data-test="edit-j1"]').exists()).toBe(false)
    expect(wrapper.get('[data-test="run-j1"]').attributes('disabled')).toBeDefined()
    wrapper.unmount()
  })
  it('sends a notification test without running the AI task and shows delivery status', async () => {
    const wrapper = mount(CronView, { global: { plugins: [ElementPlus, i18n] } })
    await flushPromises()
    await wrapper.get('[data-test="test-notification-j1"]').trigger('click'); await flushPromises()
    expect(cron.testNotification).toHaveBeenCalledWith(expect.objectContaining({ id: 'j1', version: 3 }))
    expect(cron.run).not.toHaveBeenCalled()
    expect(cron.notificationTests).toHaveBeenCalledWith('j1')
    expect(wrapper.text()).toContain('待发送')
    wrapper.unmount()
  })
  it('names the channel of a notification test like the run history does', async () => {
    vi.mocked(cron.notificationTests).mockResolvedValueOnce(['feishu', 'wecom'].map((platform, id) => ({ id, platform, channel: 'app', status: 'pending', attempts: 0, error: null })) as never)
    const wrapper = mount(CronView, { global: { plugins: [ElementPlus, i18n] } })
    await flushPromises()
    await wrapper.get('[data-test="test-notification-j1"]').trigger('click'); await flushPromises()
    const channels = wrapper.findAll('.el-dialog .el-table__body tr').map((tr) => tr.get('td').text())
    expect(channels).toEqual(['飞书', '企业微信'])
    wrapper.unmount()
  })
  it('lets admins only disable a member’s own personal task', async () => {
    vi.mocked(cron.list).mockResolvedValueOnce({ items: [{ ...row, personal: true, prompt: '', can_edit: false, running_task_id: 9 }], total: 1 } as never)
    const wrapper = mount(CronView, { global: { plugins: [ElementPlus, i18n] } })
    await flushPromises()
    expect(wrapper.get('[data-test="personal-j1"]').text()).toBe(i18n.global.t('cron.personal'))
    for (const action of ['history', 'run', 'test-notification', 'edit', 'delete']) {
      expect(wrapper.find(`[data-test="${action}-j1"]`).exists(), action).toBe(false)
    }
    expect(wrapper.text()).not.toContain(i18n.global.t('cron.cancelRun'))
    await wrapper.get('[data-test="disable-j1"]').trigger('click'); await flushPromises()
    expect(cron.disable).toHaveBeenCalledWith(expect.objectContaining({ id: 'j1', version: 3 }))
    wrapper.unmount()
  })
  it('does not tag ordinary tasks as personal', async () => {
    const wrapper = mount(CronView, { global: { plugins: [ElementPlus, i18n] } })
    await flushPromises()
    expect(wrapper.find('[data-test="personal-j1"]').exists()).toBe(false)
    expect(wrapper.find('[data-test="delete-j1"]').exists()).toBe(true)
    wrapper.unmount()
  })
  it('shows a placeholder for private runs the viewer did not execute', async () => {
    const base = { task_id: 1, status: 'success', error_message: null, precheck_meta: null, delivery: {}, deliveries: [], started_at: '2026-09-18T01:00:00Z', finished_at: null, trigger_kind: 'scheduled', input_tokens: null, output_tokens: null }
    vi.mocked(cron.runs).mockResolvedValueOnce({ items: [
      { ...base, id: 1, private: true, prompt: '', reply: null, executed_by: 'u2' },
      { ...base, id: 2, private: true, prompt: 'my own prompt', reply: 'my own reply', executed_by: 'u1' },
    ], total: 2 } as never)
    const wrapper = mount(CronView, { global: { plugins: [ElementPlus, i18n] }, attachTo: document.body })
    await flushPromises()
    await wrapper.get('[data-test="history-j1"]').trigger('click'); await flushPromises()
    for (const button of document.querySelectorAll<HTMLElement>('.el-drawer .el-table__expand-icon')) button.click()
    await flushPromises()
    const drawer = document.querySelector('.el-drawer')!
    expect(drawer.querySelectorAll('[data-test="private-run"]')).toHaveLength(1)
    expect(drawer.textContent).toContain(i18n.global.t('cron.privateRun'))
    expect(drawer.textContent).toContain('my own reply')
    wrapper.unmount()
  })
  // 列宽合计超过常见笔记本的内容区，表格会横向滚动；操作列固定在右侧，才不用先滚到头再操作。jsdom 不排版，只能守住列属性。
  it('pins the actions column to the right so it stays reachable when the table scrolls sideways', async () => {
    const wrapper = mount(CronView, { global: { plugins: [ElementPlus, i18n] } })
    await flushPromises()
    const actions = wrapper.findAllComponents({ name: 'ElTableColumn' }).filter((c) => c.props('label') === i18n.global.t('common.actions'))
    expect(actions.map((c) => c.props('fixed'))).toEqual(['right'])
    wrapper.unmount()
  })
  // 手机宽度下固定列会盖住其余列（这张表的操作列有 350px，比手机的内容区还宽），所以窄屏不固定，屏幕变宽后恢复。
  // jsdom 没有 matchMedia：装一个假的，用完由 afterEach 还原，其它用例仍按宽屏走。
  it('leaves the actions column unpinned on phone-width screens and pins it again once the screen is wide', async () => {
    const listeners = new Set<() => void>()
    const phone = { matches: true, addEventListener: (_type: string, listener: () => void) => { listeners.add(listener) }, removeEventListener: (_type: string, listener: () => void) => { listeners.delete(listener) } }
    // 只接管手机宽度这一条查询；别的查询（Element Plus 内部会查屏幕方向）一律不命中、不通知。
    const other = { matches: false, addEventListener: () => {}, removeEventListener: () => {} }
    vi.stubGlobal('matchMedia', vi.fn((query: string) => (query === '(max-width: 767px)' ? phone : other)))
    const resize = async (narrow: boolean) => { phone.matches = narrow; listeners.forEach((listener) => listener()); await flushPromises() }
    const wrapper = mount(CronView, { global: { plugins: [ElementPlus, i18n] } })
    await flushPromises()
    const pinned = () => wrapper.findAllComponents({ name: 'ElTableColumn' }).filter((c) => c.props('label') === i18n.global.t('common.actions')).map((c) => c.props('fixed'))
    expect(pinned()).toEqual([false])
    await resize(false)
    expect(pinned()).toEqual(['right'])
    await resize(true)
    expect(pinned()).toEqual([false])
    wrapper.unmount()
  })

  it('names the task in the delete confirmation and deletes only after it is confirmed', async () => {
    const confirm = vi.spyOn(ElMessageBox, 'confirm').mockRejectedValueOnce('cancel')
    const wrapper = mount(CronView, { global: { plugins: [ElementPlus, i18n] } })
    await flushPromises()
    await wrapper.get('[data-test="delete-j1"]').trigger('click'); await flushPromises()
    expect(String(confirm.mock.calls[0][0])).toContain('「日报」')
    expect(cron.remove).not.toHaveBeenCalled()
    confirm.mockResolvedValueOnce('confirm' as never)
    await wrapper.get('[data-test="delete-j1"]').trigger('click'); await flushPromises()
    expect(cron.remove).toHaveBeenCalledWith(expect.objectContaining({ id: 'j1', version: 3 }))
    confirm.mockRestore()
    wrapper.unmount()
  })
  it('disables without asking and says which task was disabled', async () => {
    const confirm = vi.spyOn(ElMessageBox, 'confirm').mockRejectedValue('cancel')
    const success = vi.spyOn(ElMessage, 'success')
    const wrapper = mount(CronView, { global: { plugins: [ElementPlus, i18n] } })
    await flushPromises()
    await wrapper.get('[data-test="disable-j1"]').trigger('click'); await flushPromises()
    expect(confirm).not.toHaveBeenCalled()
    expect(cron.disable).toHaveBeenCalledWith(expect.objectContaining({ id: 'j1', version: 3 }))
    expect(success).toHaveBeenCalledWith(expect.stringContaining('「日报」'))
    confirm.mockRestore()
    success.mockRestore()
    wrapper.unmount()
  })
  it('asks before cancelling a run, naming the task, and reports success only after it is confirmed', async () => {
    vi.mocked(cron.list).mockResolvedValueOnce({ items: [{ ...row, running_task_id: 9 }], total: 1 } as never)
    const confirm = vi.spyOn(ElMessageBox, 'confirm').mockRejectedValueOnce('cancel')
    const success = vi.spyOn(ElMessage, 'success')
    const wrapper = mount(CronView, { global: { plugins: [ElementPlus, i18n] } })
    await flushPromises()
    const cancelRun = () => wrapper.findAll('button').find(button => button.text() === i18n.global.t('cron.cancelRun'))!.trigger('click')
    await cancelRun(); await flushPromises()
    expect(String(confirm.mock.calls[0][0])).toContain('「日报」')
    expect(cron.cancel).not.toHaveBeenCalled()
    expect(success).not.toHaveBeenCalled()
    confirm.mockResolvedValueOnce('confirm' as never)
    await cancelRun(); await flushPromises()
    expect(cron.cancel).toHaveBeenCalledWith(expect.objectContaining({ id: 'j1', version: 3 }))
    expect(success).toHaveBeenCalledWith(expect.stringContaining('「日报」'))
    confirm.mockRestore()
    success.mockRestore()
    wrapper.unmount()
  })
})
