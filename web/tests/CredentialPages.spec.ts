import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import ElementPlus, { ElMessage, ElMessageBox } from 'element-plus'
import { createPinia, setActivePinia } from 'pinia'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { createMemoryHistory, createRouter } from 'vue-router'

vi.mock('@/api/admin', () => ({ bots: { list: vi.fn() }, users: { list: vi.fn(), get: vi.fn() } }))
vi.mock('@/api/infrastructure', async (importOriginal) => ({
  ...await importOriginal<typeof import('@/api/infrastructure')>(),
  credentials: {
    clients: vi.fn(), keys: vi.fn(), create: vi.fn(), update: vi.fn(), rotate: vi.fn(), rotateKey: vi.fn(), silentWriteOptions: vi.fn(),
    groupRoutes: vi.fn(), groupRouteOptions: vi.fn(), addGroupRoute: vi.fn(), removeGroupRoute: vi.fn(),
  },
}))
vi.mock('@/api/personalCredentials', () => ({ personalCredentials: { request: vi.fn(), submit: vi.fn(), confirm: vi.fn(), cancel: vi.fn() } }))

import { bots } from '@/api/admin'
import { ApiError } from '@/api/client'
import { credentials, type ApiClient, type ApiClientGroupRoute, type JwtKey } from '@/api/infrastructure'
import { personalCredentials, type CredentialRequest } from '@/api/personalCredentials'
import { i18n } from '@/i18n'
import { useAuthStore } from '@/stores/auth'
import CredentialRequestView from '@/views/CredentialRequestView.vue'
import CredentialsView from '@/views/CredentialsView.vue'

const opened: VueWrapper[] = []
let error: ReturnType<typeof vi.spyOn>
const button = (wrapper: VueWrapper, text: string) => wrapper.findAll('button').find((b) => b.text() === text)!
async function press(target: { trigger: (event: string) => Promise<void> }) {
  await target.trigger('click')
  await flushPromises()
}

beforeEach(() => {
  vi.clearAllMocks()
  setActivePinia(createPinia())
  useAuthStore().user = { id: 'me', login_name: 'x', display_name: 'X', role: 'platform_admin', locale: 'zh', email: null, avatar_url: null, source: 'sync', team_id: null }
  error = vi.spyOn(ElMessage, 'error').mockReturnValue({ close: () => {} })
})
afterEach(() => {
  opened.splice(0).forEach((wrapper) => wrapper.unmount())
  vi.restoreAllMocks()
  document.body.innerHTML = ''
})

describe('API client credentials', () => {
  const client = (over: Partial<ApiClient> = {}): ApiClient => ({
    app_key: 'demo-client', name: '工单系统', scopes: ['tasks'], bot_ids: ['b1', 'b2'], silent_writes: [], task_creator_ids: [],
    enabled: true, version: 1, last_used_at: null, has_secret: true, ...over,
  })
  let stored: ApiClient
  let confirm: ReturnType<typeof vi.spyOn>

  async function open() {
    const wrapper = mount(CredentialsView, { global: { plugins: [ElementPlus, i18n] }, attachTo: document.body })
    opened.push(wrapper)
    await flushPromises()
    return wrapper
  }

  beforeEach(() => {
    stored = client()
    vi.mocked(credentials.clients).mockImplementation(async () => ({ items: [{ ...stored }], total: 1, page: 1, per_page: 50 }))
    vi.mocked(credentials.keys).mockResolvedValue([])
    confirm = vi.spyOn(ElMessageBox, 'confirm')
  })

  describe('rotating a client secret', () => {
    const shown = (wrapper: VueWrapper) => wrapper.find('.secret textarea')

    // 旧密钥一轮换就失效：没确认不能发请求，发了就必须把新密钥给出来，而且只给这一次。
    it('asks first, shows the new secret once and forgets it when the dialog is closed', async () => {
      vi.mocked(credentials.rotate).mockImplementation(async (row) => {
        stored = client({ version: row.version + 1 })
        return { ...stored, secret: `new-secret-${stored.version}` }
      })
      const wrapper = await open()
      confirm.mockRejectedValueOnce('cancel')
      await press(button(wrapper, '轮换密钥'))
      expect(confirm.mock.calls[0][0]).toContain('旧密钥会立即失效')
      expect(credentials.rotate).not.toHaveBeenCalled()
      expect(error).not.toHaveBeenCalled()

      confirm.mockResolvedValue('confirm')
      await press(button(wrapper, '轮换密钥'))
      expect(credentials.rotate).toHaveBeenLastCalledWith(expect.objectContaining({ app_key: 'demo-client', version: 1 }))
      expect((shown(wrapper).element as HTMLTextAreaElement).value).toBe('new-secret-2')
      expect(shown(wrapper).isVisible()).toBe(true)
      await press(button(wrapper, '确定'))
      expect(shown(wrapper).isVisible()).toBe(false)
      expect((shown(wrapper).element as HTMLTextAreaElement).value).toBe('')

      // 列表已经重取：再轮换一次带的是新版本号，不会报版本冲突。
      await press(button(wrapper, '轮换密钥'))
      expect(credentials.rotate).toHaveBeenLastCalledWith(expect.objectContaining({ version: 2 }))
      expect((shown(wrapper).element as HTMLTextAreaElement).value).toBe('new-secret-3')
    })

    it('says why when it fails, and can be tried again', async () => {
      vi.mocked(credentials.rotate).mockRejectedValueOnce(new ApiError(409, 409, '调用方已被修改'))
        .mockResolvedValueOnce({ ...client({ version: 2 }), secret: 'new-secret' })
      confirm.mockResolvedValue('confirm')
      const wrapper = await open()
      await press(button(wrapper, '轮换密钥'))
      expect(error).toHaveBeenCalledWith('调用方已被修改')
      expect(shown(wrapper).exists()).toBe(false)
      await press(button(wrapper, '轮换密钥'))
      expect((shown(wrapper).element as HTMLTextAreaElement).value).toBe('new-secret')
    })
  })

  it('switches to a new signing key only after it is confirmed', async () => {
    const key = (kid: string, is_active: boolean): JwtKey => ({ kid, is_active, created_at: '2026-01-01T00:00:00Z', retired_at: null })
    vi.mocked(credentials.keys).mockResolvedValue([key('key-1', true)])
    vi.mocked(credentials.rotateKey).mockImplementation(async () => {
      vi.mocked(credentials.keys).mockResolvedValue([key('key-2', true), key('key-1', false)])
      return key('key-2', true) as never
    })
    const wrapper = await open()
    await press(wrapper.get('#tab-keys'))
    const rows = () => wrapper.findAll('#pane-keys .el-table__row').map((r) => r.findAll('td').slice(0, 2).map((c) => c.text()))
    confirm.mockRejectedValueOnce('close')
    await press(button(wrapper, '生成并启用新密钥'))
    expect(confirm.mock.calls[0][0]).toContain('旧公钥保留 24 小时')
    expect(credentials.rotateKey).not.toHaveBeenCalled()
    expect(error).not.toHaveBeenCalled()
    expect(rows()).toEqual([['key-1', '使用中']])
    confirm.mockResolvedValue('confirm')
    vi.mocked(credentials.rotateKey).mockRejectedValueOnce(new ApiError(409, 409, '密钥正在轮换'))
    await press(button(wrapper, '生成并启用新密钥'))
    expect(error).toHaveBeenCalledWith('密钥正在轮换')
    expect(rows()).toEqual([['key-1', '使用中']])
    await press(button(wrapper, '生成并启用新密钥'))
    expect(credentials.rotateKey).toHaveBeenCalledTimes(2)
    expect(rows()).toEqual([['key-2', '使用中'], ['key-1', '已退役']])
  })

  describe('serving groups with a service account', () => {
    const route = (over: Partial<ApiClientGroupRoute> = {}): ApiClientGroupRoute => ({
      id: 'route-1', bot_id: 'b1', bot_key: 'intake', bot_name: '工单助手', chat_id: 'oc_sales', chat_name: '销售群', service_user_id: 'svc-1', service_user: 'svc-demo',
      created_at: '2026-01-01T00:00:00Z', ...over,
    })
    const dialog = (wrapper: VueWrapper) => wrapper.findAll('.el-dialog').find((d) => d.find('.group-add').exists())!
    const listed = (wrapper: VueWrapper) => dialog(wrapper).findAll('.el-table__row').map((r) => r.findAll('td').slice(0, 3).map((c) => c.text()))
    const select = (wrapper: VueWrapper, name: string) => wrapper.findAllComponents({ name: 'ElSelect' }).find((s) => s.attributes('data-test') === name)!
    const add = (wrapper: VueWrapper) => wrapper.get('[data-test="group-add"]')
    async function pick(wrapper: VueWrapper, name: string, value: string) {
      select(wrapper, name).vm.$emit('update:modelValue', value)
      select(wrapper, name).vm.$emit('change', value)
      await flushPromises()
    }
    async function openGroups() {
      const wrapper = await open()
      await press(wrapper.get('[data-test="client-groups"]'))
      return wrapper
    }

    beforeEach(() => {
      vi.mocked(bots.list).mockResolvedValue({ items: [
        { id: 'b1', name: '工单助手', bot_key: 'intake', platform: 'feishu' }, { id: 'b2', name: '售后助手', bot_key: 'after_sales', platform: 'feishu' },
      ] as never, total: 2, page: 1, per_page: 200 })
      vi.mocked(credentials.groupRoutes).mockResolvedValue([])
      vi.mocked(credentials.groupRouteOptions).mockImplementation(async (botId) => ({
        bot_chats: botId === 'b2' ? [{ chat_id: 'oc_returns', name: '退货群' }] : [{ chat_id: 'oc_sales', name: '销售群' }],
        alert_sources: [{ chat_id: 'oc_returns', service_user_id: 'svc-2' }, { chat_id: 'oc_alerts', service_user_id: 'svc-2' }],
        service_users: [{ id: 'svc-1', login_name: 'svc-demo', display_name: null }, { id: 'svc-2', login_name: 'svc-alert', display_name: '告警账号' }],
      }))
      vi.mocked(credentials.addGroupRoute).mockImplementation(async (_key, body) => {
        stored = client({ group_routes: 1 })
        return route({ ...body, bot_name: '售后助手', chat_name: null, service_user: 'svc-alert' })
      })
    })

    it('adds the chosen group and names it in the list', async () => {
      const wrapper = await openGroups()
      expect(credentials.groupRoutes).toHaveBeenCalledWith('demo-client')
      expect(select(wrapper, 'group-bot').props('modelValue')).toBe('b1')
      // 换员工后，可选的群要换成这个员工所在的群。
      await pick(wrapper, 'group-bot', 'b2')
      expect(credentials.groupRouteOptions).toHaveBeenLastCalledWith('b2')
      const groups = select(wrapper, 'group-chat').findAllComponents({ name: 'ElOption' }).map((o) => [o.props('label'), o.props('value')])
      expect(groups).toEqual([['退货群', 'oc_returns'], ['oc_alerts', 'oc_alerts']])
      expect(add(wrapper).attributes('disabled')).toBeDefined()
      // 选了有告警来源的群，顺带填上那条来源绑定的服务账号。
      await pick(wrapper, 'group-user', 'svc-1')
      expect(add(wrapper).attributes('disabled')).toBeDefined()
      await pick(wrapper, 'group-user', '')
      await pick(wrapper, 'group-chat', 'oc_returns')
      expect(select(wrapper, 'group-user').props('modelValue')).toBe('svc-2')
      expect(add(wrapper).attributes('disabled')).toBeUndefined()
      await press(add(wrapper))
      expect(vi.mocked(credentials.addGroupRoute).mock.calls).toEqual([['demo-client', { bot_id: 'b2', chat_id: 'oc_returns', service_user_id: 'svc-2' }]])
      expect(listed(wrapper)).toEqual([['售后助手', '退货群oc_returns', 'svc-alert']])
      // 群选择已清空，不会再点一下又提交同一个群。
      expect(select(wrapper, 'group-chat').props('modelValue')).toBe('')
      expect(add(wrapper).attributes('disabled')).toBeDefined()
      expect(wrapper.get('[data-test="client-groups"]').text()).toContain('(1)')
    })

    it('drops the chosen group when another employee is picked', async () => {
      const wrapper = await openGroups()
      await pick(wrapper, 'group-chat', 'oc_sales')
      await pick(wrapper, 'group-user', 'svc-1')
      expect(add(wrapper).attributes('disabled')).toBeUndefined()
      await pick(wrapper, 'group-bot', 'b2')
      expect(select(wrapper, 'group-chat').props('modelValue')).toBe('')
      expect(add(wrapper).attributes('disabled')).toBeDefined()
    })

    it('keeps the service account that was already chosen and trims a typed group id', async () => {
      const wrapper = await openGroups()
      await pick(wrapper, 'group-user', 'svc-1')
      await pick(wrapper, 'group-chat', 'oc_alerts')
      expect(select(wrapper, 'group-user').props('modelValue')).toBe('svc-1')
      await pick(wrapper, 'group-chat', ' oc_typed ')
      await press(add(wrapper))
      expect(credentials.addGroupRoute).toHaveBeenCalledWith('demo-client', { bot_id: 'b1', chat_id: 'oc_typed', service_user_id: 'svc-1' })
    })

    it('lists nothing when adding is refused', async () => {
      vi.mocked(credentials.addGroupRoute).mockRejectedValueOnce(new ApiError(409, 409, '这个群已经由别的调用方承接'))
      const wrapper = await openGroups()
      await pick(wrapper, 'group-chat', 'oc_sales')
      expect(add(wrapper).attributes('disabled')).toBeDefined()
      await pick(wrapper, 'group-user', 'svc-1')
      await press(add(wrapper))
      expect(error).toHaveBeenCalledWith('这个群已经由别的调用方承接')
      expect(listed(wrapper)).toEqual([])
      expect(select(wrapper, 'group-chat').props('modelValue')).toBe('oc_sales')
      await press(add(wrapper))
      expect(credentials.addGroupRoute).toHaveBeenCalledTimes(2)
      expect(listed(wrapper)).toHaveLength(1)
    })

    it('starts from a blank form when opened again', async () => {
      const wrapper = await openGroups()
      await pick(wrapper, 'group-chat', 'oc_sales')
      await pick(wrapper, 'group-user', 'svc-1')
      await press(wrapper.get('[data-test="client-groups"]'))
      expect([select(wrapper, 'group-chat').props('modelValue'), select(wrapper, 'group-user').props('modelValue')]).toEqual(['', ''])
    })

    // 删掉以后服务账号就不能再在这个群里驱动员工：点错不能删，删了列表和条数都要跟着变。
    it('removes a group only after it is confirmed', async () => {
      stored = client({ group_routes: 2 })
      vi.mocked(credentials.groupRoutes).mockResolvedValue([route(), route({ id: 'route-2', chat_id: 'oc_returns', chat_name: '退货群' })])
      vi.mocked(credentials.removeGroupRoute).mockImplementation(async () => { stored = client({ group_routes: 1 }); return null as never })
      const wrapper = await openGroups()
      const remove = () => press(dialog(wrapper).findAll('.el-table__row')[0].get('button'))
      confirm.mockRejectedValueOnce('cancel')
      await remove()
      expect(confirm.mock.calls[0][0]).toContain('删除这条承接配置？')
      expect(credentials.removeGroupRoute).not.toHaveBeenCalled()
      expect(listed(wrapper)).toHaveLength(2)
      confirm.mockResolvedValue('confirm')
      await remove()
      expect(vi.mocked(credentials.removeGroupRoute).mock.calls).toEqual([['demo-client', 'route-1']])
      expect(listed(wrapper)).toEqual([['工单助手', '退货群oc_returns', 'svc-demo']])
      expect(wrapper.get('[data-test="client-groups"]').text()).toContain('(1)')

      vi.mocked(credentials.removeGroupRoute).mockRejectedValueOnce(new ApiError(404, 404, '承接配置不存在'))
      await remove()
      expect(error).toHaveBeenCalledWith('承接配置不存在')
      expect(listed(wrapper)).toHaveLength(1)
      await remove()
      expect(listed(wrapper)).toEqual([])
    })
  })
})

describe('credential request page failures', () => {
  const request: CredentialRequest = {
    id: 'r1', bot_name: 'Demo 助手', platform: 'wecom', purpose: '查询你在 Demo 系统里的订单',
    fields: [{ key: 'DEMO_USERNAME', label: '账号', secret: false, placeholder: '' }, { key: 'DEMO_PIN', label: 'PIN', secret: true, placeholder: '' }],
    save: true, status: 'open', expires_at: '2026-10-03T02:00:00Z', security_note: '不会发送给 AI 模型。',
  }
  const browserRequest: CredentialRequest = {
    ...request, fields: [{ key: 'BROWSER_SECRET', label: 'Demo 授权码', secret: true, placeholder: '' }], save: false,
    browser_secret: {
      label: 'Demo 授权码', length: 16, origin: 'https://mail.example.com', agent: 'agent:demo', device: 'Laptop',
      possibly_exposed: false, lines: ['密钥：「Demo 授权码」'], warning: null, confirm_on_web: true,
    },
  }

  async function open(path = '/credential-requests/r1') {
    const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/credential-requests/:id', component: CredentialRequestView }] })
    await router.push(path)
    const wrapper = mount({ template: '<router-view />' }, { global: { plugins: [ElementPlus, i18n, router] }, attachTo: document.body })
    opened.push(wrapper)
    await flushPromises()
    return wrapper
  }
  const typed = (wrapper: VueWrapper, key: string) => wrapper.get(`input[data-test="field-${key}"]`)
  const reason = (wrapper: VueWrapper) => wrapper.get('[data-test="error"]').text()

  // 显示成「已提交」的话，用户以为给到了，任务却一直在等，两边都不知道卡在哪。
  it('says why a submission was refused, keeps what was typed and lets it be sent again', async () => {
    vi.mocked(personalCredentials.request).mockResolvedValue(request)
    vi.mocked(personalCredentials.submit).mockRejectedValueOnce(new ApiError(410, 410, '这张表单已过期'))
      .mockResolvedValueOnce({ status: 'saved', keys: ['DEMO_PIN', 'DEMO_USERNAME'], message: '' })
    const wrapper = await open()
    await typed(wrapper, 'DEMO_USERNAME').setValue('alice')
    await typed(wrapper, 'DEMO_PIN').setValue('pin-778899')
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(reason(wrapper)).toBe('这张表单已过期')
    expect(wrapper.find('[data-test="saved"]').exists()).toBe(false)
    expect((typed(wrapper, 'DEMO_PIN').element as HTMLInputElement).value).toBe('pin-778899')
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(personalCredentials.submit).toHaveBeenLastCalledWith('r1', { DEMO_USERNAME: 'alice', DEMO_PIN: 'pin-778899' }, {})
    expect(wrapper.find('[data-test="saved"]').exists()).toBe(true)
    expect(wrapper.find('[data-test="error"]').exists()).toBe(false)
  })

  it.each([
    ['confirm', 'confirm', '密钥已经过期，请重新获取'], ['cancel', 'cancel', '只有本人可以取消'],
  ] as const)('keeps the buttons when "%s" on a browser secret is refused', async (action, control, message) => {
    vi.mocked(personalCredentials.request).mockResolvedValue(browserRequest)
    vi.mocked(personalCredentials[action]).mockRejectedValueOnce(new ApiError(410, 410, message))
      .mockResolvedValueOnce({ status: action === 'confirm' ? 'saved' : 'declined', message: '处理好了' })
    const wrapper = await open('/credential-requests/r1#confirm=n0nce')
    await press(wrapper.get(`[data-test="${control}"]`))
    expect(reason(wrapper)).toBe(message)
    expect(wrapper.find('[data-test="saved"]').exists()).toBe(false)
    await press(wrapper.get(`[data-test="${control}"]`))
    expect(wrapper.get('[data-test="saved"]').text()).toContain('处理好了')
    expect(wrapper.find('[data-test="error"]').exists()).toBe(false)
  })

  it.each([
    [new ApiError(403, 403, '只有本人可以打开'), '只有本人可以打开'], [new Error(''), '无法打开这张表单'],
  ])('explains why the form cannot be opened: %s', async (failure, message) => {
    vi.mocked(personalCredentials.request).mockRejectedValueOnce(failure)
    const wrapper = await open()
    expect(reason(wrapper)).toBe(message)
    expect(wrapper.find('form').exists()).toBe(false)
    expect(wrapper.find('[data-test="saved"]').exists()).toBe(false)
  })
})
