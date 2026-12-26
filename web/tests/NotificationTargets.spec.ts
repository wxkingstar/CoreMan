import type { VueWrapper } from '@vue/test-utils'
import { flushPromises } from '@vue/test-utils'
import { afterEach, describe, expect, it } from 'vitest'
import AlertSettings from '@/components/AlertSettings.vue'
import BatchAlertDialog from '@/components/BatchAlertDialog.vue'
import NotificationSettings from '@/components/NotificationSettings.vue'
import { i18n } from '@/i18n'
import { httpFailure, recordHttp, type SentRequest } from './httpRecorder'
import { all, button, cleanPage, click, notices, open, q, type } from './pageDom'

const t = i18n.global.t
let wrapper: VueWrapper | undefined
afterEach(() => { wrapper?.unmount(); wrapper = undefined; cleanPage() })

const writes = (sent: SentRequest[]) => sent.filter(r => !r.line.startsWith('GET'))

describe('alert recipients', () => {
  const app = (id: string, extra: object = {}) => ({ id, name: id, platform: 'feishu', enabled: true, capabilities: ['notify'], ...extra })
  const user = (id: string, source = 'sync') => ({ id, display_name: id, source, status: 'active' })
  const channel = { platform_app_id: 'demo-app', user_id: 'admin-1' }

  /** 列表接口按真实的分页与状态筛选应答；save 决定保存的结果。 */
  function backend(lists: { apps?: object[]; admins?: object[]; committee?: object[]; channels?: object[] }, save: (r: SentRequest) => unknown = () => null) {
    const page = (all: { status?: string }[], line: string) => {
      const at = new URL(line.split(' ')[1], 'https://example.com').searchParams
      const rows = all.filter(row => !at.get('status') || row.status === at.get('status'))
      const size = Number(at.get('per_page')), start = (Number(at.get('page')) - 1) * size
      return { items: rows.slice(start, start + size), total: rows.length }
    }
    return recordHttp((r) => {
      if (r.line === 'GET /api/admin/alert-settings') return { version: 3, channels: lists.channels ?? [] }
      if (r.line.startsWith('GET /api/admin/platform-apps?')) return page(lists.apps ?? [app('demo-app')], r.line)
      if (r.line.includes('role=platform_admin')) return page(lists.admins ?? [user('admin-1')], r.line)
      if (r.line.includes('role=ai_committee')) return page(lists.committee ?? [], r.line)
      return save(r)
    })
  }
  /** 每一行两个下拉：应用、接收人。 */
  const choices = (index: number) => all('.el-select-dropdown')[index].querySelectorAll<HTMLElement>('.el-select-dropdown__item')
  const names = (index: number) => [...choices(index)].map(o => o.textContent!.trim())
  const pick = (index: number, name: string) => click([...choices(index)].find(o => o.textContent!.includes(name)))

  it('adds a recipient and keeps saving against the latest version', async () => {
    const sent = backend({}, () => ({ version: 4, channels: [channel] }))
    wrapper = await open(AlertSettings)
    await click(button(t('alerts.add')))
    await pick(0, 'demo-app')
    await pick(1, 'admin-1')
    await click(button(t('common.save')))
    expect(writes(sent)).toEqual([{ line: 'PUT /api/admin/alert-settings', body: { channels: [channel] }, ifMatch: '"3"' }])
    expect(notices()).toEqual([`success: ${t('common.saved')}`])
    await click(button(t('common.save')))
    expect(writes(sent)[1].ifMatch).toBe('"4"')
  })

  it('offers only applications that can notify and people who can sign in', async () => {
    backend({
      apps: [app('demo-app'), app('disabled-app', { enabled: false }), app('login-app', { capabilities: ['login'] })],
      admins: [user('admin-1'), user('first-setup', 'bootstrap'), { ...user('left-admin'), status: 'inactive' }],
      committee: [user('committee-1'), { ...user('left-committee'), status: 'inactive' }],
    })
    wrapper = await open(AlertSettings)
    await click(button(t('alerts.add')))
    expect(names(0)).toEqual([`demo-app (${t('platforms.feishu')})`])
    expect(names(1)).toEqual(['admin-1', 'committee-1'])
  })

  it('offers applications and people beyond the first page', async () => {
    const many = <T>(make: (id: string) => T, prefix: string) => Array.from({ length: 101 }, (_, i) => make(`${prefix}-${i + 1}`))
    backend({ apps: many(app, 'app'), admins: many(user, 'admin'), committee: many(user, 'committee') })
    wrapper = await open(AlertSettings)
    await click(button(t('alerts.add')))
    expect(names(0)).toHaveLength(101)
    expect(names(0)).toContain(`app-101 (${t('platforms.feishu')})`)
    expect(names(1)).toHaveLength(202)
    expect(names(1)).toEqual(expect.arrayContaining(['admin-101', 'committee-101']))
  })

  // 后端最多收 20 个。
  it('stops adding at twenty recipients', async () => {
    backend({ channels: Array.from({ length: 19 }, () => channel) })
    wrapper = await open(AlertSettings)
    await click(button(t('alerts.add')))
    expect(all('.alert-row')).toHaveLength(20)
    expect(button(t('alerts.add')).disabled).toBe(true)
  })

  // 没读全就保存，会用空名单盖掉现有的接收人。
  it.each([
    ['the request fails', () => { throw httpFailure(503, '服务暂不可用') }, '服务暂不可用'],
    ['the list stops short of its total', () => ({ items: [], total: 5 }), t('alerts.incomplete')],
  ])('cannot be saved when %s', async (_name, apps, reason) => {
    const sent = recordHttp(r => r.line.includes('/platform-apps') ? apps()
      : r.line.includes('/users') ? { items: [], total: 0 } : { version: 3, channels: [] })
    wrapper = await open(AlertSettings)
    expect(notices()).toEqual([`error: ${reason}`])
    expect(button(t('common.save')).disabled).toBe(true)
    await click(button(t('common.save')))
    expect(writes(sent)).toEqual([])
  })

  it('keeps the edited recipients when saving fails', async () => {
    backend({}, () => { throw httpFailure(422, '接收人未绑定平台') })
    wrapper = await open(AlertSettings)
    await click(button(t('alerts.add')))
    await click(button(t('common.save')))
    expect(notices()).toEqual(['error: 接收人未绑定平台'])
    expect(all('.alert-row')).toHaveLength(1)
    expect(button(t('common.save')).disabled).toBe(false)
  })
})

describe('mail notification settings', () => {
  const saved = { enabled: true, host: 'smtp.example.com', port: 465, security: 'tls', username: 'robot', sender: 'robot@example.com' }
  const password = () => q<HTMLInputElement>('input[autocomplete="new-password"]')!
  const save = () => click(q('[data-test="save-smtp"]'))

  it('leaves the stored password alone until a new one is typed', async () => {
    let version = 3
    const sent = recordHttp(r => ({ ...saved, version: r.line.startsWith('PUT') ? ++version : version, has_password: true }))
    wrapper = await open(NotificationSettings)
    expect(password().placeholder).toBe(t('smtp.saved'))
    await save()
    expect(writes(sent)).toEqual([{ line: 'PUT /api/admin/notification-settings', body: saved, ifMatch: '"3"' }])
    expect(notices()).toEqual([`success: ${t('common.saved')}`])

    await type(password(), 'example-password')
    await save()
    expect(writes(sent)[1]).toMatchObject({ body: { ...saved, password: 'example-password' }, ifMatch: '"4"' })
    // 存好就清空，下一次保存不再带它。
    expect(password().value).toBe('')
    await save()
    expect(writes(sent)[2]).toMatchObject({ body: saved, ifMatch: '"5"' })
    expect(writes(sent)[2].body).not.toHaveProperty('password')
  })

  it('saves what was changed in the form', async () => {
    const sent = recordHttp(r => ({ ...saved, version: 3, has_password: true, ...(r.body as object) }))
    wrapper = await open(NotificationSettings)
    const input = (label: string) => all('.smtp-grid .el-form-item')
      .find(row => row.querySelector('label')!.textContent!.trim() === t(`smtp.${label}`))!.querySelector('input')
    await type(input('host'), 'mail.example.com')
    await type(input('username'), 'other-robot')
    await type(input('sender'), 'other@example.com')
    await type(input('port'), '587')
    await click(all('.el-select-dropdown__item').find(o => o.textContent!.trim() === 'STARTTLS'))
    await click(q('.notification-settings .el-switch__input'))
    await save()
    expect(writes(sent)[0].body).toEqual({
      enabled: false, host: 'mail.example.com', port: 587, security: 'starttls', username: 'other-robot', sender: 'other@example.com',
    })
  })

  it('says whether a password is stored', async () => {
    recordHttp(r => ({ ...saved, version: 0, has_password: r.line.startsWith('PUT') }))
    wrapper = await open(NotificationSettings)
    expect(password().placeholder).toBe(t('smtp.unset'))
    await type(password(), 'example-password')
    await save()
    expect(password().placeholder).toBe(t('smtp.saved'))
  })

  it('keeps what was typed when saving fails', async () => {
    recordHttp((r) => {
      if (r.line.startsWith('PUT')) throw httpFailure(422, '发件邮箱不正确')
      return { ...saved, version: 3, has_password: true }
    })
    wrapper = await open(NotificationSettings)
    await type(password(), 'example-password')
    await save()
    expect(notices()).toEqual(['error: 发件邮箱不正确'])
    expect(password().value).toBe('example-password')
    expect(q('[data-test="save-smtp"]')!.classList.contains('is-loading')).toBe(false)
  })

  // 没读到现有配置就保存，会用空表单盖掉线上的配置。
  it('locks the form when the settings cannot be loaded', async () => {
    const sent = recordHttp(() => { throw httpFailure(503, '服务暂不可用') })
    wrapper = await open(NotificationSettings)
    expect(notices()).toEqual(['error: 服务暂不可用'])
    expect(password().disabled).toBe(true)
    await save()
    expect(writes(sent)).toEqual([])
  })
})

describe('large batch reminder', () => {
  const saved = {
    version: 3, enabled: true, threshold: 1000, timezone: 'UTC', url_host: 'hooks.example.com',
    header_names: ['X-First', 'X-Second'], template: '{}', variables: ['count'],
  }
  const at = <T extends HTMLElement = HTMLButtonElement>(test: string) => q<T>(`[data-test="${test}"]`)!
  const show = async () => { wrapper = await open(BatchAlertDialog, { modelValue: true }) }

  it('stays open with everything typed when saving fails', async () => {
    const sent = recordHttp((r) => {
      if (r.line.startsWith('PUT')) throw httpFailure(422, '地址无法使用')
      return saved
    })
    await show()
    await type(at<HTMLInputElement>('alert-url'), 'https://new.example.com/hook')
    await type(at<HTMLInputElement>('alert-header-value-0'), 'example-value')
    await click(at('alert-save'))
    expect(writes(sent)).toHaveLength(1)
    expect(notices()).toEqual(['error: 地址无法使用'])
    expect(wrapper!.emitted('update:modelValue')).toBeUndefined()
    expect(at<HTMLInputElement>('alert-url').value).toBe('https://new.example.com/hook')
    expect(at<HTMLInputElement>('alert-header-value-0').value).toBe('example-value')
    expect(at('alert-save').disabled).toBe(false)
  })

  it('cannot be saved or tested when the current settings are not loaded', async () => {
    const sent = recordHttp(() => { throw httpFailure(503, '服务暂不可用') })
    await show()
    expect(notices()).toEqual(['error: 服务暂不可用'])
    expect(at('alert-save').disabled).toBe(true)
    expect(at('alert-test').disabled).toBe(true)
    await click(at('alert-save'))
    await click(at('alert-test'))
    expect(writes(sent)).toEqual([])
  })

  // 上次打开时读到过，这次没读到：不能拿上次的内容去保存。
  it('cannot be saved when opening it again fails to load', async () => {
    let failing = false
    recordHttp(() => {
      if (failing) throw httpFailure(503, '服务暂不可用')
      return saved
    })
    await show()
    expect(at('alert-save').disabled).toBe(false)
    await wrapper!.setProps({ modelValue: false })
    failing = true
    await wrapper!.setProps({ modelValue: true })
    await flushPromises()
    expect(at('alert-save').disabled).toBe(true)
    expect(at('alert-test').disabled).toBe(true)
  })

  it('asks for an address before it can be switched on', async () => {
    const sent = recordHttp(r => ({ ...saved, enabled: r.line.startsWith('PUT'), url_host: '', header_names: [] }))
    await show()
    await click(at('alert-enabled').querySelector<HTMLElement>('input') ?? at('alert-enabled'))
    await click(at('alert-save'))
    expect(notices()).toEqual([`warning: ${t('batchAlert.urlRequired')}`])
    expect(writes(sent)).toEqual([])
    await type(at<HTMLInputElement>('alert-url'), 'https://hooks.example.com/x')
    await click(at('alert-save'))
    expect(writes(sent)[0].body).toMatchObject({ enabled: true, url: 'https://hooks.example.com/x' })
  })

  it('drops the header that was deleted', async () => {
    const sent = recordHttp(() => saved)
    await show()
    await click(at('alert-header-remove-0'))
    await click(at('alert-save'))
    await flushPromises()
    expect(writes(sent)).toMatchObject([{ body: { headers: [{ name: 'X-Second' }] }, ifMatch: '"3"' }])
  })
})
