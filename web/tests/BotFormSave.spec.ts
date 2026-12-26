import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import ElementPlus, { ElMessage, ElMessageBox } from 'element-plus'
import { createPinia, setActivePinia } from 'pinia'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

vi.mock('qrcode', () => ({ default: { toDataURL: vi.fn().mockResolvedValue('data:image/png;base64,qr') } }))
vi.mock('@/api/feishuApps', () => ({
  feishuApps: { startRegistration: vi.fn(), registration: vi.fn(), cancelRegistration: vi.fn(), observePermission: vi.fn(), applyScopes: vi.fn() },
}))
vi.mock('@/api/wecomBots', () => ({
  wecomBots: { startProvision: vi.fn(), provision: vi.fn(), cancelProvision: vi.fn() },
}))
vi.mock('@/api/admin', () => ({
  bots: { create: vi.fn(), validate: vi.fn(), patch: vi.fn(), get: vi.fn() },
  relays: { list: vi.fn(), models: vi.fn() },
  catalog: { list: vi.fn() },
  settings: { defaults: vi.fn() },
  teams: { list: vi.fn().mockResolvedValue([]) },
}))

import { bots, catalog, relays, settings } from '@/api/admin'
import { ApiError } from '@/api/client'
import { feishuApps } from '@/api/feishuApps'
import { wecomBots } from '@/api/wecomBots'
import type { BotOut, RelayOut } from '@/api/types'
import FeishuRegistrationDialog from '@/components/feishuApp/FeishuRegistrationDialog.vue'
import WecomProvisionDialog from '@/components/wecomBot/WecomProvisionDialog.vue'
import { i18n } from '@/i18n'
import { useAuthStore } from '@/stores/auth'
import BotForm from '@/views/BotForm.vue'

const SONNET = 'vllm/claude-sonnet-4-6'
const OPUS = 'vllm/claude-opus-4-6'
const CODEX = 'codex/gpt-5.5'

const relay = (over: Partial<RelayOut>) => ({
  id: 'r1', name: 'claude01', unavailable_reason: null, effective_models: [SONNET], model_provider: 'claude', team_id: null, team_name: null,
  is_active: true, health_status: 'healthy', default_model: SONNET, ...over,
}) as RelayOut
const claudeRelay = relay({})
const codexRelay = relay({ id: 'r2', name: 'codex01', effective_models: [CODEX], model_provider: 'codex', default_model: CODEX })

const editBot: BotOut = {
  id: 'b1', bot_key: 'sales_bot', platform: 'wecom', name: '销售助手', description: '回答售前问题',
  avatar_url: null, enabled: true, team_id: 't1', team_name: '销售', created_by: 'me', created_by_name: 'U',
  relay_server_id: 'r1', relay_name: 'claude01', relay_url: 'http://192.0.2.1:1',
  model: SONNET, backend: 'claude', working_dir: '/home/ai/sales_bot', workspace_state: 'ready', workspace_error: null,
  verbosity_level: 1, effort_level: null, sse_timeout_seconds: 3600, welcome_message: null, rich_cards: true, dev_mode: false,
  group_observe: 'off', group_observe_scope: '', group_role: 'member', unprompted_system_tokens: false, auto_switch: 'on', group_observe_ready: false,
  member_count: 0, allowed_user_count: 0,
  permissions: {
    role: 'creator', can_view_sensitive: true, can_view_env_full: false, can_edit: true, can_switch_relay: true,
    can_toggle: true, can_delete: true, can_manage_members: true, can_reassign_team: true,
  },
  version: 1, created_at: '', updated_at: '',
  system_prompt: '你是销售助手', credentials: { bot_id: 'bot-1', secret: '••••••••' }, env_vars: { FOO: '••••••••' },
}
const feishuBot: BotOut = { ...editBot, platform: 'feishu', group_observe_ready: true, credentials: { app_id: 'cli_1', app_secret: '••••••••' } }
const observingBot: BotOut = { ...feishuBot, group_observe: 'on', group_observe_scope: '库存问题' }

interface FormVm { form: Record<string, unknown> & { credentials: Record<string, string> }; selectRelay: (id: string) => Promise<void>; moreOpen: string[] }
const vmOf = (wrapper: VueWrapper) => wrapper.vm as unknown as FormVm
const field = (wrapper: VueWrapper, name: string) => wrapper.get(`[data-test="${name}"]`)
const valueOf = (wrapper: VueWrapper, selector: string) => (wrapper.get(selector).element as HTMLInputElement).value

async function pick(wrapper: VueWrapper, name: string, value: unknown): Promise<void> {
  const select = field(wrapper, name).findComponent({ name: 'ElSelect' })
  select.vm.$emit('update:modelValue', value)
  select.vm.$emit('change', value)
  await flushPromises()
}
async function click(wrapper: VueWrapper, name: string): Promise<void> {
  await field(wrapper, name).trigger('click')
  await flushPromises()
}

describe('BotForm saving', () => {
  const opened: VueWrapper[] = []
  let error: ReturnType<typeof vi.spyOn>

  async function open(props: { mode: 'create' | 'edit'; bot?: BotOut }) {
    const wrapper = mount(BotForm, { props, global: { plugins: [ElementPlus, i18n] }, attachTo: document.body })
    opened.push(wrapper)
    await flushPromises()
    return wrapper
  }

  beforeEach(() => {
    vi.clearAllMocks()
    setActivePinia(createPinia())
    useAuthStore().user = { id: 'me', login_name: 'u', display_name: 'U', role: 'member', locale: 'zh', email: null, avatar_url: null, source: 'sync', team_id: 't1' }
    vi.mocked(bots.validate).mockResolvedValue({ valid: true })
    vi.mocked(bots.patch).mockImplementation(async (_id, body) => ({ ...editBot, ...body, version: 2 }) as BotOut)
    vi.mocked(relays.list).mockResolvedValue({ items: [claudeRelay, codexRelay], total: 2, page: 1, per_page: 200 })
    vi.mocked(relays.models).mockImplementation(async (id: string) => id === 'r2'
      ? { provider: 'codex', mode: 'inherit', models: [CODEX], default: CODEX }
      : { provider: 'claude', mode: 'inherit', models: [SONNET, OPUS], default: SONNET })
    vi.mocked(catalog.list).mockResolvedValue([
      { provider: 'claude', model: SONNET, supports_xhigh: false, supports_max: false, retired: false, is_default: true, display_name: null, sort_order: 1, backend: 'claude' },
      { provider: 'codex', model: CODEX, supports_xhigh: true, supports_max: false, retired: false, is_default: true, display_name: null, sort_order: 1, backend: 'codex' },
    ])
    vi.mocked(settings.defaults).mockResolvedValue({ default_model: SONNET, default_verbosity_level: 2, default_effort_level: 'high' })
    vi.mocked(feishuApps.observePermission).mockResolvedValue({ status: 'granted' })
    error = vi.spyOn(ElMessage, 'error').mockReturnValue({ close: () => {} })
  })
  afterEach(() => {
    opened.splice(0).forEach((wrapper) => wrapper.unmount())
    vi.restoreAllMocks()
    document.body.innerHTML = ''
  })

  describe('edit sends exactly the field that was changed', () => {
    const radio = (name: string, index: number) => async (w: VueWrapper) => { await field(w, name).findAll('input[type="radio"]')[index].setValue() }
    const cases: [string, BotOut, (w: VueWrapper) => Promise<unknown>, unknown][] = [
      ['description', editBot, (w) => field(w, 'description').get('textarea').setValue('回答售后问题'), '回答售后问题'],
      // 表单里没有头像输入框，直接改表单状态：别处填进来的头像也要能存下去。
      ['avatar_url', editBot, async (w) => { vmOf(w).form.avatar_url = 'https://example.com/a.png' }, 'https://example.com/a.png'],
      ['model', editBot, (w) => pick(w, 'model', OPUS), OPUS],
      ['verbosity_level', editBot, (w) => pick(w, 'verbosity', 3), 3],
      ['effort_level', editBot, (w) => pick(w, 'effort', 'medium'), 'medium'],
      ['sse_timeout_seconds', editBot, (w) => pick(w, 'sse_timeout', 7200), 7200],
      ['welcome_message', editBot, (w) => field(w, 'welcome').get('textarea').setValue('你好，有什么可以帮你？'), '你好，有什么可以帮你？'],
      ['model_pinned', editBot, (w) => field(w, 'model-pinned').get('.el-switch').trigger('click'), true],
      ['group_observe', feishuBot, radio('group-observe', 2), 'on'],
      ['group_role', feishuBot, radio('group-role', 1), 'dispatcher'],
      ['group_observe_scope', observingBot, (w) => field(w, 'group-observe-scope').get('textarea').setValue('退货问题'), '退货问题'],
      ['system_prompt', editBot, (w) => field(w, 'system_prompt').get('textarea').setValue('你是售后助手'), '你是售后助手'],
      ['credentials', editBot, async (w) => {
        await field(w, 'cred-secret').get('[data-test="modify"]').trigger('click')
        await field(w, 'cred-secret').get('input').setValue('new-secret')
      }, { bot_id: 'bot-1', secret: 'new-secret' }],
      ['env_vars', editBot, (w) => field(w, 'row-value-0').get('input').setValue('bar'), { FOO: 'bar' }],
    ]

    it.each(cases)('%s', async (name, bot, change, expected) => {
      const wrapper = await open({ mode: 'edit', bot })
      await change(wrapper)
      await flushPromises()
      await click(wrapper, 'submit')
      expect(vi.mocked(bots.patch).mock.calls).toEqual([['b1', { [name]: expected }, 1]])
      expect(wrapper.emitted('saved')).toHaveLength(1)
    })
  })

  // 每一项都不是默认值：打开表单时漏读哪一项，改个名字就会把它顺带清回默认。
  it('leaves everything else alone when a fully configured employee is renamed', async () => {
    vi.mocked(relays.list).mockResolvedValue({ items: [relay({ workspace_root: '/srv/one', runtime_node_id: 'n1', runtime_name: 'node-1' })], total: 1, page: 1, per_page: 200 })
    const bot: BotOut = {
      ...observingBot, avatar_url: 'https://example.com/a.png', model: 'vllm/retired-model', working_dir: '/data/shared/sales', verbosity_level: 3, effort_level: 'max',
      sse_timeout_seconds: 7200, welcome_message: '你好', rich_cards: false, dev_mode: true, group_role: 'dispatcher', unprompted_system_tokens: true, auto_switch: 'off', model_pinned: true,
    }
    const wrapper = await open({ mode: 'edit', bot })
    expect(valueOf(wrapper, '[data-test="group-observe-scope"] textarea')).toBe('库存问题')
    expect(field(wrapper, 'group-role').findAll('input[type="radio"]').map((r) => (r.element as HTMLInputElement).checked)).toEqual([false, true])
    await field(wrapper, 'name').get('input').setValue('新名字')
    await click(wrapper, 'submit')
    expect(vi.mocked(bots.patch).mock.calls).toEqual([['b1', { name: '新名字' }, 1]])
  })

  // 表单里没下发的敏感字段是空的，带上去就等于把线上配置清空。
  it.each(['system_prompt', 'credentials', 'env_vars'] as const)('never sends %s when the server did not hand it out', async (name) => {
    const partial = { ...editBot }
    delete partial[name]
    const wrapper = await open({ mode: 'edit', bot: partial })
    await field(wrapper, 'name').get('input').setValue('新名字')
    await click(wrapper, 'submit')
    expect(vi.mocked(bots.patch).mock.calls).toEqual([['b1', { name: '新名字' }, 1]])
  })

  it('sends nothing and closes when nothing was changed', async () => {
    const info = vi.spyOn(ElMessage, 'info').mockReturnValue({ close: () => {} })
    const wrapper = await open({ mode: 'edit', bot: editBot })
    await click(wrapper, 'submit')
    expect(bots.patch).not.toHaveBeenCalled()
    expect(info).toHaveBeenCalledWith('没有需要保存的改动')
    expect(wrapper.emitted('cancel')).toHaveLength(1)
    expect(wrapper.emitted('saved')).toBeUndefined()
  })

  it('asks before throwing away edits on cancel, and leaves at once when there are none', async () => {
    const confirm = vi.spyOn(ElMessageBox, 'confirm').mockRejectedValueOnce('cancel')
    const wrapper = await open({ mode: 'edit', bot: editBot })
    await field(wrapper, 'name').get('input').setValue('新名字')
    await wrapper.get('.form-footer [data-test="cancel"]').trigger('click')
    await flushPromises()
    expect(confirm.mock.calls[0][0]).toBe('还有未保存的修改，确定离开并放弃吗？')
    expect(wrapper.emitted('cancel')).toBeUndefined()
    expect(valueOf(wrapper, '[data-test="name"] input')).toBe('新名字')
    confirm.mockResolvedValueOnce('confirm' as never)
    await wrapper.get('.form-footer [data-test="cancel"]').trigger('click')
    await flushPromises()
    expect(wrapper.emitted('cancel')).toHaveLength(1)

    confirm.mockClear()
    const untouched = await open({ mode: 'edit', bot: editBot })
    await untouched.get('.form-footer [data-test="cancel"]').trigger('click')
    await flushPromises()
    expect(confirm).not.toHaveBeenCalled()
    expect(untouched.emitted('cancel')).toHaveLength(1)
  })

  it('asks before throwing away a half-filled new employee, but not a blank one', async () => {
    const confirm = vi.spyOn(ElMessageBox, 'confirm').mockRejectedValueOnce('cancel')
    const wrapper = await open({ mode: 'create' })
    await field(wrapper, 'bot_key').get('input').setValue('sales_bot')
    await wrapper.get('.form-footer [data-test="cancel"]').trigger('click')
    await flushPromises()
    expect(confirm).toHaveBeenCalledTimes(1)
    expect(wrapper.emitted('cancel')).toBeUndefined()

    // 自动填好的默认模型、运行时不算改动。
    const blank = await open({ mode: 'create' })
    await blank.get('.form-footer [data-test="cancel"]').trigger('click')
    await flushPromises()
    expect(confirm).toHaveBeenCalledTimes(1)
    expect(blank.emitted('cancel')).toHaveLength(1)
  })

  // 目录后来收紧了档位：员工存着的旧档位不能在改名字时被顺带改掉；真换了模型才降档。
  it('keeps a stored effort level until the model itself is changed', async () => {
    const bot: BotOut = { ...editBot, model: CODEX, effort_level: 'max', relay_server_id: 'r2' }
    const wrapper = await open({ mode: 'edit', bot })
    await field(wrapper, 'name').get('input').setValue('新名字')
    await click(wrapper, 'submit')
    expect(vi.mocked(bots.patch).mock.calls).toEqual([['b1', { name: '新名字' }, 1]])

    vi.mocked(bots.patch).mockClear()
    const switched = await open({ mode: 'edit', bot })
    await pick(switched, 'model', SONNET)
    await click(switched, 'submit')
    expect(vi.mocked(bots.patch).mock.calls).toEqual([['b1', { model: SONNET, effort_level: 'high' }, 1]])
  })

  it('keeps a hand-typed working directory when the identifier changes afterwards', async () => {
    const wrapper = await open({ mode: 'create' })
    await field(wrapper, 'bot_key').get('input').setValue('sales_bot')
    expect(valueOf(wrapper, '[data-test="working_dir"] input')).toBe('/home/ai/sales_bot')
    await field(wrapper, 'working_dir').get('input').setValue('/data/shared/sales')
    await field(wrapper, 'bot_key').get('input').setValue('after_sales_bot')
    expect(valueOf(wrapper, '[data-test="working_dir"] input')).toBe('/data/shared/sales')
  })

  it('builds the working directory under the root of the chosen runtime', async () => {
    vi.mocked(relays.list).mockResolvedValue({ items: [
      relay({ workspace_root: '/srv/one', runtime_node_id: 'n1', runtime_name: 'node-1' }),
      relay({ id: 'r3', name: 'claude03', workspace_root: '/srv/two', runtime_node_id: 'n2', runtime_name: 'node-2', health_status: 'unknown' }),
    ], total: 2, page: 1, per_page: 200 })
    const wrapper = await open({ mode: 'create' })
    // 自动挑中的运行时先给出占位目录，填了标识再跟着变。
    expect(valueOf(wrapper, '[data-test="working_dir"] input')).toBe('/srv/one/project')
    await field(wrapper, 'bot_key').get('input').setValue('sales_bot')
    expect(valueOf(wrapper, '[data-test="working_dir"] input')).toBe('/srv/one/sales_bot')
    await vmOf(wrapper).selectRelay('r3')
    await flushPromises()
    expect(valueOf(wrapper, '[data-test="working_dir"] input')).toBe('/srv/two/sales_bot')
    await field(wrapper, 'bot_key').get('input').setValue('after_sales_bot')
    expect(valueOf(wrapper, '[data-test="working_dir"] input')).toBe('/srv/two/after_sales_bot')
  })

  it('clears the typed credentials when the platform is switched', async () => {
    const wrapper = await open({ mode: 'create' })
    await pick(wrapper, 'platform', 'wecom')
    await field(wrapper, 'cred-bot_id').get('input').setValue('bot-id')
    await field(wrapper, 'cred-secret').get('input').setValue('old-secret')
    await pick(wrapper, 'platform', 'feishu')
    await pick(wrapper, 'platform', 'wecom')
    expect(valueOf(wrapper, '[data-test="cred-bot_id"] input')).toBe('')
    expect(valueOf(wrapper, '[data-test="cred-secret"] input')).toBe('')
  })

  describe('creating the employee fails after the scan succeeded', () => {
    const invalid = new ApiError(422, 422, '参数校验失败', [
      { loc: ['body', 'working_dir'], msg: 'Value error, 工作目录必须是绝对路径', type: 'value_error' },
    ])
    async function fillAndSubmit(wrapper: VueWrapper) {
      await field(wrapper, 'bot_key').get('input').setValue('sales_bot')
      await field(wrapper, 'name').get('input').setValue('销售')
      await vmOf(wrapper).selectRelay('r1')
      await click(wrapper, 'submit')
    }
    /** 弹窗收起、说明原因、就地标红，而且填过的内容都还在。 */
    function expectBackOnForm(wrapper: VueWrapper) {
      expect(error).toHaveBeenCalledWith('工作目录：工作目录必须是绝对路径')
      expect(field(wrapper, 'working_dir').classes()).toContain('is-error')
      expect(vmOf(wrapper).moreOpen).toEqual(['more'])
      expect(valueOf(wrapper, '[data-test="bot_key"] input')).toBe('sales_bot')
      expect(valueOf(wrapper, '[data-test="name"] input')).toBe('销售')
      expect(wrapper.emitted('saved')).toBeUndefined()
    }
    /** 改好以后能再扫一次：弹窗是等人扫码的样子，不是还停在「正在创建」。 */
    async function retry(wrapper: VueWrapper, dialog: VueWrapper, scanned: object) {
      vi.mocked(bots.create).mockResolvedValueOnce(editBot)
      await field(wrapper, 'working_dir').get('input').setValue('/data/sales')
      await click(wrapper, 'submit')
      expect(dialog.props()).toMatchObject({ visible: true, busy: false })
      dialog.vm.$emit('succeeded', scanned)
      await flushPromises()
      expect(bots.create).toHaveBeenLastCalledWith(expect.objectContaining({ working_dir: '/data/sales' }))
      expect(wrapper.emitted('saved')).toEqual([[editBot]])
    }

    it('returns to the form with the reason (Feishu)', async () => {
      vi.mocked(feishuApps.startRegistration).mockResolvedValue({ id: 'reg1', purpose: 'create', status: 'pending', bot_id: null, app_id: null, url: 'https://example.com/scan', expires_at: '', retry_after: 30, error: null, created_at: null, reused: false })
      vi.mocked(bots.create).mockRejectedValueOnce(invalid)
      const wrapper = await open({ mode: 'create' })
      await fillAndSubmit(wrapper)
      const dialog = wrapper.findComponent(FeishuRegistrationDialog)
      expect(dialog.props('visible')).toBe(true)
      const scanned = { id: 'reg1', purpose: 'create', status: 'succeeded', app_id: 'cli_1' }
      dialog.vm.$emit('succeeded', scanned)
      await flushPromises()
      expect(bots.create).toHaveBeenCalledWith(expect.objectContaining({ feishu_registration_id: 'reg1' }))
      expect(dialog.props('visible')).toBe(false)
      expectBackOnForm(wrapper)
      await retry(wrapper, dialog, scanned)
    })

    it('returns to the form with the reason (WeCom)', async () => {
      vi.mocked(settings.defaults).mockResolvedValue({ default_model: SONNET, default_verbosity_level: 2, default_effort_level: 'high', wecom_qr_provisioning_enabled: true })
      vi.mocked(wecomBots.startProvision).mockResolvedValue({ id: 'p1', status: 'pending', bot_id: null, wecom_bot_id: null, url: 'https://example.com/scan', upstream_status: null, verified: false, expires_at: '', retry_after: 30, error: null, created_at: null, reused: false })
      vi.mocked(bots.create).mockRejectedValueOnce(invalid)
      const wrapper = await open({ mode: 'create' })
      await pick(wrapper, 'platform', 'wecom')
      await fillAndSubmit(wrapper)
      const dialog = wrapper.findComponent(WecomProvisionDialog)
      expect(dialog.props('visible')).toBe(true)
      const scanned = { id: 'p1', status: 'succeeded', wecom_bot_id: 'aib-1', verified: true }
      dialog.vm.$emit('succeeded', scanned)
      await flushPromises()
      expect(bots.create).toHaveBeenCalledWith(expect.objectContaining({ wecom_provision_id: 'p1' }))
      expect(dialog.props('visible')).toBe(false)
      expectBackOnForm(wrapper)
      vi.spyOn(ElMessageBox, 'alert').mockResolvedValue('confirm' as never)
      await retry(wrapper, dialog, scanned)
    })
  })
})
