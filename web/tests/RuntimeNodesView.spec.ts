import { DOMWrapper, flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import ElementPlus, { ElMessageBox } from 'element-plus'
import { createPinia, setActivePinia } from 'pinia'
import { beforeEach, expect, it, vi } from 'vitest'
import { i18n } from '@/i18n'
import { useAuthStore } from '@/stores/auth'
import RuntimeNodesView from '@/views/RuntimeNodesView.vue'
import { runtimeNodes } from '@/api/runtimeNodes'

it('submits a changed project root and explains acknowledgement', async () => {
  const wrapper = mountPage('platform_admin'); await flushPromises()
  await clickMenu(wrapper, 'edit-runtime')
  expect(wrapper.find('[data-test="runtime-root"]').exists()).toBe(true)
  const vm = wrapper.vm as unknown as { editForm: { workspace_root: string }; saveEdit: () => Promise<void> }
  vm.editForm.workspace_root = '/home/ai/new'
  await vm.saveEdit()
  expect(runtimeNodes.patch).toHaveBeenLastCalledWith('node1', { workspace_root: '/home/ai/new' })
  wrapper.unmount()
})
vi.mock('@/api/runtimeNodes', () => ({ runtimeNodes: {
  // 每次返回新对象：页面把刷新结果合并进已有行对象，共用一个对象会让前一个用例的数据漏进后一个。
  list: vi.fn(async () => [{ id: 'node1', name: 'AI Server', hostname: 'host1', username: 'ai', platform: 'linux', architecture: 'arm64', environment: 'host', workspace_root: '/work', online: true, is_active: true, draining: false,
    team_id: null, team_name: null, visibility: 'all', owner_id: null, owner_name: null, can_manage: true, root_edit_supported: true, capabilities: { claude: { installed: true, version: '2.1.310 (Claude Code)', login: 'ready', account: 'ops@example.com' }, codex: { installed: true, version: 'codex-cli 0.164.0', login: 'required' }, opencode: { installed: true, version: '1.19.5', login: 'ready', account: 'opencode-go' } }, backends: [] }]),
  refreshLogin: vi.fn(), links: vi.fn().mockResolvedValue([]), createLink: vi.fn().mockResolvedValue({ id: 'link1', command: 'curl -fsSL https://example.test/install | sh', expires_at: '2026-09-14T00:00:00Z' }), patch: vi.fn(), remove: vi.fn(), revokeLink: vi.fn(),
  evacuate: vi.fn().mockResolvedValue({ node: { id: 'node1', name: 'AI Server' }, provider: null, dry_run: true, cross_backend: false, items: [], counts: {}, cross_only: 0, assistants: 0, left_behind: { sessions: 0, background_runs: 0 } }),
} }))
vi.mock('@/api/admin', () => ({ relays: { probe: vi.fn() }, teams: { list: vi.fn().mockResolvedValue([{ id: 'team1', slug: 'dev', name_zh: '研发', name_ja: null, name_en: null }]) }, catalog: { list: vi.fn().mockResolvedValue([]) } }))
vi.mock('@/api/modelProviders', () => ({ modelProviders: { list: vi.fn().mockResolvedValue([{ id: 'p1', slug: 'deepseek', display_name: 'DeepSeek', endpoints: { anthropic: 'https://api.deepseek.com/anthropic' }, models: [{ id: 'deepseek-chat', display_name: 'DeepSeek Chat', supports_xhigh: false, supports_max: false }], api_key_masked: 'sk••••xx', has_api_key: true, extra_headers: {}, has_extra_headers: false, is_active: true, version: 1, created_at: '', updated_at: '' }]) }, providerBindings: { list: vi.fn(), create: vi.fn(), update: vi.fn(), remove: vi.fn(), setSubscriptionModels: vi.fn() } }))
type EditVm = { editForm: { name: string; team_id: string | null }; editDialog: boolean; saveEdit: () => Promise<void> }
beforeEach(() => { setActivePinia(createPinia()); vi.clearAllMocks() })
/** 操作都在「更多」菜单里，菜单挂在 body 上：点开第一行的菜单，再到 body 里找菜单项；没有该项时返回 null。 */
async function menuItem(wrapper: VueWrapper, test: string) {
  await wrapper.get('[data-test="runtime-more"]').trigger('click'); await flushPromises()
  const el = document.body.querySelector(`[data-test="${test}"]`)
  return el ? new DOMWrapper(el) : null
}
async function clickMenu(wrapper: VueWrapper, test: string) {
  const item = await menuItem(wrapper, test)
  if (!item) throw new Error(`menu item ${test} not found`)
  await item.trigger('click'); await flushPromises()
}
function mountPage(role: string) {
  useAuthStore().user = { id: 'me', login_name: 'test', display_name: 'Test', role, locale: 'zh', email: null, avatar_url: null, source: 'sync', team_id: null }
  return mount(RuntimeNodesView, { global: { plugins: [ElementPlus, i18n] } })
}
it('rechecks only the failed or signed-out client and immediately reloads the row', async () => {
  const [node] = await runtimeNodes.list()
  const capabilities = {
    claude: { installed: true, login: 'ready', login_refresh_v1: true },
    codex: { installed: true, login: 'required', login_refresh_v1: true },
    antigravity: { installed: true, login: 'ready', login_refresh_v1: true },
  }
  const backends = [{ model_provider: 'claude', health_status: 'auth_fail', effective_models: [] }]
  vi.mocked(runtimeNodes.list).mockResolvedValueOnce([{ ...node, capabilities, backends }] as never)
  const wrapper = mountPage('platform_admin'); await flushPromises()
  const buttons = wrapper.findAll('[data-test="refresh-login"]')
  expect(buttons).toHaveLength(2)
  const button = buttons.find(b => b.element.parentElement?.textContent?.includes('登录失效'))!
  await button.trigger('click')
  await flushPromises()
  expect(runtimeNodes.refreshLogin).toHaveBeenCalledWith('node1', 'claude')
  expect(wrapper.find('[data-test="refresh-login"]').exists()).toBe(false)
  wrapper.unmount()
})
it('shows one runtime with separate Claude/Codex login states', async () => {
  const [node] = await vi.mocked(runtimeNodes.list)()
  vi.mocked(runtimeNodes.list).mockResolvedValueOnce([{ ...node, can_manage: false }] as never)
  const wrapper = mountPage('member'); await flushPromises()
  expect(wrapper.text()).toContain('AI Server')
  expect(wrapper.text()).toContain('Claude Code')
  expect(wrapper.text()).toContain('Codex / GPT')
  // 四个运行时各占一列，顺序固定；额度并在各自的列里，不再单独成列。
  const heads = wrapper.findAll('th').map(th => th.text())
  expect(heads.filter(h => ['Claude Code', 'Antigravity', 'Codex / GPT', 'OpenCode'].includes(h))).toEqual(['Claude Code', 'Antigravity', 'Codex / GPT', 'OpenCode'])
  expect(heads.some(h => h.includes('额度'))).toBe(false)
  // 已登录直接显示账号，没登录的显示状态。
  expect(wrapper.text()).toContain('opencode-go')
  expect(wrapper.text()).toContain('待登录')
  expect(wrapper.text()).toContain('ops@example.com')
  // 版本号收进展开行，只留数字。
  expect(wrapper.text()).not.toContain('2.1.310')
  for (const icon of wrapper.findAll('.el-table__expand-icon')) await icon.trigger('click')
  await flushPromises()
  const versions = wrapper.get('[data-test="runtime-cli-versions"]').text()
  expect(versions).toContain('Claude Code 2.1.310')
  expect(versions).toContain('Codex / GPT 0.164.0')
  expect(versions).not.toContain('(Claude Code)')
  expect(versions).not.toContain('codex-cli')
  // 人人都能把自己的电脑注册为运行时；别人的节点不能编辑、删除。
  expect(wrapper.find('[data-test="install-runtime"]').exists()).toBe(true)
  expect(wrapper.find('[data-test="runtime-more"]').exists()).toBe(false)
  wrapper.unmount()
})
it('shows the daemon version with its build revision in full', async () => {
  const [node] = await vi.mocked(runtimeNodes.list)()
  vi.mocked(runtimeNodes.list).mockResolvedValueOnce([{ ...node, version: '0.2.0+0123456789ab-dirty' }] as never)
  const wrapper = mountPage('platform_admin'); await flushPromises()
  for (const icon of wrapper.findAll('.el-table__expand-icon')) await icon.trigger('click')
  await flushPromises()
  // 提交号是版本的一部分：不像 CLI 版本那样只留数字。
  expect(wrapper.text()).toContain('Daemon 版本: 0.2.0+0123456789ab-dirty')
  wrapper.unmount()
})
it('edits a runtime name and rejects a blank name', async () => {
  const wrapper = mountPage('platform_admin'); await flushPromises()
  await clickMenu(wrapper, 'edit-runtime')
  const vm = wrapper.vm as unknown as EditVm
  expect(vm.editForm.name).toBe('AI Server')
  vm.editForm.name = '   '
  await vm.saveEdit()
  expect(runtimeNodes.patch).not.toHaveBeenCalled()
  vm.editForm.name = '  研发 Mac  '
  await vm.saveEdit()
  expect(runtimeNodes.patch).toHaveBeenCalledWith('node1', { name: '研发 Mac' })
  expect(vm.editDialog).toBe(false)
  wrapper.unmount()
})
// 团队决定谁能把 AI 员工建到这台机器上：只提交真正改动的字段，清空即改回公共池。
it('moves a runtime between a team and the shared pool', async () => {
  const wrapper = mountPage('platform_admin'); await flushPromises()
  await clickMenu(wrapper, 'edit-runtime')
  const vm = wrapper.vm as unknown as EditVm
  expect(vm.editForm.team_id).toBe(null)
  await vm.saveEdit()  // 什么都没改：不发请求，直接关闭。
  expect(runtimeNodes.patch).not.toHaveBeenCalled()
  expect(vm.editDialog).toBe(false)
  vm.editForm.team_id = 'team1'
  await vm.saveEdit(); await flushPromises()
  expect(runtimeNodes.patch).toHaveBeenCalledWith('node1', { team_id: 'team1' })
  vi.mocked(runtimeNodes.list).mockResolvedValueOnce([{ id: 'node1', name: 'AI Server', team_id: 'team1', team_name: '研发', visibility: 'all', can_manage: true, capabilities: {}, backends: [] }] as never)
  await (wrapper.vm as unknown as { refresh: (silent?: boolean) => Promise<void> }).refresh(); await flushPromises()
  await clickMenu(wrapper, 'edit-runtime')
  expect(vm.editForm.team_id).toBe('team1')
  vm.editForm.team_id = ''  // el-select 清空
  await vm.saveEdit()
  expect(runtimeNodes.patch).toHaveBeenLastCalledWith('node1', { team_id: null })
  wrapper.unmount()
})
it('keeps the entered name when saving fails', async () => {
  vi.mocked(runtimeNodes.patch).mockRejectedValueOnce(new Error('保存失败'))
  const wrapper = mountPage('platform_admin'); await flushPromises()
  await clickMenu(wrapper, 'edit-runtime')
  const vm = wrapper.vm as unknown as EditVm
  vm.editForm.name = '研发 Mac'
  await vm.saveEdit()
  expect(vm.editDialog).toBe(true)
  expect(vm.editForm.name).toBe('研发 Mac')
  wrapper.unmount()
})
// 删除不可恢复，且会让主机上的 Daemon 失效：绑定中的员工先拦下来，其余必须确认。
it('blocks deleting a runtime that still has bots and confirms otherwise', async () => {
  const confirm = vi.spyOn(ElMessageBox, 'confirm').mockRejectedValueOnce('cancel')
  const backend = { id: 'relay1', model_provider: 'claude', bot_count: 2, effective_models: [], health_status: 'healthy' }
  const busy = { id: 'node1', name: 'AI Server', team_id: null, team_name: null, visibility: 'all', can_manage: true, online: true, is_active: true, draining: false, capabilities: {}, backends: [backend] }
  vi.mocked(runtimeNodes.list).mockResolvedValueOnce([busy] as never)
  const wrapper = mountPage('platform_admin'); await flushPromises()
  await clickMenu(wrapper, 'delete-runtime')
  expect(confirm).not.toHaveBeenCalled()
  expect(runtimeNodes.remove).not.toHaveBeenCalled()
  vi.mocked(runtimeNodes.list).mockResolvedValueOnce([{ ...busy, backends: [{ ...backend, bot_count: 0 }] }] as never)
  await (wrapper.vm as unknown as { refresh: (silent?: boolean) => Promise<void> }).refresh(); await flushPromises()
  await clickMenu(wrapper, 'delete-runtime')
  expect(String(confirm.mock.calls[0][0])).toContain('「AI Server」')
  expect(runtimeNodes.remove).not.toHaveBeenCalled()
  confirm.mockResolvedValueOnce('confirm' as never)
  await clickMenu(wrapper, 'delete-runtime')
  expect(runtimeNodes.remove).toHaveBeenCalledWith('node1')
  confirm.mockRestore()
  wrapper.unmount()
})
it('requires the project root before creating a one-time install command', async () => {
  const wrapper = mountPage('platform_admin'); await flushPromises()
  await wrapper.get('[data-test="install-runtime"]').trigger('click'); await flushPromises()
  const vm = wrapper.vm as unknown as { form: { workspace_root: string }; create: () => Promise<void>; generated: { command: string } | null }
  expect(vm.form.workspace_root).toBe('/home/ai')
  vm.form.workspace_root = ''
  await vm.create()
  expect(runtimeNodes.createLink).not.toHaveBeenCalled()
  vm.form.workspace_root = '/home/ai/projects'
  await vm.create(); await flushPromises()
  expect(runtimeNodes.createLink).toHaveBeenCalledWith(expect.objectContaining({ workspace_root: '/home/ai/projects' }))
  expect(vm.generated?.command).toContain('curl -fsSL')
  expect(runtimeNodes.createLink).toHaveBeenCalledWith(expect.objectContaining({ options: expect.objectContaining({ max_concurrent: 10, git_hosts: ['github.com'] }) }))
  expect(wrapper.text()).not.toContain('有效小时数')
  expect(wrapper.find('[id=tab-links]').exists()).toBe(false)
  wrapper.unmount()
})
// 文案里的 | 会被 vue-i18n 当成复数分隔符，提示曾只剩「sh 换成」。
it('renders the full --replace hint in every locale', async () => {
  const wrapper = mountPage('platform_admin'); await flushPromises()
  await wrapper.get('[data-test="install-runtime"]').trigger('click'); await flushPromises()
  await (wrapper.vm as unknown as { create: () => Promise<void> }).create(); await flushPromises()
  const hint = () => wrapper.get('[data-test="runtime-replace-hint"]')
  expect(hint().text()).toBe('目标机器已装过 Runtime 时，把命令末尾的 | sh 换成 | sh -s -- --replace：先停止原 Runtime 并整体备份原安装目录，再用本链接重装。')
  expect(hint().findAll('code').map((c) => c.text())).toEqual(['| sh', '| sh -s -- --replace'])
  try {
    for (const [locale, text] of [['en', 'replace the trailing | sh with | sh -s -- --replace: the existing'], ['ja', '末尾の | sh を | sh -s -- --replace に変えてください。']] as const) {
      i18n.global.locale.value = locale; await flushPromises()
      expect(hint().text()).toContain(text)
    }
  } finally {
    i18n.global.locale.value = 'zh'
  }
  wrapper.unmount()
})
it('keeps literal pipes out of every translation message', () => {
  const pipes: string[] = []
  const walk = (node: unknown, path: string) => {
    if (typeof node === 'string') { if (node.includes('|')) pipes.push(path) } else if (node && typeof node === 'object') for (const [k, v] of Object.entries(node)) walk(v, path ? `${path}.${k}` : k)
  }
  walk(i18n.global.messages.value, '')
  expect(pipes).toEqual([])
})
// 停用会级联停掉该节点全部运行时并取消进行中的调用，误触一次代价很大。
it('asks before disabling or draining a runtime and explains the impact', async () => {
  const confirm = vi.spyOn(ElMessageBox, 'confirm').mockRejectedValueOnce('cancel')
  const wrapper = mountPage('platform_admin'); await flushPromises()
  await clickMenu(wrapper, 'toggle-runtime')
  expect(confirm).toHaveBeenCalledTimes(1)
  const name = (wrapper.vm as unknown as { nodes: { name: string }[] }).nodes[0].name
  expect(String(confirm.mock.calls[0][0])).toContain(`「${name}」`)
  expect(String(confirm.mock.calls[0][0])).toContain('取消')
  expect(runtimeNodes.patch).not.toHaveBeenCalled()
  confirm.mockResolvedValueOnce('confirm' as never)
  await clickMenu(wrapper, 'toggle-runtime')
  expect(runtimeNodes.patch).toHaveBeenCalledWith('node1', { is_active: false })
  confirm.mockRejectedValueOnce('cancel')
  await clickMenu(wrapper, 'drain-runtime')
  expect(runtimeNodes.patch).toHaveBeenCalledTimes(1)
  confirm.mockResolvedValueOnce('confirm' as never)
  await clickMenu(wrapper, 'drain-runtime')
  expect(runtimeNodes.patch).toHaveBeenLastCalledWith('node1', { draining: true })
  expect(confirm).toHaveBeenCalledTimes(4)
  confirm.mockRestore()
  wrapper.unmount()
})
it('re-enables and resumes a runtime without asking', async () => {
  const confirm = vi.spyOn(ElMessageBox, 'confirm').mockResolvedValue('confirm' as never)
  const stopped = { id: 'node1', name: 'AI Server', hostname: 'host1', username: 'ai', platform: 'linux', architecture: 'arm64', environment: 'host', workspace_root: '/work', online: true, is_active: false, draining: true, visibility: 'all', can_manage: true,
    capabilities: { claude: { installed: true, version: 'v1', login: 'ready' }, codex: { installed: true, version: 'v2', login: 'required' } }, backends: [] }
  vi.mocked(runtimeNodes.list).mockResolvedValueOnce([stopped] as never).mockResolvedValueOnce([stopped] as never)
  const wrapper = mountPage('platform_admin'); await flushPromises()
  await clickMenu(wrapper, 'toggle-runtime')
  expect(runtimeNodes.patch).toHaveBeenCalledWith('node1', { is_active: true })
  await clickMenu(wrapper, 'drain-runtime')
  expect(runtimeNodes.patch).toHaveBeenLastCalledWith('node1', { draining: false })
  expect(confirm).not.toHaveBeenCalled()
  confirm.mockRestore()
  wrapper.unmount()
})
it('shows node concurrency only when the daemon reports it', async () => {
  const base = { hostname: 'host1', username: 'ai', platform: 'linux', architecture: 'arm64', environment: 'host', workspace_root: '/work', online: true, is_active: true, draining: false, visibility: 'all', can_manage: true, capabilities: {}, backends: [] }
  vi.mocked(runtimeNodes.list).mockResolvedValueOnce([
    { ...base, id: 'n1', name: 'busy', max_concurrent: 10, active_calls: 3 },
    { ...base, id: 'n2', name: 'quiet', max_concurrent: null, active_calls: null },
  ] as never)
  const wrapper = mountPage('member'); await flushPromises()
  const cells = wrapper.findAll('[data-test="runtime-concurrency"]')
  expect(cells).toHaveLength(1)
  expect(cells[0].text()).toBe('并发 3 / 10')
  wrapper.unmount()
})
it('lists nodes by name in natural order', async () => {
  const base = { hostname: 'host1', username: 'ai', platform: 'linux', architecture: 'arm64', environment: 'host', workspace_root: '/work', online: true, is_active: true, draining: false, visibility: 'all', can_manage: true, capabilities: {}, backends: [] }
  vi.mocked(runtimeNodes.list).mockResolvedValueOnce([
    { ...base, id: 'n1', name: 'runtime-10' },
    { ...base, id: 'n2', name: 'Mac mini' },
    { ...base, id: 'n3', name: 'runtime-2' },
  ] as never)
  const wrapper = mountPage('member'); await flushPromises()
  const names = wrapper.findAll('.el-table__body tr.el-table__row').map(row => row.text())
  expect(names.map(text => ['Mac mini', 'runtime-2', 'runtime-10'].find(name => text.includes(name)))).toEqual(['Mac mini', 'runtime-2', 'runtime-10'])
  wrapper.unmount()
})
it('moves assistant-pool runtimes to their own tab before the model catalog', async () => {
  const base = { hostname: 'host1', username: 'ai', platform: 'linux', architecture: 'arm64', environment: 'host', workspace_root: '/work', online: true, is_active: true, draining: false, visibility: 'all', can_manage: true, capabilities: {} }
  vi.mocked(runtimeNodes.list).mockResolvedValueOnce([
    { ...base, id: 'n1', name: 'runtime-1', backends: [{ id: 'r1', model_provider: 'claude', assistant_pool: false, bot_count: 0 }] },
    { ...base, id: 'n2', name: 'helper-1', backends: [{ id: 'r2', model_provider: 'codex', assistant_pool: false, bot_count: 0 }, { id: 'r3', model_provider: 'claude', assistant_pool: true, bot_count: 0 }] },
  ] as never)
  const wrapper = mountPage('member'); await flushPromises()
  const tabs = wrapper.findAll('.el-tabs__item').map(item => item.text())
  expect(tabs.indexOf('个人助理运行时')).toBe(tabs.indexOf('模型目录') - 1)
  const rows = () => wrapper.findAll('.el-table__body tr.el-table__row').map(row => row.text())
  expect(rows().some(text => text.includes('runtime-1'))).toBe(true)
  expect(rows().some(text => text.includes('helper-1'))).toBe(false)
  expect(wrapper.find('[data-test="assistant-runtime-intro"]').exists()).toBe(false)
  ;(wrapper.vm as unknown as { tab: string }).tab = 'assistants'; await flushPromises()
  expect(rows().some(text => text.includes('helper-1'))).toBe(true)
  expect(rows().some(text => text.includes('runtime-1'))).toBe(false)
  expect(wrapper.find('[data-test="assistant-runtime-intro"]').exists()).toBe(true)
  wrapper.unmount()
})
// 内网自签 / 私有 CA 的 HTTPS 地址需要随安装链接下发 CA 证书；留空不传，填了要即时校验格式与大小。
it('validates the optional private CA certificate and only sends it when filled', async () => {
  const wrapper = mountPage('platform_admin'); await flushPromises()
  await wrapper.get('[data-test="install-runtime"]').trigger('click'); await flushPromises()
  expect(wrapper.find('[data-test="runtime-ca-pem"]').exists()).toBe(true)
  const vm = wrapper.vm as unknown as { form: { workspace_root: string; options: { ca_pem: string } }; caPemError: string; create: () => Promise<void>; generated: unknown }
  vm.form.workspace_root = '/home/ai/projects'
  await vm.create(); await flushPromises()
  expect(vi.mocked(runtimeNodes.createLink).mock.calls[0][0].options).not.toHaveProperty('ca_pem')
  vm.form.options.ca_pem = 'not a certificate'
  expect(vm.caPemError).toBe(i18n.global.t('runtimeNodes.caPemInvalid'))
  await vm.create()
  expect(runtimeNodes.createLink).toHaveBeenCalledTimes(1)
  vm.form.options.ca_pem = `-----BEGIN CERTIFICATE-----\n${'A'.repeat(65 * 1024)}\n-----END CERTIFICATE-----`
  expect(vm.caPemError).toBe(i18n.global.t('runtimeNodes.caPemTooLarge'))
  const pem = '-----BEGIN CERTIFICATE-----\nMIIBszCCAVmgAwIBAgIUQ\n-----END CERTIFICATE-----\n'
  vm.form.options.ca_pem = pem
  expect(vm.caPemError).toBe('')
  await vm.create(); await flushPromises()
  expect(vi.mocked(runtimeNodes.createLink).mock.calls[1][0].options).toMatchObject({ ca_pem: pem.trim(), max_concurrent: 10 })
  wrapper.unmount()
})
// 节点白名单只能在节点 config.json 修改；管理台只读展示，方便解释「Git 来源不在白名单内」。
it('shows the reported Git host allowlist and flags entries that are not host names', async () => {
  const base = { hostname: 'host1', username: 'ai', platform: 'linux', architecture: 'arm64', environment: 'host', workspace_root: '/work', online: true, is_active: true, draining: false, visibility: 'all', can_manage: true, capabilities: {}, backends: [] }
  vi.mocked(runtimeNodes.list).mockResolvedValueOnce([
    { ...base, id: 'n1', name: 'a-reported', git_hosts: ['github.com', 'https://git.corp.example/'] },
    { ...base, id: 'n2', name: 'b-legacy', git_hosts: null },
    { ...base, id: 'n3', name: 'c-empty', git_hosts: [] },
  ] as never)
  const wrapper = mountPage('member'); await flushPromises()
  for (const icon of wrapper.findAll('.el-table__expand-icon')) await icon.trigger('click')
  await flushPromises()
  const rows = wrapper.findAll('[data-test="runtime-git-hosts"]')
  expect(rows).toHaveLength(3)
  const tags = rows[0].findAll('.el-tag')
  expect(tags.map(tag => tag.text())).toEqual(['github.com', 'https://git.corp.example/'])
  expect(tags[0].classes()).toContain('el-tag--info')
  expect(tags[1].classes()).toContain('el-tag--danger')
  expect(rows[0].text()).toContain('以下条目不是主机名，不会匹配任何仓库：https://git.corp.example/')
  expect(rows[1].text()).toContain('未上报（节点版本较旧）')
  expect(rows[2].text()).toContain('空（不允许任何 Git 主机）')
  expect(rows[1].text()).not.toContain('不是主机名')
  wrapper.unmount()
})
// 代理同样只能在节点侧改：管理台只读展示来源，两处都没有代理时给风险提示。
it('shows which proxy the CLIs inherit and warns when none is in effect', async () => {
  const base = { hostname: 'host1', username: 'ai', platform: 'linux', architecture: 'arm64', environment: 'host', workspace_root: '/work', online: true, is_active: true, draining: false, visibility: 'all', can_manage: true, capabilities: {}, backends: [] }
  vi.mocked(runtimeNodes.list).mockResolvedValueOnce([
    { ...base, id: 'n1', name: 'a-configured', proxy: { source: 'coreman', url: 'http://127.0.0.1:18080', pending: true } },
    { ...base, id: 'n2', name: 'b-inherited', proxy: { source: 'environment', url: 'http://192.0.2.9:3128', pending: false } },
    { ...base, id: 'n3', name: 'c-direct', proxy: { source: 'none', url: '', pending: false } },
    { ...base, id: 'n4', name: 'd-legacy', proxy: null },
  ] as never)
  const wrapper = mountPage('member'); await flushPromises()
  for (const icon of wrapper.findAll('.el-table__expand-icon')) await icon.trigger('click')
  await flushPromises()
  const rows = wrapper.findAll('[data-test="runtime-proxy"]')
  expect(rows).toHaveLength(4)
  expect(rows[0].findAll('.el-tag').map(tag => tag.text())).toEqual(['CoreMan 配置', 'http://127.0.0.1:18080'])
  expect(rows[0].text()).toContain('重启 Daemon 后生效')
  expect(rows[1].findAll('.el-tag').map(tag => tag.text())).toEqual(['继承自服务环境', 'http://192.0.2.9:3128'])
  expect(rows[1].text()).not.toContain('重启 Daemon 后生效')
  expect(rows[2].findAll('.el-tag')[0].classes()).toContain('el-tag--warning')
  expect(rows[2].text()).toContain('Claude / Codex 直连 AI 服务')
  expect(rows[3].text()).toContain('未上报（节点版本较旧）')
  expect(rows[3].text()).not.toContain('直连 AI 服务')
  wrapper.unmount()
})
// 定时刷新只改变化的字段：不盖加载遮罩，行对象不重建，登录状态原地更新。
it('updates login state in place on the timed refresh without a loading overlay', async () => {
  vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval'] })
  try {
    const wrapper = mountPage('member'); await flushPromises()
    const vm = wrapper.vm as unknown as { nodes: { capabilities: Record<string, { login: string }> }[]; loading: boolean }
    const row = vm.nodes[0]
    const first = (await vi.mocked(runtimeNodes.list).mock.results[0].value) as { capabilities: Record<string, object> }[]
    let release: () => void = () => {}
    vi.mocked(runtimeNodes.list).mockImplementationOnce(() => new Promise((resolve) => {
      release = () => resolve([{ ...first[0], capabilities: { ...first[0].capabilities, codex: { installed: true, version: 'v2', login: 'ready' } } }] as never)
    }))
    vi.advanceTimersByTime(10000)
    expect(vm.loading).toBe(false)
    release(); await flushPromises()
    expect(vm.nodes[0]).toBe(row)
    expect(row.capabilities.codex.login).toBe('ready')
    expect(wrapper.text()).not.toContain('待登录')
    wrapper.unmount()
  } finally { vi.useRealTimers() }
})
// 不展开就能看到额度：缺失窗口明确标注，旧数字标成历史，未登录后端不展示。
it('shows quota bars with reset countdowns only for logged-in backends', async () => {
  const soon = new Date(Date.now() + 133 * 60000 - 5000).toISOString()
  const later = new Date(Date.now() + (3 * 1440 + 5 * 60) * 60000 - 5000).toISOString()
  const backend = (id: string, provider: string, p5: number | null, p7: number | null) => ({ id, model_provider: provider, bot_count: 0, effective_models: [], health_status: 'healthy',
    rate_limit_5h_used_pct: p5, rate_limit_5h_resets_at: soon, rate_limit_7d_used_pct: p7, rate_limit_7d_resets_at: later })
  vi.mocked(runtimeNodes.list).mockResolvedValueOnce([{ id: 'node1', name: 'AI Server', team_id: null, team_name: null, visibility: 'all', can_manage: true, online: true, is_active: true, draining: false,
    capabilities: { claude: { installed: true, version: 'v1', login: 'ready' }, codex: { installed: true, version: 'v2', login: 'required' } },
    backends: [backend('relay1', 'claude', 81, null), backend('relay2', 'codex', 40, 50)] }] as never)
  const wrapper = mountPage('member'); await flushPromises()
  // 一行放下：只显示采到的窗口，读数状态和重置时间在悬停提示里。
  const lines = wrapper.findAll('[data-test="compact-quota"]')
  expect(lines).toHaveLength(1)
  const windows = lines[0].findAll('.window')
  expect(windows.map(w => w.text())).toEqual(['5h81%'])
  expect(windows[0].attributes('aria-label')).toContain('历史')
  expect(windows[0].attributes('aria-label')).toContain('2 小时 13 分钟后重置')
  wrapper.unmount()
})
// 账号被停用时本地凭据还在、auth status 仍报已登录：以推理检查的认证失败为准，旧额度不再展示。
it('shows login invalid and hides stale quota when the inference check fails auth', async () => {
  const later = new Date(Date.now() + 3 * 3600000).toISOString()
  vi.mocked(runtimeNodes.list).mockResolvedValueOnce([{ id: 'node1', name: 'AI Server', team_id: null, team_name: null, visibility: 'all', can_manage: true, online: true, is_active: true, draining: false,
    capabilities: { claude: { installed: true, version: 'v1', login: 'ready', account: 'ops@example.com' } },
    backends: [{ id: 'relay1', model_provider: 'claude', bot_count: 0, effective_models: [], health_status: 'auth_fail', health_detail: 'This organization has been disabled.',
      rate_limit_5h_used_pct: 1, rate_limit_5h_resets_at: later, rate_limit_7d_used_pct: 97, rate_limit_7d_resets_at: later }] }] as never)
  const wrapper = mountPage('member'); await flushPromises()
  expect(wrapper.text()).toContain('登录失效')
  expect(wrapper.text()).not.toContain('已登录')
  // 原因不平铺在表格里，悬停感叹号才出现
  expect(wrapper.text()).not.toContain('has been disabled')
  await wrapper.get('[data-test="auth-fail-mark"]').trigger('mouseenter')
  await new Promise(resolve => setTimeout(resolve, 200)); await flushPromises()
  const panel = document.body.querySelector('[data-test="auth-detail"]')
  expect(panel?.textContent).toContain('has been disabled')
  expect(panel?.textContent).toContain('失效原因')
  expect(wrapper.findAll('[data-test="quota-bar"]')).toHaveLength(0)
  wrapper.unmount()
})

// 普通成员注册时默认公开，可改为私有；不能指定团队，也没有「仅管理员」选项。
it('lets a member install a public or private runtime of their own', async () => {
  const wrapper = mountPage('member'); await flushPromises()
  await wrapper.get('[data-test="install-runtime"]').trigger('click'); await flushPromises()
  const vm = wrapper.vm as unknown as { form: { visibility: string }; visibilityOptions: string[]; create: () => Promise<void> }
  expect(vm.form.visibility).toBe('all')
  expect(vm.visibilityOptions).toEqual(['all', 'private'])
  expect(document.body.textContent).not.toContain('团队')
  vm.form.visibility = 'private'
  await vm.create()
  expect(runtimeNodes.createLink).toHaveBeenCalledWith(expect.objectContaining({ visibility: 'private', team_id: null }))
  wrapper.unmount()
})
it('marks private runtimes and lets the owner switch visibility', async () => {
  const [node] = await vi.mocked(runtimeNodes.list)()
  vi.mocked(runtimeNodes.list).mockResolvedValueOnce([{ ...node, visibility: 'private', owner_name: '小王' }] as never)
  const wrapper = mountPage('member'); await flushPromises()
  expect(wrapper.get('[data-test="runtime-visibility"]').text()).toBe('私有')
  for (const icon of wrapper.findAll('.el-table__expand-icon')) await icon.trigger('click')
  await flushPromises()
  expect(wrapper.text()).toContain('所有者: 小王')
  await clickMenu(wrapper, 'edit-runtime')
  const vm = wrapper.vm as unknown as { editForm: { visibility: string }; saveEdit: () => Promise<void> }
  expect(vm.editForm.visibility).toBe('private')
  vm.editForm.visibility = 'all'
  await vm.saveEdit()
  expect(runtimeNodes.patch).toHaveBeenCalledWith('node1', { visibility: 'all' })
  wrapper.unmount()
})
it('shows seats to platform admins and AI committee, not to leads or members who own a runtime', async () => {
  for (const [role, visible] of [['platform_admin', true], ['ai_committee', true], ['team_lead', false], ['member', false]] as const) {
    const wrapper = mountPage(role); await flushPromises()
    expect(await menuItem(wrapper, 'edit-runtime')).not.toBeNull()
    expect(await menuItem(wrapper, 'runtime-seats') !== null).toBe(visible)
    wrapper.unmount()
  }
})
// 装了 Claude、心跳没声明后台阶段的节点标出待升级；Codex 不标。
it('marks Claude runtimes that cannot keep background tasks as needing an upgrade', async () => {
  const node = (id: string, background: boolean) => ({ id, name: id, team_id: null, team_name: null, visibility: 'all', can_manage: true, online: true, is_active: true, draining: false,
    capabilities: { claude: { installed: true, version: 'v1', login: 'ready', claude_background_sessions_v1: background }, codex: { installed: true, version: 'v2', login: 'ready' } },
    backends: [] })
  vi.mocked(runtimeNodes.list).mockResolvedValueOnce([node('old', false), node('new', true)] as never)
  const wrapper = mountPage('member'); await flushPromises()
  const tags = wrapper.findAll('[data-test="background-upgrade"]')
  expect(tags).toHaveLength(1)
  expect(tags[0].attributes('title')).toBe('待升级：后台任务')
  wrapper.unmount()
})
// 迁出员工与席位管理同一组角色；节点上没有员工时按钮是灰的。
it('lets managers evacuate a runtime that has employees and opens the preview first', async () => {
  const [node] = await vi.mocked(runtimeNodes.list)()
  const busy = { ...node, backends: [{ id: 'relay1', model_provider: 'claude', bot_count: 2, effective_models: [] }] }
  for (const [role, visible] of [['platform_admin', true], ['ai_committee', true], ['team_lead', false], ['member', false]] as const) {
    vi.mocked(runtimeNodes.list).mockResolvedValueOnce([{ ...busy }] as never)
    const wrapper = mountPage(role); await flushPromises()
    expect(await menuItem(wrapper, 'evacuate-runtime') !== null).toBe(visible)
    wrapper.unmount()
  }
  // 没有员工绑在上面：不用迁。
  let wrapper = mountPage('platform_admin'); await flushPromises()
  expect((await menuItem(wrapper, 'evacuate-runtime'))?.attributes('aria-disabled')).toBe('true')
  wrapper.unmount()
  vi.mocked(runtimeNodes.list).mockResolvedValueOnce([{ ...busy }] as never)
  vi.mocked(runtimeNodes.evacuate).mockClear()
  wrapper = mountPage('platform_admin'); await flushPromises()
  await clickMenu(wrapper, 'evacuate-runtime')
  // 点开只是预览（dry_run），不排任何作业。
  expect(runtimeNodes.evacuate).toHaveBeenCalledTimes(1)
  expect(runtimeNodes.evacuate).toHaveBeenLastCalledWith('node1', { provider: null, cross_backend: false }, true)
  wrapper.unmount()
})
// 当前席位被暂停服务：账号前的小绿点变红。
it('turns the account dot red when the current seat is paused', async () => {
  const seats = [{ id: 'default', label: '', account: 'ops@example.com', login: 'ready', active: true, paused: true }]
  vi.mocked(runtimeNodes.list).mockResolvedValueOnce([{ id: 'node1', name: 'AI Server', team_id: null, team_name: null, visibility: 'all', can_manage: true, online: true, is_active: true, draining: false,
    capabilities: { claude: { installed: true, version: 'v1', login: 'ready', account: 'ops@example.com', seat_switch_v1: true, seats } },
    backends: [] }] as never)
  const wrapper = mountPage('member'); await flushPromises()
  const dot = wrapper.get('[data-test="seat-paused-dot"]')
  expect(dot.classes()).toContain('state-paused')
  expect(dot.text()).toBe('ops@example.com')
  expect(dot.attributes('title')).toBe('当前席位已暂停服务')
  wrapper.unmount()
})
it('offers the working directory usage dialog to the AI committee and platform administrators', async () => {
  const lead = mountPage('team_lead'); await flushPromises()
  expect(lead.find('[data-test="workspace-usage"]').exists()).toBe(false)
  lead.unmount()
  const committee = mountPage('ai_committee'); await flushPromises()
  expect(committee.find('[data-test="workspace-usage"]').exists()).toBe(true)
  committee.unmount()
  const admin = mountPage('platform_admin'); await flushPromises()
  expect(admin.find('[data-test="workspace-usage"]').exists()).toBe(true)
  admin.unmount()
})
// 列表接口失败不等于「还没有节点」：不能引导人去重复安装，要说明出错并给重试入口。
it('shows the load error with a retry instead of the empty state when the list fails', async () => {
  vi.mocked(runtimeNodes.list).mockRejectedValueOnce(new Error('服务暂时不可用'))
  const wrapper = mountPage('platform_admin'); await flushPromises()
  expect(wrapper.find('.el-empty').exists()).toBe(false)
  expect(wrapper.text()).not.toContain(i18n.global.t('runtimeNodes.empty'))
  expect(wrapper.find('.el-table').exists()).toBe(false)
  const alert = wrapper.get('.cm-state .el-alert')
  expect(alert.text()).toContain(i18n.global.t('common.loadFailed'))
  expect(alert.text()).toContain('服务暂时不可用')
  await alert.get('button').trigger('click'); await flushPromises()
  expect(runtimeNodes.list).toHaveBeenCalledTimes(2)
  expect(wrapper.find('.cm-state .el-alert').exists()).toBe(false)
  expect(wrapper.text()).toContain('AI Server')
  wrapper.unmount()
})
// 定时刷新失败时旧数据留着，但要标出来；下一次刷新成功后标记消失。
it('keeps the rows and flags the failure when a timed refresh fails, until one succeeds', async () => {
  const wrapper = mountPage('platform_admin'); await flushPromises()
  const vm = wrapper.vm as unknown as { refresh: (silent?: boolean) => Promise<void> }
  vi.mocked(runtimeNodes.list).mockRejectedValueOnce(new Error('Network Error'))
  await vm.refresh(true); await flushPromises()
  expect(wrapper.text()).toContain('AI Server')
  expect(wrapper.get('.cm-state .el-alert').text()).toContain('Network Error')
  await vm.refresh(true); await flushPromises()
  expect(wrapper.find('.cm-state .el-alert').exists()).toBe(false)
  wrapper.unmount()
})
it('第一次列表还没回来就离开，之后不再在后台请求', async () => {
  vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval'] })
  try {
    let arrive: (rows: never[]) => void = () => {}
    vi.mocked(runtimeNodes.list).mockImplementationOnce(() => new Promise(resolve => { arrive = resolve }))
    const wrapper = mountPage('member')
    wrapper.unmount()
    arrive([]); await flushPromises()
    vi.advanceTimersByTime(30_000); await flushPromises()
    expect(runtimeNodes.list).toHaveBeenCalledTimes(1)
  } finally { vi.useRealTimers() }
})
// 纯外部 API 节点（没有登录官方订阅）只要有有效的外部供应商绑定，就照常展示模型、不当作「待登录」灰掉。
it('shows a pure external API runtime as available with its models and bindings', async () => {
  const binding = { id: 'b1', provider_id: 'p1', provider_slug: 'deepseek', provider_display_name: 'DeepSeek', provider_active: true, protocol: 'openai_chat', allowed_models: ['deepseek-chat'], effective_models: ['opencode/ext/deepseek/deepseek-chat'], is_active: true }
  const backend = { id: 'relay1', name: 'n1/opencode', model_provider: 'opencode', health_status: 'unknown', effective_models: ['opencode/ext/deepseek/deepseek-chat'], default_model: 'opencode/ext/deepseek/deepseek-chat', provider_bindings: [binding], allow_subscription_models: false, bot_count: 0, unavailable_reason: null, is_active: true }
  vi.mocked(runtimeNodes.list).mockResolvedValueOnce([{ id: 'node1', name: 'External AI', team_id: null, team_name: null, visibility: 'all', can_manage: true, online: true, is_active: true, draining: false,
    capabilities: { opencode: { installed: true, version: 'v1', login: 'required', custom_provider_v1: true, detail: 'AI 未登录' } }, backends: [backend] }] as never)
  const wrapper = mountPage('platform_admin'); await flushPromises()
  expect(wrapper.text()).toContain(i18n.global.t('runtimeBindings.externalOnly'))
  expect(wrapper.text()).not.toContain(i18n.global.t('runtimeNodes.login.required'))
  await wrapper.get('.el-table__expand-icon').trigger('click'); await flushPromises()
  expect(wrapper.text()).toContain('opencode/ext/deepseek/deepseek-chat')
  expect(wrapper.find('[data-test="provider-bindings"]').exists()).toBe(true)
  expect(wrapper.text()).toContain('DeepSeek')
  expect(wrapper.text()).toContain(i18n.global.t('runtimeBindings.subscriptionModels'))
  wrapper.unmount()
})
// 非管理员（只读）不展示绑定管理区块。
it('does not show provider binding management to non-managers', async () => {
  const backend = { id: 'relay1', name: 'n1/claude', model_provider: 'claude', health_status: 'healthy', effective_models: ['claude-sonnet'], bot_count: 0 }
  vi.mocked(runtimeNodes.list).mockResolvedValueOnce([{ id: 'node1', name: 'AI Server', team_id: null, team_name: null, visibility: 'all', can_manage: false, online: true, is_active: true, draining: false,
    capabilities: { claude: { installed: true, version: 'v1', login: 'ready', account: 'ops@example.com', custom_provider_v1: true } }, backends: [backend] }] as never)
  const wrapper = mountPage('member'); await flushPromises()
  await wrapper.get('.el-table__expand-icon').trigger('click'); await flushPromises()
  expect(wrapper.find('[data-test="provider-bindings"]').exists()).toBe(false)
  wrapper.unmount()
})
// 降级/旧节点没有声明 custom_provider_v1：即使还留着绑定，也不能当成外部模型可用。
it('does not mark a runtime without custom_provider_v1 as external-model available', async () => {
  const binding = { id: 'b1', provider_id: 'p1', provider_slug: 'deepseek', provider_display_name: 'DeepSeek', provider_active: true, protocol: 'anthropic', allowed_models: ['deepseek-chat'], effective_models: ['claude/ext/deepseek/deepseek-chat'], is_active: true }
  const backend = { id: 'relay1', name: 'n1/claude', model_provider: 'claude', health_status: 'unknown', effective_models: ['claude/ext/deepseek/deepseek-chat'], provider_bindings: [binding], bot_count: 0, unavailable_reason: null, is_active: true }
  vi.mocked(runtimeNodes.list).mockResolvedValueOnce([{ id: 'node1', name: 'Legacy AI', team_id: null, team_name: null, visibility: 'all', can_manage: true, online: true, is_active: true, draining: false,
    capabilities: { claude: { installed: true, version: 'v1', login: 'required' } }, backends: [backend] }] as never)
  const wrapper = mountPage('platform_admin'); await flushPromises()
  expect(wrapper.text()).toContain(i18n.global.t('runtimeNodes.login.required'))
  expect(wrapper.text()).not.toContain(i18n.global.t('runtimeBindings.externalOnly'))
  wrapper.unmount()
})
