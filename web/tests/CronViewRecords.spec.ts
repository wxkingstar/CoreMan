import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import ElementPlus, { ElMessage } from 'element-plus'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { ApiError } from '@/api/client'
import type { CronOut, CronRun } from '@/api/cron'

vi.mock('@/api/cron', () => ({ cron: {
  list: vi.fn(), create: vi.fn(), update: vi.fn(), notificationChats: vi.fn(), testNotification: vi.fn(), notificationTests: vi.fn(), runs: vi.fn(),
} }))
vi.mock('@/api/admin', () => ({ bots: { list: vi.fn() }, users: { get: vi.fn(), list: vi.fn() } }))
import { bots } from '@/api/admin'
import { cron } from '@/api/cron'
import { i18n } from '@/i18n'
import CronView from '@/views/CronView.vue'

const t = i18n.global.t
const row = (id: string, name: string) => ({
  id, bot_id: 'b1', name, cron_expression: '0 9 * * *', timezone: 'Asia/Shanghai', prompt: `prompt of ${id}`, system_prompt: null, precheck_script: null,
  precheck_timeout_seconds: 30, enabled: true, expires_at: null, schedule_kind: 'recurring', run_at: null, target_users: [], target_chats: [], notify_emails: [],
  notify_webhook: false, has_webhook_url: false, version: 3, created_by: 'u1', can_edit: true, next_run_at: null, force_run_at: null, running_task_id: null, last_status: null,
}) as unknown as CronOut
const run = (id: number, reply: string, extra: Partial<CronRun> = {}) => ({
  id, task_id: id, status: 'success', prompt: 'report', reply, error_message: null, precheck_meta: null, delivery: {}, deliveries: [], started_at: '2026-12-01T01:00:00Z',
  finished_at: null, trigger_kind: 'scheduled', executed_by: 'u1', input_tokens: null, output_tokens: null, ...extra,
}) as CronRun
const delivery = (extra: Partial<CronRun['deliveries'][number]>) => ({ id: 1, platform: 'feishu', status: 'sent', attempts: 1, error: null, ...extra })

let wrapper: VueWrapper
async function open() {
  wrapper = mount(CronView, { global: { plugins: [ElementPlus, i18n] }, attachTo: document.body })
  await flushPromises()
}
const click = async (name: string) => { await wrapper.get(`[data-test="${name}"]`).trigger('click'); await flushPromises() }
const messages = () => Array.from(document.querySelectorAll('.el-message')).map((m) => m.textContent)
const names = () => wrapper.findAll('.cron-page > .el-table .el-table__body tr').map((r) => r.get('td').text())

beforeEach(() => {
  vi.resetAllMocks()
  vi.mocked(cron.list).mockResolvedValue({ items: [row('j1', '日报'), row('j2', '周报')], total: 2 } as never)
  vi.mocked(cron.notificationChats).mockResolvedValue([])
  vi.mocked(bots.list).mockResolvedValue({ items: [{ id: 'b1', name: '示例员工', platform: 'feishu' }] } as never)
})
afterEach(() => {
  wrapper.unmount()
  ElMessage.closeAll()
  document.body.innerHTML = ''
})

describe('CronView opening the editor', () => {
  const editor = () => wrapper.getComponent({ name: 'CronEditorDialog' })
  const inputs = () => ({ name: editor().get('input.el-input__inner'), prompt: editor().get('textarea') })
  const value = (field: { element: Element }) => (field.element as HTMLInputElement).value

  it('creates a task from the button and shows it in the list', async () => {
    vi.mocked(cron.create).mockResolvedValue(row('j3', '晨报'))
    await open()
    expect(editor().find('.el-dialog').exists()).toBe(false)
    await click('create-cron')
    expect(editor().get('.el-dialog__title').text()).toBe(t('common.create'))
    expect(value(inputs().name)).toBe('')
    await inputs().name.setValue('晨报')
    await inputs().prompt.setValue('汇总昨天的数据')
    editor().getComponent({ name: 'ElSelect' }).vm.$emit('update:modelValue', 'b1')
    await flushPromises()
    vi.mocked(cron.list).mockResolvedValue({ items: [row('j3', '晨报'), row('j1', '日报')], total: 2 } as never)
    await click('save-cron')
    expect(cron.create).toHaveBeenCalledWith(expect.objectContaining({ bot_id: 'b1', name: '晨报', prompt: '汇总昨天的数据' }))
    expect(messages()).toEqual([t('common.saved')])
    expect(names()).toEqual(['晨报', '日报'])
  })

  it('edits the row that was clicked', async () => {
    vi.mocked(cron.update).mockResolvedValue(row('j2', '周报'))
    await open()
    await click('edit-j2')
    expect(editor().get('.el-dialog__title').text()).toBe(t('common.edit'))
    expect([value(inputs().name), value(inputs().prompt)]).toEqual(['周报', 'prompt of j2'])
    await inputs().name.setValue('双周报')
    await click('save-cron')
    expect(cron.update).toHaveBeenCalledWith('j2', expect.objectContaining({ name: '双周报' }), 3)
    expect(cron.create).not.toHaveBeenCalled()
  })
})

describe('CronView run history', () => {
  const drawer = () => wrapper.getComponent({ name: 'CronHistoryDrawer' })
  async function expand() {
    for (const icon of drawer().findAll('.el-table__expand-icon')) await icon.trigger('click')
    await flushPromises()
  }
  const replies = () => drawer().findAll('.run-detail pre:last-of-type').map((x) => x.text())
  /** 展开行里每条投递：渠道、状态、失败原因。 */
  const deliveries = () => drawer().findAll('.run-detail .el-table__body tr').map((r) => r.findAll('td').map((c) => c.text()))

  it('says why a notification did not arrive and where it was going', async () => {
    vi.mocked(cron.runs).mockResolvedValue({ total: 1, items: [run(1, 'done', {
      delivery: { errors: { '丙同事': 'recipient_unbound', 'team@example.com': 'smtp 550 rejected' } },
      deliveries: [
        delivery({ id: 1, platform: 'feishu', status: 'failed', error: 'no_private_chat_or_unambiguous_notification_app' }),
        delivery({ id: 2, platform: 'wecom', channel: 'webhook', status: 'failed', error: 'invalid webhook key' }),
        delivery({ id: 3, platform: 'wecom', status: 'sent' }),
      ],
    })] } as never)
    await open()
    await click('history-j1')
    await expand()
    const text = drawer().get('.run-detail').text()
    expect(text).toContain(`${t('cronDeliveryErrors.recipient_unbound')} (丙同事)`)
    expect(text).toContain('smtp 550 rejected (team@example.com)')
    expect(deliveries()).toEqual([
      [t('platforms.feishu'), t('notification.status.failed'), t('cronDeliveryErrors.no_private_chat_or_unambiguous_notification_app')],
      [t('notification.webhook'), t('notification.status.failed'), 'invalid webhook key'],
      [t('platforms.wecom'), t('notification.status.sent'), '—'],
    ])
  })

  it('says why a run was deliberately not sent', async () => {
    vi.mocked(cron.runs).mockResolvedValue({ total: 1, items: [run(1, 'CRON_NO_PUSH', { delivery: { quiet: 'nothing_to_report' } })] } as never)
    await open()
    await click('history-j1')
    await expand()
    expect(drawer().get('[data-test="run-quiet"]').text()).toContain(t('notification.status.nothing_to_report'))
  })

  it('pages through older runs and starts from the newest for another task', async () => {
    vi.mocked(cron.runs).mockImplementation(async (id, page = 1) => ({ items: [run(page, `${id} page ${page}`)], total: 120 }) as never)
    await open()
    await click('history-j1')
    expect(drawer().get('.el-drawer__title').text()).toBe(`${t('cron.history')} · 日报`)
    await expand()
    expect(replies()).toEqual(['j1 page 1'])
    // 每页 50 条，120 条正好三页。
    expect(drawer().findAll('.el-pager .number').map((x) => x.text())).toEqual(['1', '2', '3'])
    const page = (n: number) => drawer().findAll('.el-pager .number').find((x) => x.text() === String(n))!
    await page(3).trigger('click')
    await flushPromises()
    expect(cron.runs).toHaveBeenLastCalledWith('j1', 3)
    await expand()
    expect(replies()).toEqual(['j1 page 3'])
    // 刷新停在当前页。
    await drawer().findAll('button').find((b) => b.text() === t('common.refresh'))!.trigger('click')
    await flushPromises()
    expect(cron.runs).toHaveBeenLastCalledWith('j1', 3)
    await click('history-j2')
    expect(cron.runs).toHaveBeenLastCalledWith('j2', 1)
    expect(page(1).classes()).toContain('is-active')
  })

  it('shows the failure reason of a run that produced no reply', async () => {
    vi.mocked(cron.runs).mockResolvedValue({ total: 1, items: [{ ...run(1, ''), status: 'failed', reply: null, error_message: '节点离线' }] } as never)
    await open()
    await click('history-j1')
    await expand()
    expect(replies()).toEqual(['节点离线'])
  })

  it('reports history that could not be loaded instead of showing the previous task’s runs', async () => {
    vi.mocked(cron.runs).mockResolvedValueOnce({ items: [run(1, 'done')], total: 1 } as never).mockRejectedValueOnce(new ApiError(502, 502, '执行记录读取失败'))
    await open()
    await click('history-j1')
    expect(drawer().findAll('.el-table__expand-icon')).toHaveLength(1)
    await click('history-j2')
    expect(messages()).toEqual(['执行记录读取失败'])
    expect(drawer().findAll('.el-table__expand-icon')).toHaveLength(0)
  })
})

describe('CronView notification test', () => {
  const dialog = () => wrapper.getComponent({ name: 'CronNotificationTestDialog' })
  /** 当场被拒的目标，一行一个。 */
  const rejected = () => dialog().findAll('p:not(.hint)').map((p) => p.text())
  /** 每条投递的状态与失败原因。 */
  const results = () => dialog().findAll('.el-table__body tr').map((r) => r.findAll('td').slice(1).map((c) => c.text()))
  const refresh = async () => { await dialog().findAll('button').find((b) => b.text() === t('common.refresh'))!.trigger('click'); await flushPromises() }

  it('lists who was refused at once and how the rest are getting on', async () => {
    vi.mocked(cron.testNotification).mockResolvedValue({ outbox_ids: [1, 2], errors: { '丙同事': 'recipient_disabled', 'team@example.com': 'smtp 550 rejected' } })
    vi.mocked(cron.notificationTests).mockResolvedValue([
      delivery({ id: 1, platform: 'feishu', status: 'pending' }),
      delivery({ id: 2, platform: 'wecom', channel: 'webhook', status: 'failed', error: 'recipient_unbound' }),
    ])
    await open()
    await click('test-notification-j1')
    expect(rejected()).toEqual([`${t('cronDeliveryErrors.recipient_disabled')} (丙同事)`, 'smtp 550 rejected (team@example.com)'])
    expect(cron.notificationTests).toHaveBeenLastCalledWith('j1')
    expect(results()).toEqual([
      [t('notification.status.pending'), '—'],
      [t('notification.status.failed'), t('cronDeliveryErrors.recipient_unbound')],
    ])
    expect(dialog().findAll('.el-table__body tr')[1]!.get('td').text()).toBe(t('notification.webhook'))
    vi.mocked(cron.notificationTests).mockResolvedValue([delivery({ id: 1, platform: 'feishu', status: 'sent' })])
    await refresh()
    expect(results()).toEqual([[t('notification.status.sent'), '—']])
    // 换一个任务测试，上一个任务被拒的目标不留在里面。
    vi.mocked(cron.testNotification).mockResolvedValue({ outbox_ids: [3], errors: {} })
    await click('test-notification-j2')
    expect(vi.mocked(cron.testNotification).mock.calls.map(([job]) => job.id)).toEqual(['j1', 'j2'])
    expect(cron.notificationTests).toHaveBeenLastCalledWith('j2')
    expect(rejected()).toEqual([])
  })

  it('reports results that could not be refreshed and keeps the ones on screen', async () => {
    vi.mocked(cron.testNotification).mockResolvedValue({ outbox_ids: [1], errors: {} })
    vi.mocked(cron.notificationTests).mockResolvedValueOnce([delivery({ status: 'pending' })]).mockRejectedValueOnce(new ApiError(502, 502, '投递状态读取失败'))
    await open()
    await click('test-notification-j1')
    await refresh()
    expect(messages()).toEqual(['投递状态读取失败'])
    expect(results()).toEqual([[t('notification.status.pending'), '—']])
  })

  it('does not show another task’s results when the new ones cannot be loaded', async () => {
    vi.mocked(cron.testNotification).mockResolvedValue({ outbox_ids: [1], errors: {} })
    vi.mocked(cron.notificationTests).mockResolvedValueOnce([delivery({ status: 'sent' })]).mockRejectedValueOnce(new ApiError(502, 502, '投递状态读取失败'))
    await open()
    await click('test-notification-j1')
    expect(results()).toHaveLength(1)
    await click('test-notification-j2')
    expect(messages()).toEqual(['投递状态读取失败'])
    expect(results()).toEqual([])
  })

  it('says so when the test itself could not be sent', async () => {
    vi.mocked(cron.testNotification).mockRejectedValue(new ApiError(429, 429, '测试太频繁，请稍后再试'))
    await open()
    await click('test-notification-j1')
    expect(messages()).toEqual(['测试太频繁，请稍后再试'])
    expect(dialog().find('.el-dialog').exists()).toBe(false)
    // 失败后按钮恢复可用。
    expect(wrapper.get('[data-test="test-notification-j1"]').attributes('disabled')).toBeUndefined()
  })
})
