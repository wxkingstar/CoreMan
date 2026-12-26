import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import ElementPlus, { ElMessage } from 'element-plus'
import { createPinia, setActivePinia } from 'pinia'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

vi.mock('@/api/admin', () => ({
  platformApps: { list: vi.fn(), runs: vi.fn(), update: vi.fn(), create: vi.fn(), test: vi.fn(), sync: vi.fn(), remove: vi.fn() },
  syncRuns: { get: vi.fn() },
}))

import { platformApps } from '@/api/admin'
import { ApiError } from '@/api/client'
import type { SyncRun } from '@/api/types'
import PlatformAppFormDialog from '@/components/platformApps/PlatformAppFormDialog.vue'
import SyncRunsDialog from '@/components/SyncRunsDialog.vue'
import { i18n } from '@/i18n'
import { VERSION_CONFLICT_CODE } from '@/utils/errors'
import PlatformAppsView from '@/views/PlatformAppsView.vue'

/** 后端收到的完整内容；密钥是脱敏值，原样带回表示「未修改」，空值会被当成清除。 */
const BODY = {
  platform: 'wecom', name: '通讯录', capabilities: ['contact_sync', 'login', 'callback'], corp_id: 'ww1', app_id: '1000002',
  secret: 'su••••ue', callback_token: 'to••••en', callback_aes_key: 'ae••••ey', extra: { region: 'cn' }, enabled: true,
}
const APP = { ...BODY, id: 'p1', version: 3, callback_url: 'https://example.com/callback/p1', created_at: '', updated_at: '' }
const OTHER = { ...APP, id: 'p2', name: '通知应用', version: 8, corp_id: 'ww2' }

const messages = () => ({
  success: vi.spyOn(ElMessage, 'success').mockReturnValue({ close: () => {} }),
  warning: vi.spyOn(ElMessage, 'warning').mockReturnValue({ close: () => {} }),
  error: vi.spyOn(ElMessage, 'error').mockReturnValue({ close: () => {} }),
})
let toast: ReturnType<typeof messages>
let wrapper: VueWrapper

beforeEach(async () => {
  setActivePinia(createPinia())
  vi.resetAllMocks()
  toast = messages()
  vi.mocked(platformApps.list).mockImplementation(async () => ({ items: [{ ...APP }, { ...OTHER }], total: 2, page: 1, per_page: 50 }) as never)
  vi.mocked(platformApps.runs).mockResolvedValue([])
  vi.mocked(platformApps.update).mockImplementation(async (id, body, version) => ({ ...APP, ...body, id, version: version + 1 }) as never)
  // 弹框靠离场动画结束后销毁内容（destroy-on-close），所以不用测试工具默认的动画桩。
  wrapper = mount(PlatformAppsView, {
    global: { plugins: [ElementPlus, i18n], stubs: { transition: false, 'transition-group': false } }, attachTo: document.body,
  })
  await flushPromises()
})
afterEach(() => {
  wrapper.unmount()
  vi.restoreAllMocks()
})

async function click(test: string) {
  await wrapper.get(`[data-test="${test}"]`).trigger('click')
  await flushPromises()
}
const dialog = () => wrapper.getComponent(PlatformAppFormDialog)
const field = (label: string) => dialog().findAll('.el-form-item').find(i => i.find('.el-form-item__label').text() === label)!
const formOpen = () => {
  const overlay = dialog().find<HTMLElement>('.el-overlay')
  return overlay.exists() && overlay.element.style.display !== 'none'
}
async function save() {
  await click('save-app')
  await vi.waitFor(() => expect(dialog().find('[data-test="save-app"].is-loading').exists()).toBe(false))
}
/** 等弹框关完、内容也销毁。 */
const formClosed = () => vi.waitFor(() => expect(dialog().find('.el-form').exists()).toBe(false))

describe('saving a platform app', () => {
  it('sends the edited fields with the id and version and leaves the rest as it was', async () => {
    await click('edit-p2')
    expect(field('名称').get('input').element.value).toBe('通知应用')
    await field('名称').get('input').setValue('消息通知')
    await save()
    expect(platformApps.update).toHaveBeenCalledTimes(1)
    expect(platformApps.update).toHaveBeenCalledWith('p2', { ...BODY, corp_id: 'ww2', name: '消息通知' }, 8)
    expect(platformApps.create).not.toHaveBeenCalled()
    expect(toast.success).toHaveBeenCalledWith('保存成功')
    await formClosed()
    // 保存后列表要重新取，下一次编辑才带得上新版本号。
    expect(platformApps.list).toHaveBeenCalledTimes(2)
  })

  it('puts every edited field in its own place', async () => {
    await click('edit-p1')
    expect(field('求助回复回调地址').get('input').element.value).toBe('https://example.com/callback/p1')
    await field('应用 ID').get('input').setValue('1000009')
    await field('能力').findAll('.el-checkbox').find(c => c.text() === '通知')!.get('input').setValue(true)
    await field('已启用').get('.el-switch').trigger('click')
    for (const [label, value] of [['密钥', 'new-secret'], ['回调 Token', 'new-token'], ['回调 AES Key', 'new-key']]) {
      await field(label).get('[data-test="modify"]').trigger('click')
      await field(label).get('input').setValue(value)
    }
    await save()
    expect(platformApps.update).toHaveBeenCalledWith('p1', {
      ...BODY, app_id: '1000009', capabilities: [...BODY.capabilities, 'notify'], enabled: false,
      secret: 'new-secret', callback_token: 'new-token', callback_aes_key: 'new-key',
    }, 3)
  })

  it('does not submit a new app without the required fields', async () => {
    await click('create-app')
    await field('名称').get('input').setValue('新应用')
    await save()
    await vi.waitFor(() => {
      expect(field('企业 ID').get('.el-form-item__error').text()).toBe('请输入企业 ID')
      expect(field('密钥').get('.el-form-item__error').text()).toBe('请输入密钥')
    })
    expect(platformApps.create).not.toHaveBeenCalled()
    expect(formOpen()).toBe(true)
  })

  // 编号没清掉的话，新建的内容会盖掉刚才看过的那个应用。
  it('creates a new app after another one was opened for editing', async () => {
    await click('edit-p1')
    await dialog().findAll('.el-dialog__footer button')[0].trigger('click')
    await formClosed()
    await click('create-app')
    expect(field('名称').get('input').element.value).toBe('')
    expect(field('扩展参数').get('textarea').element.value).toBe('{}')
    expect(field('求助回复回调地址')).toBeUndefined()
    await field('名称').get('input').setValue('新应用')
    await field('企业 ID').get('input').setValue('ww9')
    await field('密钥').get('input').setValue('new-secret')
    await save()
    expect(platformApps.update).not.toHaveBeenCalled()
    expect(platformApps.create).toHaveBeenCalledWith({
      platform: 'wecom', name: '新应用', capabilities: [], corp_id: 'ww9', app_id: null, secret: 'new-secret',
      callback_token: null, callback_aes_key: null, extra: {}, enabled: true,
    })
  })

  it('closes and reloads when someone else changed the app meanwhile', async () => {
    vi.mocked(platformApps.update).mockRejectedValueOnce(new ApiError(409, VERSION_CONFLICT_CODE, 'conflict'))
    await click('edit-p1')
    await save()
    expect(toast.warning).toHaveBeenCalledWith('数据已被他人修改，请刷新后重试')
    expect(toast.error).not.toHaveBeenCalled()
    await formClosed()
    expect(platformApps.list).toHaveBeenCalledTimes(2)
  })

  // 「记录已存在」也是 409，但不是并发冲突：填好的内容不能丢。
  it('keeps the form with the original reason for any other conflict', async () => {
    vi.mocked(platformApps.update).mockRejectedValueOnce(new ApiError(409, 409, '应用已存在'))
    await click('edit-p1')
    await save()
    expect(toast.error).toHaveBeenCalledWith('应用已存在')
    expect(toast.warning).not.toHaveBeenCalled()
    expect(formOpen()).toBe(true)
    expect(platformApps.list).toHaveBeenCalledTimes(1)
  })

  it('puts a rejected field next to its input and clears it on the next try', async () => {
    vi.mocked(platformApps.update).mockRejectedValueOnce(new ApiError(422, 422, 'invalid', [{ loc: ['body', 'app_id'], msg: 'Value error, 已被占用', type: 'value_error' }]))
    await click('edit-p1')
    await save()
    await vi.waitFor(() => expect(field('应用 ID').get('.el-form-item__error').text()).toBe('已被占用'))
    expect(field('名称').find('.el-form-item__error').exists()).toBe(false)
    expect(toast.error).toHaveBeenCalledWith('应用 ID：已被占用')
    expect(formOpen()).toBe(true)
    // 再存一次被退的是另一项：上次的提示要撤掉。
    vi.mocked(platformApps.update).mockRejectedValueOnce(new ApiError(422, 422, 'invalid', [{ loc: ['body', 'name'], msg: 'Value error, 名称太长', type: 'value_error' }]))
    await save()
    await vi.waitFor(() => expect(field('名称').get('.el-form-item__error').text()).toBe('名称太长'))
    await vi.waitFor(() => expect(field('应用 ID').find('.el-form-item__error').exists()).toBe(false))
    await dialog().findAll('.el-dialog__footer button')[0].trigger('click')
    await formClosed()
    await click('edit-p2')
    expect(field('名称').classes()).not.toContain('is-error')
    expect(dialog().text()).not.toContain('名称太长')
  })

  it('does not submit extra settings that are not JSON', async () => {
    await click('edit-p1')
    await field('扩展参数').get('textarea').setValue('{region: cn')
    await save()
    expect(toast.error).toHaveBeenCalledWith('扩展参数不是合法的 JSON')
    expect(platformApps.update).not.toHaveBeenCalled()
    expect(formOpen()).toBe(true)
    await field('扩展参数').get('textarea').setValue('{"region": "jp"}')
    await save()
    expect(platformApps.update).toHaveBeenCalledWith('p1', { ...BODY, extra: { region: 'jp' } }, 3)
  })
})

describe('switching a platform app on or off', () => {
  // 回调 Token、加密 Key 少带一个，后端就会把它清掉，只能去开放平台重新配。
  it('changes nothing but the enabled flag', async () => {
    await click('toggle-p1')
    expect(vi.mocked(platformApps.update).mock.calls).toEqual([['p1', { ...BODY, enabled: false }, 3]])
    // 不刷新页面接着启用：要带保存后的新版本号，否则会被当成别人改过。
    await click('toggle-p1')
    expect(platformApps.update).toHaveBeenLastCalledWith('p1', { ...BODY, enabled: true }, 4)
  })
})

describe('testing the connection of a platform app', () => {
  it('reports success only when the platform accepted the credentials', async () => {
    vi.mocked(platformApps.test).mockResolvedValueOnce({ ok: true, message: '12 个部门' } as never).mockResolvedValueOnce({ ok: true, message: '' } as never)
    await click('test-p2')
    expect(platformApps.test).toHaveBeenCalledWith('p2')
    expect(toast.success).toHaveBeenLastCalledWith('连接测试成功: 12 个部门')
    await click('test-p2')
    expect(toast.success).toHaveBeenLastCalledWith('连接测试成功')
    expect(toast.error).not.toHaveBeenCalled()
  })

  it.each([
    ['the reason given by the platform', { ok: false, message: '密钥不正确' }, '密钥不正确'],
    ['a general message without a reason', { ok: false, message: '' }, '加载失败'],
  ])('reports a refusal with %s', async (_name, result, text) => {
    vi.mocked(platformApps.test).mockResolvedValueOnce(result as never)
    await click('test-p1')
    expect(toast.error).toHaveBeenCalledWith(text)
    expect(toast.success).not.toHaveBeenCalled()
  })

  it('reports a request that failed altogether', async () => {
    vi.mocked(platformApps.test).mockRejectedValueOnce(new Error('网络不通'))
    await click('test-p1')
    expect(toast.error).toHaveBeenCalledWith('网络不通')
    expect(toast.success).not.toHaveBeenCalled()
  })
})

describe('sync history of a platform app', () => {
  const run = (over: Partial<SyncRun>): SyncRun =>
    ({ id: 1, status: 'success', started_at: '2026-09-10T00:00:00Z', finished_at: '2026-09-10T00:01:00Z', stats: {}, error: null, triggered_by: null, ...over })
  const RUNS = [
    run({ id: 12, stats: { departments: 4, users_total: 31, created: 5, updated: 6, disabled: 2, reactivated: 1, login_name_conflicts: ['user-a', 'user-b'], field_conflicts: ['user-c:email'] } }),
    run({ id: 11, status: 'failed', started_at: '2026-09-09T00:00:00Z', finished_at: null, error: '通讯录权限不足' }),
  ]
  const history = () => wrapper.getComponent(SyncRunsDialog)
  const cells = (row: number) => history().findAll('.el-table__body tbody tr.el-table__row')[row].findAll('td')

  it('shows the people counts, who conflicted and why a run failed', async () => {
    vi.mocked(platformApps.runs).mockResolvedValue(RUNS)
    await click('runs-p1')
    expect(platformApps.runs).toHaveBeenLastCalledWith('p1')
    const ok = cells(0).map(c => c.text())
    expect(ok.slice(0, 4)).toEqual(['12', '成功', '2026-09-10 08:00:00', '2026-09-10 08:01:00'])
    expect(cells(0)[4].findAll('.stat-line').map(l => l.text())).toEqual(
      ['部门数: 4', '用户总数: 31', '新增: 5', '更新: 6', '停用: 2', '重新启用: 1'])
    const conflicts = cells(0)[5].findAll('.el-collapse-item')
    expect(conflicts.map(c => c.get('.el-collapse-item__header').text())).toEqual(['登录名冲突 (2)', '字段冲突 (1)'])
    expect(conflicts.map(c => c.findAll('.el-collapse-item__content > div').map(d => d.text()))).toEqual([['user-a', 'user-b'], ['user-c:email']])
    expect(ok[6]).toBe('-')
    expect(cells(0)[1].find('.el-tag--success').exists()).toBe(true)
    expect(cells(1)[1].find('.el-tag--danger').exists()).toBe(true)
    // 取到之后加载遮罩要撤掉。
    await vi.waitFor(() => expect(history().find('.el-loading-mask').exists()).toBe(false))

    const failed = cells(1).map(c => c.text())
    expect(failed.slice(0, 4)).toEqual(['11', '失败', '2026-09-09 08:00:00', '—'])
    expect(failed.slice(5)).toEqual(['-', '通讯录权限不足'])
  })

  it('loads the history of the app that was opened, and only when it is opened', async () => {
    const calls = () => vi.mocked(platformApps.runs).mock.calls.length
    const before = calls()
    expect(history().find('.el-table').exists()).toBe(false)
    vi.mocked(platformApps.runs).mockImplementation(async id => [run({ id: id === 'p1' ? 21 : 22 })])
    await click('runs-p1')
    expect(cells(0)[0].text()).toBe('21')
    // 右上角的叉和底部按钮都要关得掉。
    await history().get('.el-dialog__headerbtn').trigger('click')
    await vi.waitFor(() => expect(history().props('modelValue')).toBe(false))
    await click('runs-p2')
    expect(platformApps.runs).toHaveBeenLastCalledWith('p2')
    expect(cells(0)[0].text()).toBe('22')
    expect(calls()).toBe(before + 2)
    await history().get('.el-dialog__footer button').trigger('click')
    await flushPromises()
    expect(history().props('modelValue')).toBe(false)
  })
})
