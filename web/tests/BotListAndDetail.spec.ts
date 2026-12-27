import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import ElementPlus, { ElMessage, ElMessageBox } from 'element-plus'
import { createPinia, setActivePinia } from 'pinia'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { createMemoryHistory, createRouter } from 'vue-router'

vi.mock('@/api/admin', () => ({
  bots: { list: vi.fn(), usedModels: vi.fn().mockResolvedValue([]), get: vi.fn(), patch: vi.fn(), toggle: vi.fn() },
  relays: { list: vi.fn().mockResolvedValue({ items: [], total: 0, page: 1, per_page: 200 }), models: vi.fn().mockResolvedValue({ provider: 'claude', mode: 'inherit', models: ['demo/model'], default: 'demo/model' }) },
  catalog: { list: vi.fn().mockResolvedValue([]) },
  settings: { defaults: vi.fn().mockResolvedValue({ default_model: 'demo/model', default_verbosity_level: 4, default_effort_level: null }) },
  teams: { list: vi.fn().mockResolvedValue([]) },
}))
vi.mock('@/api/feishuApps', () => ({ feishuApps: { overview: vi.fn(), observePermission: vi.fn() } }))
vi.mock('@/api/apiAccess', () => ({ botApiAccess: { get: vi.fn() } }))
vi.mock('@/api/groupObserve', () => ({ groupObserve: { decisions: vi.fn() } }))
vi.mock('@/api/collaboration', () => ({ collaboration: { get: vi.fn() }, humanCollaboration: { list: vi.fn() } }))
vi.mock('@/api/workspace', () => ({ workspace: { get: vi.fn(), list: vi.fn() } }))

import { bots } from '@/api/admin'
import { botApiAccess } from '@/api/apiAccess'
import { ApiError, type User } from '@/api/client'
import { collaboration, humanCollaboration } from '@/api/collaboration'
import { feishuApps } from '@/api/feishuApps'
import { groupObserve } from '@/api/groupObserve'
import type { BotOut, BotPermissions } from '@/api/types'
import { workspace } from '@/api/workspace'
import WorkspaceDrawer from '@/components/WorkspaceDrawer.vue'
import { i18n } from '@/i18n'
import { useAuthStore } from '@/stores/auth'
import BotDetailView from '@/views/BotDetailView.vue'
import BotForm from '@/views/BotForm.vue'
import BotsView from '@/views/BotsView.vue'

const permissions: BotPermissions = {
  role: 'creator', can_view_sensitive: true, can_view_env_full: false, can_edit: true, can_switch_relay: true,
  can_toggle: true, can_delete: true, can_manage_members: true, can_reassign_team: false,
}
/** 列表接口下发的样子：不带提示词、凭证与环境变量。 */
const listed = (over: Partial<BotOut> = {}): BotOut => ({
  id: 'b1', bot_key: 'sales_bot', platform: 'wecom', name: '销售助手', description: '', avatar_url: null, enabled: true,
  team_id: 't1', team_name: '销售', created_by: 'me', created_by_name: 'U', relay_server_id: 'r1', relay_name: 'claude01',
  relay_url: 'http://192.0.2.1:1', model: 'demo/model', backend: 'claude', working_dir: '/home/ai/sales_bot',
  workspace_state: 'ready', workspace_error: null, verbosity_level: 1, effort_level: null, sse_timeout_seconds: 3600,
  welcome_message: null, rich_cards: true, dev_mode: false, group_observe: 'off', group_observe_scope: '', group_role: 'member',
  unprompted_system_tokens: false, auto_switch: 'on', group_observe_ready: true, member_count: 0, allowed_user_count: 0,
  permissions, version: 1, created_at: '2026-09-10T00:00:00Z', updated_at: '2026-09-10T00:00:00Z', ...over,
})
const full = (over: Partial<BotOut> = {}): BotOut => listed({
  system_prompt: '你是销售助手', credentials: { bot_id: 'bot-1', secret: '••••••••' }, env_vars: { FOO: '••••••••' }, ...over,
})

let router: ReturnType<typeof createRouter>
let error: ReturnType<typeof vi.spyOn>
const opened: VueWrapper[] = []

function signIn(over: Partial<User> = {}) {
  useAuthStore().user = { id: 'me', login_name: 'u', display_name: 'U', role: 'member', locale: 'zh', email: null, avatar_url: null, source: 'sync', team_id: 't1', ...over }
}
async function openPage(path: string, stubs: Record<string, boolean> = {}) {
  router = createRouter({
    history: createMemoryHistory(),
    routes: [{ path: '/bots', name: 'bots', component: BotsView }, { path: '/bots/:id', name: 'bot-detail', component: BotDetailView }],
  })
  await router.push(path)
  await router.isReady()
  const wrapper = mount({ template: '<router-view />' }, { global: { plugins: [ElementPlus, i18n, router], stubs }, attachTo: document.body })
  opened.push(wrapper)
  await flushPromises()
  return wrapper
}
async function click(wrapper: VueWrapper, selector: string): Promise<void> {
  await wrapper.get(selector).trigger('click')
  await flushPromises()
}
const button = (wrapper: VueWrapper, text: string) => wrapper.findAll('button').find((b) => b.text() === text)!
const nameInput = (wrapper: VueWrapper) => wrapper.findComponent(BotForm).get('[data-test="name"] input')
const lastQuery = () => vi.mocked(bots.list).mock.lastCall![0]

beforeEach(() => {
  vi.clearAllMocks()
  sessionStorage.clear()
  setActivePinia(createPinia())
  signIn()
  vi.mocked(bots.list).mockResolvedValue({ items: [listed()], total: 1, page: 1, per_page: 50 })
  vi.mocked(bots.get).mockResolvedValue(full())
  vi.mocked(bots.patch).mockImplementation(async (_id, body, version) => ({ ...full(), ...body, version: version + 1 }) as BotOut)
  vi.mocked(feishuApps.observePermission).mockResolvedValue({ status: 'granted' })
  error = vi.spyOn(ElMessage, 'error').mockReturnValue({ close: () => {} })
})
afterEach(() => {
  opened.splice(0).forEach((wrapper) => wrapper.unmount())
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
  document.body.innerHTML = ''
})

/** 关掉编辑弹窗前要不要问：两个页面用的是同一个表单、各自接的线。 */
async function expectCloseGuarded(path: string, open: string) {
  // 弹窗要等收起动画走完才真正关掉，这里不能用测试库默认的动画替身。
  const wrapper = await openPage(path, { transition: false })
  await click(wrapper, open)
  const confirm = vi.spyOn(ElMessageBox, 'confirm').mockRejectedValueOnce('cancel')
  const close = '.employee-dialog .el-dialog__headerbtn'
  await nameInput(wrapper).setValue('改了一半的名字')
  await click(wrapper, close)
  expect(confirm.mock.calls[0][0]).toBe('还有未保存的修改，确定离开并放弃吗？')
  expect((nameInput(wrapper).element as HTMLInputElement).value).toBe('改了一半的名字')
  confirm.mockResolvedValueOnce('confirm' as never)
  await click(wrapper, close)
  await vi.waitFor(() => expect(wrapper.findComponent(BotForm).exists()).toBe(false), { timeout: 5000 })
  expect(bots.patch).not.toHaveBeenCalled()
}

describe('employee list', () => {
  it('opens an empty form to create, and closes it without reloading on cancel', async () => {
    const wrapper = await openPage('/bots')
    await click(wrapper, '[data-test="create-bot"]')
    expect(wrapper.get('.employee-dialog .el-dialog__title').text()).toBe('新建AI 员工')
    expect(wrapper.findComponent(BotForm).props()).toMatchObject({ mode: 'create', bot: undefined })
    expect((nameInput(wrapper).element as HTMLInputElement).value).toBe('')
    vi.mocked(bots.list).mockClear()
    await click(wrapper, '.employee-dialog .form-footer [data-test="cancel"]')
    expect(wrapper.findComponent(BotForm).exists()).toBe(false)
    expect(bots.list).not.toHaveBeenCalled()
  })

  // 列表行不带提示词、凭证与环境变量：编辑前先取完整对象，否则这几块在表单里整个消失。
  it('edits the full employee record and shows the saved result in the list', async () => {
    const wrapper = await openPage('/bots')
    await click(wrapper, '[data-test="edit-b1"]')
    expect(bots.get).toHaveBeenCalledWith('b1')
    expect(wrapper.get('.employee-dialog .el-dialog__title').text()).toBe('编辑')
    const form = wrapper.findComponent(BotForm)
    expect((form.get('[data-test="system_prompt"] textarea').element as HTMLTextAreaElement).value).toBe('你是销售助手')
    expect(form.find('[data-test="cred-secret"]').exists()).toBe(true)
    vi.mocked(bots.list).mockResolvedValue({ items: [listed({ name: '售后助手', version: 2 })], total: 1, page: 1, per_page: 50 })
    await nameInput(wrapper).setValue('售后助手')
    await click(wrapper, '.employee-dialog [data-test="submit"]')
    expect(bots.patch).toHaveBeenCalledWith('b1', { name: '售后助手' }, 1)
    expect(wrapper.findComponent(BotForm).exists()).toBe(false)
    expect(wrapper.get('[data-test="row-b1"]').text()).toBe('售后助手')
  })

  it('opens a blank create form right after an employee was edited', async () => {
    const wrapper = await openPage('/bots')
    await click(wrapper, '[data-test="edit-b1"]')
    await click(wrapper, '.employee-dialog .form-footer [data-test="cancel"]')
    await click(wrapper, '[data-test="create-bot"]')
    expect(wrapper.findComponent(BotForm).props()).toMatchObject({ mode: 'create', bot: undefined })
  })

  it('does not open the form when the full record cannot be loaded', async () => {
    vi.mocked(bots.get).mockRejectedValueOnce(new ApiError(404, 404, '员工不存在'))
    const wrapper = await openPage('/bots')
    await click(wrapper, '[data-test="edit-b1"]')
    expect(error).toHaveBeenCalledWith('员工不存在')
    expect(wrapper.findComponent(BotForm).exists()).toBe(false)
  })

  it('asks before the dialog is closed with unsaved edits', async () => {
    await expectCloseGuarded('/bots', '[data-test="edit-b1"]')
  })

  it.each([
    ['member', null, true], ['member', 't1', false], ['platform_admin', null, false],
  ] as const)('create button for %s with team %s: disabled=%s', async (role, team_id, disabled) => {
    signIn({ role, team_id })
    const wrapper = await openPage('/bots')
    expect((wrapper.get('[data-test="create-bot"]').element as HTMLButtonElement).disabled).toBe(disabled)
  })

  describe('paging and filters', () => {
    const select = (wrapper: VueWrapper, placeholder: string) =>
      wrapper.findAllComponents({ name: 'ElSelect' }).find((s) => s.props('placeholder') === placeholder)!
    beforeEach(() => {
      vi.mocked(bots.list).mockImplementation(async (q) => ({
        items: [listed({ name: `第 ${String(q.page)} 页的员工` })], total: 120, page: Number(q.page), per_page: Number(q.per_page),
      }))
    })

    it('shows the chosen page and goes back to the first one when the page size changes', async () => {
      const wrapper = await openPage('/bots')
      await wrapper.findAll('.el-pager li').find((li) => li.text() === '2')!.trigger('click')
      await flushPromises()
      expect(lastQuery()).toMatchObject({ page: 2, per_page: 50 })
      expect(wrapper.get('[data-test="row-b1"]').text()).toBe('第 2 页的员工')
      expect(wrapper.get('.el-pager li.is-active').text()).toBe('2')
      const sizes = wrapper.get('.el-pagination__sizes').findComponent({ name: 'ElSelect' })
      sizes.vm.$emit('update:modelValue', 100)
      sizes.vm.$emit('change', 100)
      await flushPromises()
      expect(lastQuery()).toMatchObject({ page: 1, per_page: 100 })
      expect(wrapper.get('[data-test="row-b1"]').text()).toBe('第 1 页的员工')
    })

    it('searches with every filter from the first page, and reset clears them all', async () => {
      const wrapper = await openPage('/bots?page=2')
      expect(lastQuery()).toMatchObject({ page: 2 })
      await wrapper.get('.bots-view form input').setValue('售后')
      select(wrapper, '平台').vm.$emit('update:modelValue', 'feishu')
      select(wrapper, '状态').vm.$emit('update:modelValue', false)
      select(wrapper, '模型').vm.$emit('update:modelValue', 'demo/model')
      await flushPromises()
      await button(wrapper, '搜索').trigger('click')
      await flushPromises()
      expect(lastQuery()).toMatchObject({ page: 1, keyword: '售后', platform: 'feishu', enabled: false, model: 'demo/model' })
      await wrapper.findAll('.el-pager li').find((li) => li.text() === '3')!.trigger('click')
      await flushPromises()
      await button(wrapper, '重置').trigger('click')
      await flushPromises()
      expect(lastQuery()).toEqual({ page: 1, per_page: 50, scope: 'mine', keyword: '', platform: null, enabled: null, runtime_node_id: null, provider: null, model: null })
      expect((wrapper.get('.bots-view form input').element as HTMLInputElement).value).toBe('')
    })

    it('switches the scope at once and searches on Enter, both from the first page', async () => {
      const wrapper = await openPage('/bots?page=2')
      await wrapper.get('[data-test="scope-all"] input').setValue()
      await flushPromises()
      expect(lastQuery()).toMatchObject({ page: 1, scope: 'all' })
      const keyword = wrapper.get('.bots-view form input')
      await keyword.setValue('售后')
      await keyword.trigger('keyup', { key: 'Enter' })
      await flushPromises()
      expect(lastQuery()).toMatchObject({ page: 1, scope: 'all', keyword: '售后' })
    })

    // 手机上筛选区是收起的，按钮上的数字是唯一能看出「列表被筛过」的地方；归属范围另有单选框，不计入。
    it('counts the filters in use on a phone and folds the panel after searching', async () => {
      vi.stubGlobal('matchMedia', () => ({ matches: true, addEventListener: () => {}, removeEventListener: () => {} }))
      const wrapper = await openPage('/bots')
      const toggle = wrapper.get('[data-test="filter-toggle"]')
      expect(toggle.text()).toBe('筛选')
      await toggle.trigger('click')
      select(wrapper, '平台').vm.$emit('update:modelValue', 'feishu')
      select(wrapper, '状态').vm.$emit('update:modelValue', false)
      await flushPromises()
      expect(toggle.text()).toBe('筛选（已用 2 项）')
      expect(toggle.attributes('aria-expanded')).toBe('true')
      await button(wrapper, '搜索').trigger('click')
      await flushPromises()
      expect(toggle.attributes('aria-expanded')).toBe('false')
    })
  })

  // 开关显示的是后端的真值：失败后重新取一次，不能停在点之前的样子。
  it('reloads the list when switching an employee on fails', async () => {
    vi.mocked(bots.list).mockResolvedValueOnce({ items: [listed({ enabled: false })], total: 1, page: 1, per_page: 50 })
    vi.mocked(bots.toggle).mockRejectedValueOnce(new ApiError(409, 409, '状态已被别人改过'))
    const wrapper = await openPage('/bots')
    expect(wrapper.get('[data-test="toggle-b1"]').classes()).not.toContain('is-checked')
    await click(wrapper, '[data-test="toggle-b1"]')
    expect(error).toHaveBeenCalledWith('状态已被别人改过')
    expect(wrapper.get('[data-test="toggle-b1"]').classes()).toContain('is-checked')
  })
})

describe('employee detail', () => {
  const tabs = (wrapper: VueWrapper) => wrapper.findAll('.employee-tabs > .el-tabs__header .el-tabs__item').map((tab) => tab.text())
  const COMMON = ['概览', '技能与记忆', '协作与授权', '运行配置']

  it('shows the Feishu tabs to someone who can edit, and each one loads this employee', async () => {
    vi.mocked(bots.get).mockResolvedValue(full({ platform: 'feishu', group_observe: 'shadow' }))
    vi.mocked(feishuApps.overview).mockRejectedValue(new Error('应用信息暂时取不到'))
    vi.mocked(botApiAccess.get).mockResolvedValue({ enabled: true, aliases: [{ id: 'a1', alias: 'daily-report', chat_id: 'oc_1', created_by: 'U', created_at: '2026-09-10T00:00:00Z' }] })
    vi.mocked(groupObserve.decisions).mockRejectedValue(new Error('旁听记录暂时取不到'))
    vi.mocked(collaboration.get).mockRejectedValue(new Error('协作设置暂时取不到'))
    vi.mocked(humanCollaboration.list).mockResolvedValue([])
    const wrapper = await openPage('/bots/b1')
    expect(tabs(wrapper)).toEqual([...COMMON, '飞书应用', '群聊旁听', '协作伙伴', 'API 驱动'])
    await click(wrapper, '#tab-feishu-app')
    expect(feishuApps.overview).toHaveBeenCalledWith('b1')
    expect(wrapper.get('#pane-feishu-app').text()).toContain('应用信息暂时取不到')
    await click(wrapper, '#tab-group-observe')
    expect(groupObserve.decisions).toHaveBeenCalledWith('b1', expect.anything())
    expect(wrapper.get('#pane-group-observe').text()).toContain('旁听记录暂时取不到')
    await click(wrapper, '#tab-api-access')
    expect(botApiAccess.get).toHaveBeenCalledWith('b1', expect.anything())
    expect(wrapper.get('#pane-api-access').text()).toContain('daily-report')
    await click(wrapper, '#tab-collaboration')
    expect(collaboration.get).toHaveBeenCalledWith('b1', expect.anything())
    expect(humanCollaboration.list).toHaveBeenCalledWith('b1', expect.anything())
    expect(wrapper.get('#pane-collaboration').text()).not.toContain('协作伙伴目前仅支持飞书 AI 员工。')
  })

  it.each([
    ['group observing is off', { platform: 'feishu', group_observe: 'off' }, ['飞书应用', '协作伙伴', 'API 驱动']],
    ['the viewer cannot edit', { platform: 'feishu', group_observe: 'on', permissions: { ...permissions, can_edit: false } }, ['协作伙伴']],
    ['it is a WeCom employee', { platform: 'wecom', group_observe: 'on' }, ['协作伙伴']],
  ] as [string, Partial<BotOut>, string[]][])('leaves out the tabs that do not apply when %s', async (_case, over, rest) => {
    vi.mocked(bots.get).mockResolvedValue(full(over))
    const wrapper = await openPage('/bots/b1')
    expect(tabs(wrapper)).toEqual([...COMMON, ...rest])
  })

  // 保存后版本号也要换成新的，否则接着再改一次就报版本冲突。
  it('shows the saved values, closes the form and saves again on top of the new version', async () => {
    const wrapper = await openPage('/bots/b1')
    await click(wrapper, '[data-test="edit-bot"]')
    await nameInput(wrapper).setValue('售后助手')
    await click(wrapper, '.employee-dialog [data-test="submit"]')
    expect(wrapper.get('.page-header h2').text()).toBe('售后助手')
    expect(wrapper.findComponent(BotForm).exists()).toBe(false)
    await click(wrapper, '[data-test="edit-bot"]')
    await nameInput(wrapper).setValue('退货助手')
    await click(wrapper, '.employee-dialog [data-test="submit"]')
    expect(vi.mocked(bots.patch).mock.calls).toEqual([['b1', { name: '售后助手' }, 1], ['b1', { name: '退货助手' }, 2]])
    expect(bots.get).toHaveBeenCalledTimes(1)
  })

  it('asks before the dialog is closed with unsaved edits', async () => {
    await expectCloseGuarded('/bots/b1', '[data-test="edit-bot"]')
  })

  // 表单开着时按浏览器后退，和点关闭是一回事。
  it('stays on the page when leaving it with unsaved edits is declined', async () => {
    const confirm = vi.spyOn(ElMessageBox, 'confirm').mockRejectedValueOnce('cancel')
    const wrapper = await openPage('/bots/b1')
    await click(wrapper, '[data-test="edit-bot"]')
    await nameInput(wrapper).setValue('改了一半的名字')
    await router.push('/bots')
    expect(confirm).toHaveBeenCalledTimes(1)
    expect(router.currentRoute.value.path).toBe('/bots/b1')
    expect((nameInput(wrapper).element as HTMLInputElement).value).toBe('改了一半的名字')
  })

  it('closes an untouched form on cancel', async () => {
    const wrapper = await openPage('/bots/b1')
    await click(wrapper, '[data-test="edit-bot"]')
    await click(wrapper, '.employee-dialog .form-footer [data-test="cancel"]')
    expect(wrapper.findComponent(BotForm).exists()).toBe(false)
  })

  it('reloads the employee when switching it on fails', async () => {
    vi.mocked(bots.get).mockResolvedValueOnce(full({ enabled: false })).mockResolvedValueOnce(full({ enabled: true }))
    vi.mocked(bots.toggle).mockRejectedValueOnce(new ApiError(409, 409, '状态已被别人改过'))
    const wrapper = await openPage('/bots/b1')
    expect(wrapper.get('[data-test="toggle-bot"]').classes()).not.toContain('is-checked')
    await click(wrapper, '[data-test="toggle-bot"]')
    expect(error).toHaveBeenCalledWith('状态已被别人改过')
    expect(wrapper.get('[data-test="toggle-bot"]').classes()).toContain('is-checked')
  })

  it('explains a failed load and shows the employee after retrying', async () => {
    vi.mocked(bots.get).mockRejectedValueOnce(new ApiError(404, 404, '员工不存在'))
    const wrapper = await openPage('/bots/b1')
    expect(error).toHaveBeenCalledWith('员工不存在')
    expect(wrapper.get('.cm-state').text()).toContain('员工不存在')
    expect(wrapper.find('.page-header').exists()).toBe(false)
    // 加载遮罩要收掉，否则盖住「重新加载」点不到。
    await vi.waitFor(() => expect(wrapper.find('.el-loading-mask').exists()).toBe(false), { timeout: 5000 })
    await button(wrapper, '重新加载').trigger('click')
    await flushPromises()
    expect(wrapper.get('.page-header h2').text()).toBe('销售助手')
    expect(wrapper.get('.cm-state').text()).toBe('')
  })

  // 在文件抽屉里把目录修好了：关上抽屉，「任务不会被认领」的提示就该消失。
  it('refreshes the workspace warning after the file drawer is closed', async () => {
    vi.mocked(workspace.get).mockResolvedValue({ directory: '/home/ai/sales_bot', state: 'ready', branch: 'main' } as never)
    vi.mocked(workspace.list).mockResolvedValue({ entries: [] })
    vi.mocked(bots.get).mockResolvedValueOnce(full({ workspace_state: 'failed', workspace_error: '目录里有两份规则文件' })).mockResolvedValueOnce(full())
    const wrapper = await openPage('/bots/b1')
    expect(wrapper.get('[data-test="workspace-blocked"]').text()).toContain('目录里有两份规则文件')
    await wrapper.get('[data-test="workspace-blocked"] button').trigger('click')
    await flushPromises()
    const drawer = wrapper.findComponent(WorkspaceDrawer)
    expect(drawer.props('visible')).toBe(true)
    expect(bots.get).toHaveBeenCalledTimes(1)
    document.querySelector<HTMLButtonElement>('.workspace-drawer .el-drawer__close-btn')!.click()
    await flushPromises()
    expect(wrapper.findComponent(WorkspaceDrawer).exists()).toBe(false)
    expect(wrapper.find('[data-test="workspace-blocked"]').exists()).toBe(false)
  })
})
