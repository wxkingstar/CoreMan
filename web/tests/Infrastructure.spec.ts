import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus, { ElMessageBox } from 'element-plus'
import { createPinia, setActivePinia } from 'pinia'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { i18n } from '@/i18n'
import SystemsView from '@/views/SystemsView.vue'
import CredentialsView from '@/views/CredentialsView.vue'
import SystemGrants from '@/components/SystemGrants.vue'
import { credentials, systemBatches, systems } from '@/api/infrastructure'
import { allSkills } from '@/api/skills'
import { useAuthStore } from '@/stores/auth'

vi.mock('@/api/admin', () => ({ bots: { list: vi.fn().mockResolvedValue({ items: [], total: 0 }) }, users: { list: vi.fn().mockResolvedValue({ items: [], total: 0 }), get: vi.fn(async (id: string) => ({ id, display_name: '爱丽丝', login_name: 'alice' })) } }))
vi.mock('@/api/skills', () => ({ allSkills: vi.fn().mockResolvedValue([]) }))
const guide = { id: 'sk1', name: 'lookup-guide', enabled: true, security_level: 'public', user_env_vars: {} }
vi.mock('@/api/infrastructure', async importOriginal => ({
  ...await importOriginal<typeof import('@/api/infrastructure')>(),
  systems: { providers: vi.fn(), list: vi.fn(), create: vi.fn(), update: vi.fn(), remove: vi.fn(), grants: vi.fn(), saveGrants: vi.fn(), catalog: vi.fn(), refreshCatalog: vi.fn() },
  credentials: { clients: vi.fn(), keys: vi.fn(), create: vi.fn(), update: vi.fn(), rotate: vi.fn(), rotateKey: vi.fn(), silentWriteOptions: vi.fn(), groupRoutes: vi.fn(), groupRouteOptions: vi.fn(), addGroupRoute: vi.fn() },
  systemBatches: { list: vi.fn(), stop: vi.fn() },
}))
const erp = { key: 'erp', name: 'ERP', description: '', base_url: 'https://erp.example', openapi_url: '', enabled: true, sort_order: 0, default_for_all_bots: false, allowed_bot_ids: null, version: 1 }
const page = { page: 1, per_page: 50, total: 1, items: [erp] }
const plugins = [ElementPlus, i18n]
describe('Infrastructure management', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    setActivePinia(createPinia())
    const role = 'platform_admin'
    useAuthStore().user = { id: 'me', login_name: 'x', display_name: 'X', role, locale: 'zh', email: null, avatar_url: null, source: 'sync', team_id: null }
    vi.mocked(systems.providers).mockResolvedValue([{ id: 'builtin', max_token_ttl_seconds: null }, { id: 'issuer', max_token_ttl_seconds: 120 }])
    vi.mocked(systems.list).mockResolvedValue(page)
    vi.mocked(systemBatches.list).mockResolvedValue({ items: [], total: 0, page: 1, per_page: 20 })
    vi.mocked(credentials.clients).mockResolvedValue({ items: [], total: 0, page: 1, per_page: 50 })
    vi.mocked(credentials.keys).mockResolvedValue([])
    vi.mocked(credentials.silentWriteOptions).mockResolvedValue([])
  })
  it('preserves an intentionally empty bot whitelist when creating a system', async () => {
    vi.mocked(systems.create).mockResolvedValue(erp)
    const wrapper = mount(SystemsView, { global: { plugins }, attachTo: document.body })
    await flushPromises()
    expect(wrapper.text()).toContain('ERP')
    await wrapper.get('[data-test="create-system"]').trigger('click'); await flushPromises()
    const vm = wrapper.vm as unknown as { form: typeof erp; restricted: boolean }
    vm.form.key = 'new'; vm.form.name = 'New'; vm.restricted = true
    await flushPromises()
    document.querySelector<HTMLButtonElement>('[data-test="save-system"]')!.click(); await flushPromises()
    expect(systems.create).toHaveBeenCalledWith(expect.objectContaining({ key: 'new', allowed_bot_ids: [] }))
    wrapper.unmount()
  })
  it('defaults new systems to an empty allowlist and flags systems open to all employees', async () => {
    vi.mocked(systems.create).mockResolvedValue(erp)
    const wrapper = mount(SystemsView, { global: { plugins }, attachTo: document.body })
    await flushPromises()
    expect(wrapper.find('[data-test="open-to-all"]').text()).toBe(i18n.global.t('infra.openToAllBots'))
    await wrapper.get('[data-test="create-system"]').trigger('click'); await flushPromises()
    const vm = wrapper.vm as unknown as { form: typeof erp; restricted: boolean }
    expect(vm.restricted).toBe(true)
    expect(document.querySelector('[data-test="open-to-all-warning"]')).toBeNull()
    vm.form.key = 'oa'; vm.form.name = 'OA'
    document.querySelector<HTMLButtonElement>('[data-test="save-system"]')!.click(); await flushPromises()
    expect(systems.create).toHaveBeenCalledWith(expect.objectContaining({ key: 'oa', allowed_bot_ids: [] }))
    await wrapper.get('[data-test="create-system"]').trigger('click'); await flushPromises()
    vm.restricted = false; await flushPromises()
    expect(document.querySelector('[data-test="open-to-all-warning"]')?.textContent).toBe(i18n.global.t('infra.openToAllWarning'))
    wrapper.unmount()
  })
  it('loads safe provider choices and saves provider, audience and protected test URL', async () => {
    vi.mocked(systems.create).mockResolvedValue(erp)
    const wrapper = mount(SystemsView, { global: { plugins }, attachTo: document.body })
    await flushPromises()
    await wrapper.get('[data-test="create-system"]').trigger('click'); await flushPromises()
    expect(systems.providers).toHaveBeenCalled()
    expect(document.querySelector('[data-test="token-provider"]')).not.toBeNull()
    const vm = wrapper.vm as unknown as { form: { key: string; name: string; token_provider: string; token_audience: string; access_test_url: string } }
    vm.form.key = 'new'; vm.form.name = 'New'; vm.form.token_provider = 'issuer'
    vm.form.token_audience = 'erp-api'; vm.form.access_test_url = 'https://erp.example/api/me'
    document.querySelector<HTMLButtonElement>('[data-test="save-system"]')!.click(); await flushPromises()
    expect(systems.create).toHaveBeenCalledWith(expect.objectContaining({ token_provider: 'issuer', token_audience: 'erp-api', access_test_url: 'https://erp.example/api/me' }))
    wrapper.unmount()
  })
  it('preserves a deployment-removed provider while editing an existing system', async () => {
    const external = { ...erp, token_provider: 'removed', token_audience: 'erp-api', access_test_url: 'https://erp.example/api/me' }
    vi.mocked(systems.update).mockResolvedValue(external)
    const wrapper = mount(SystemsView, { global: { plugins }, attachTo: document.body })
    await flushPromises()
    const vm = wrapper.vm as unknown as { edit: (row: typeof external) => Promise<void>; save: () => Promise<void>; form: typeof external; providerOptions: { id: string }[] }
    await vm.edit(external); await flushPromises()
    expect(vm.providerOptions.map(provider => provider.id)).toContain('removed')
    vm.form.name = 'Renamed'
    await vm.save(); await flushPromises()
    expect(systems.update).toHaveBeenCalledWith(external, expect.objectContaining({ name: 'Renamed', token_provider: 'removed', token_audience: 'erp-api', access_test_url: 'https://erp.example/api/me' }))
    wrapper.unmount()
  })
  it('names the system in the delete confirmation and deletes only after it is confirmed', async () => {
    const confirm = vi.spyOn(ElMessageBox, 'confirm').mockRejectedValueOnce('cancel')
    const wrapper = mount(SystemsView, { global: { plugins }, attachTo: document.body })
    await flushPromises()
    const remove = () => wrapper.findAll('button').find(button => button.text() === i18n.global.t('common.delete'))!.trigger('click')
    await remove(); await flushPromises()
    expect(String(confirm.mock.calls[0][0])).toContain('「ERP」')
    expect(systems.remove).not.toHaveBeenCalled()
    confirm.mockResolvedValueOnce('confirm' as never)
    await remove(); await flushPromises()
    expect(systems.remove).toHaveBeenCalledWith(erp)
    confirm.mockRestore()
    wrapper.unmount()
  })
  it('shows the integration spec next to the OpenAPI URL and copies its public link', async () => {
    const fetchMock = vi.fn().mockResolvedValue({ ok: true, status: 200, text: () => Promise.resolve('# 接入规范\n\n每个操作都要有 `operationId`。') })
    const writeText = vi.fn().mockResolvedValue(undefined)
    vi.stubGlobal('fetch', fetchMock)
    vi.stubGlobal('navigator', { ...navigator, clipboard: { writeText } })
    const wrapper = mount(SystemsView, { global: { plugins }, attachTo: document.body })
    await flushPromises()
    await wrapper.get('[data-test="create-system"]').trigger('click'); await flushPromises()
    expect(document.body.textContent).toContain(i18n.global.t('infra.openapiUrl'))
    document.querySelector<HTMLButtonElement>('[data-test="open-contract"]')!.click(); await flushPromises()
    expect(fetchMock).toHaveBeenCalledWith('/integration/business-system-openapi-contract.md')
    expect(document.querySelector('[data-test="contract-content"]')?.textContent).toContain('operationId')
    document.querySelector<HTMLButtonElement>('[data-test="copy-contract-link"]')!.click(); await flushPromises()
    expect(writeText).toHaveBeenCalledWith(`${window.location.origin}/integration/business-system-openapi-contract.md`)
    wrapper.unmount()
    vi.unstubAllGlobals()
  })
  it('shows the catalog status when editing and refreshes it on demand', async () => {
    const withSpec = { ...erp, openapi_url: 'https://erp.example/openapi.json' }
    const stale = { status: 'stale' as const, error: 'http_503', spec_url: withSpec.openapi_url, spec_bytes: 2048, fetched_at: '2026-10-01T00:00:00Z', checked_at: '2026-10-02T00:00:00Z', module_count: 3, operation_count: 12, hidden_count: 1, lint_errors: 1, lint_warnings: 0, lint: [{ rule: 'contract-summary', severity: 'error' as const, path: '#/paths/~1a/get', message: 'Every operation needs a summary of at most 80 characters.' }] }
    vi.mocked(systems.list).mockResolvedValue({ ...page, items: [withSpec] })
    vi.mocked(systems.catalog).mockResolvedValue(stale)
    vi.mocked(systems.refreshCatalog).mockResolvedValue({ ...stale, status: 'ok', error: null, lint: [], lint_errors: 0 })
    const wrapper = mount(SystemsView, { global: { plugins }, attachTo: document.body })
    await flushPromises()
    await wrapper.findAll('button').find(b => b.text() === i18n.global.t('common.edit'))!.trigger('click'); await flushPromises()
    expect(systems.catalog).toHaveBeenCalledWith('erp')
    expect(document.querySelector('[data-test="catalog-status"]')?.textContent).toContain(i18n.global.t('infra.catalogStatus.stale'))
    expect(document.querySelector('[data-test="catalog-summary"]')?.textContent).toContain('12')
    expect(document.querySelector('[data-test="catalog-lint"]')?.textContent).toContain('contract-summary')
    document.querySelector<HTMLButtonElement>('[data-test="refresh-catalog"]')!.click(); await flushPromises()
    expect(systems.refreshCatalog).toHaveBeenCalledWith('erp')
    expect(document.querySelector('[data-test="catalog-status"]')?.textContent).toContain(i18n.global.t('infra.catalogStatus.ok'))
    expect(document.querySelector('[data-test="catalog-lint"]')).toBeNull()
    wrapper.unmount()
  })
  it('sends openapi_url and warns when the catalog could not be fetched on save', async () => {
    vi.mocked(systems.create).mockResolvedValue({ ...erp, catalog: { status: 'skipped', error: '该账号未登记邮箱' } })
    const wrapper = mount(SystemsView, { global: { plugins }, attachTo: document.body })
    await flushPromises()
    await wrapper.get('[data-test="create-system"]').trigger('click'); await flushPromises()
    const vm = wrapper.vm as unknown as { form: typeof erp }
    vm.form.key = 'erp'; vm.form.name = 'ERP'; vm.form.openapi_url = 'https://erp.example/openapi.json'
    document.querySelector<HTMLButtonElement>('[data-test="save-system"]')!.click(); await flushPromises()
    expect(systems.create).toHaveBeenCalledWith(expect.objectContaining({ openapi_url: 'https://erp.example/openapi.json' }))
    expect(vi.mocked(systems.create).mock.calls[0][0]).not.toHaveProperty('sitemap_url')
    expect(document.body.textContent).toContain(i18n.global.t('infra.catalogFailed', { error: '该账号未登记邮箱' }))
    expect(systems.catalog).not.toHaveBeenCalled()
    wrapper.unmount()
  })
  it('shows a new client secret once and clears it when the dialog closes', async () => {
    vi.mocked(credentials.create).mockResolvedValue({ app_key: 'client', name: 'Client', scopes: ['org'], bot_ids: [], silent_writes: [], task_creator_ids: [], enabled: true, version: 1, last_used_at: null, has_secret: true, secret: 'synthetic-one-time-secret' })
    const wrapper = mount(CredentialsView, { global: { plugins }, attachTo: document.body })
    await flushPromises()
    await wrapper.get('[data-test="create-client"]').trigger('click'); await flushPromises()
    const vm = wrapper.vm as unknown as { form: { app_key: string; name: string; scopes: string[] }; secret: string }
    vm.form.app_key = 'client'; vm.form.name = 'Client'; vm.form.scopes = ['org']
    document.querySelector<HTMLButtonElement>('[data-test="save-client"]')!.click(); await flushPromises()
    expect(vm.secret).toBe('synthetic-one-time-secret')
    const secretDialog = wrapper.findAllComponents({ name: 'ElDialog' }).find(d => d.props('title') === i18n.global.t('infra.secretOnce'))!
    secretDialog.vm.$emit('close'); await flushPromises()
    expect(vm.secret).toBe('')
    wrapper.unmount()
  })
  it('explains invalid client identifiers and allows correction before saving', async () => {
    vi.mocked(credentials.create).mockResolvedValue({ app_key: 'test-client', name: '测试', scopes: ['push'], bot_ids: [], silent_writes: [], task_creator_ids: [], enabled: true, version: 1, last_used_at: null, has_secret: true, secret: 'test-secret' })
    const wrapper = mount(CredentialsView, { global: { plugins }, attachTo: document.body })
    await flushPromises()
    await wrapper.get('[data-test="create-client"]').trigger('click'); await flushPromises()
    const vm = wrapper.vm as unknown as { form: { app_key: string; name: string; scopes: string[] }; save: () => Promise<void> }
    vm.form.app_key = '测试'; vm.form.name = '测试'; vm.form.scopes = ['push']
    await vm.save(); await flushPromises()
    expect(credentials.create).not.toHaveBeenCalled()
    expect(document.body.textContent).toContain(i18n.global.t('infra.clientKeyHint'))
    vm.form.app_key = 'test-client'
    await vm.save(); await flushPromises()
    expect(credentials.create).toHaveBeenCalledWith({ app_key: 'test-client', name: '测试', scopes: ['push'], bot_ids: [], silent_writes: [], task_creator_ids: [], enabled: true })
    wrapper.unmount()
  })
  it('picks who a client may create tasks as', async () => {
    const client = { app_key: 'watch', name: '监控', scopes: ['work_tasks'], bot_ids: [], silent_writes: [], task_creator_ids: ['u1'], enabled: true, version: 3, last_used_at: null, has_secret: true }
    vi.mocked(credentials.clients).mockResolvedValue({ items: [client], total: 1, page: 1, per_page: 50 })
    vi.mocked(credentials.update).mockResolvedValue({ ...client, version: 4 })
    const wrapper = mount(CredentialsView, { global: { plugins }, attachTo: document.body })
    await flushPromises()
    const vm = wrapper.vm as unknown as { form: { task_creator_ids: string[] }; save: () => Promise<void>; edit: (row: typeof client) => Promise<void> }
    await vm.edit(client); await flushPromises()
    // 已登记的人显示名字，不是一串 id。
    expect(document.querySelector('[data-test="client-task-creators"]')?.textContent).toContain('爱丽丝')
    vm.form.task_creator_ids = ['u1', 'u2']
    await vm.save(); await flushPromises()
    expect(credentials.update).toHaveBeenCalledWith(expect.objectContaining({ app_key: 'watch', task_creator_ids: ['u1', 'u2'] }))
    wrapper.unmount()
  })
  it('saves the writes a tasks client may run silently', async () => {
    const client = { app_key: 'intake', name: '录入', scopes: ['tasks'], bot_ids: [], silent_writes: ['profile_admin.saveDraft'], task_creator_ids: [], enabled: true, version: 3, last_used_at: null, has_secret: true }
    vi.mocked(credentials.clients).mockResolvedValue({ items: [client], total: 1, page: 1, per_page: 50 })
    vi.mocked(credentials.silentWriteOptions).mockResolvedValue([
      { ref: 'profile_admin.saveDraft', system: 'profile_admin', system_name: '资料录入', operation_id: 'saveDraft', summary: '保存草稿', method: 'POST', path: '/drafts', risk: 'write' },
      { ref: 'profile_admin.saveAudit', system: 'profile_admin', system_name: '资料录入', operation_id: 'saveAudit', summary: '保存审稿', method: 'POST', path: '/audits', risk: 'write' },
    ])
    vi.mocked(credentials.update).mockResolvedValue({ ...client, version: 4 })
    const wrapper = mount(CredentialsView, { global: { plugins }, attachTo: document.body })
    await flushPromises()
    const vm = wrapper.vm as unknown as { form: { silent_writes: string[] }; save: () => Promise<void>; edit: (row: typeof client) => Promise<void> }
    await vm.edit(client); await flushPromises()
    expect(document.querySelector('[data-test="client-silent-writes"]')).not.toBeNull()
    expect(vm.form.silent_writes).toEqual(['profile_admin.saveDraft'])
    vm.form.silent_writes = ['profile_admin.saveDraft', 'profile_admin.saveAudit']
    await vm.save(); await flushPromises()
    expect(credentials.update).toHaveBeenCalledWith(expect.objectContaining({ app_key: 'intake', silent_writes: ['profile_admin.saveDraft', 'profile_admin.saveAudit'] }))
    expect(client.silent_writes).toEqual(['profile_admin.saveDraft'])
    wrapper.unmount()
  })
  it('clears validation on reopening and rejects whitespace-only names', async () => {
    const wrapper = mount(CredentialsView, { global: { plugins }, attachTo: document.body })
    await flushPromises()
    const vm = wrapper.vm as unknown as { form: { app_key: string; name: string }; save: () => Promise<void>; edit: (row: null) => Promise<void> }
    await vm.edit(null); await flushPromises()
    vm.form.app_key = 'valid-key'; vm.form.name = '   '
    await vm.save(); await flushPromises()
    expect(credentials.create).not.toHaveBeenCalled()
    await vi.waitFor(() => expect(document.querySelectorAll('.el-form-item__error').length).toBeGreaterThan(0))
    await vm.edit(null); await flushPromises()
    await vi.waitFor(() => expect(document.querySelectorAll('.el-form-item__error')).toHaveLength(0))
    wrapper.unmount()
  })
  it('keeps retry visible on the key tab and hides misleading empty tables on failure', async () => {
    vi.mocked(credentials.keys).mockRejectedValueOnce(new Error('Key load failed'))
    const wrapper = mount(CredentialsView, { global: { plugins }, attachTo: document.body })
    await flushPromises()
    const vm = wrapper.vm as unknown as { tab: string; load: () => Promise<void> }
    vm.tab = 'keys'; await flushPromises()
    expect(wrapper.text()).toContain('Key load failed')
    expect(wrapper.findComponent({ name: 'LoadState' }).isVisible()).toBe(true)
    expect(wrapper.findAllComponents({ name: 'ElTable' })).toHaveLength(0)
    vi.mocked(credentials.keys).mockResolvedValue([])
    await vm.load(); await flushPromises()
    expect(wrapper.text()).not.toContain('Key load failed')
    expect(wrapper.findAllComponents({ name: 'ElTable' })).toHaveLength(2)
    wrapper.unmount()
  })

  it('marks the deployment-configured signing key and explains rotation does not affect it', async () => {
    vi.mocked(credentials.keys).mockResolvedValue([
      { kid: 'legacy-2024', is_active: true, created_at: null, retired_at: null, external: true },
      { kid: 'platform', is_active: true, created_at: '2026-09-01T00:00:00Z', retired_at: null, external: false },
    ])
    const wrapper = mount(CredentialsView, { global: { plugins }, attachTo: document.body })
    await flushPromises()
    const vm = wrapper.vm as unknown as { tab: string }
    vm.tab = 'keys'; await flushPromises()
    expect(wrapper.text()).toContain('部署配置')
    expect(wrapper.text()).toContain('BOT_JWT_*')
    expect(wrapper.text()).toContain('使用中')
    wrapper.unmount()
  })
  it('uses translated scope labels in the client list', async () => {
    vi.mocked(credentials.clients).mockResolvedValue({ items: [{ app_key: 'client', name: 'Client', scopes: ['org', 'push'], bot_ids: [], silent_writes: [], task_creator_ids: [], enabled: true, version: 1, last_used_at: null, has_secret: true }], total: 1, page: 1, per_page: 50 })
    const wrapper = mount(CredentialsView, { global: { plugins }, attachTo: document.body })
    await flushPromises()
    expect(wrapper.find('.scope-tags').text()).toContain(i18n.global.t('infra.scopeNames.org'))
    expect(wrapper.find('.scope-tags').text()).toContain(i18n.global.t('infra.scopeNames.push'))
    wrapper.unmount()
  })
  it('shows the seven delivery modes and keeps the group dialog guide independent', async () => {
    const client = { app_key: 'alerts', name: 'Alerts', scopes: ['tasks'], bot_ids: ['b1'], silent_writes: [], task_creator_ids: [], enabled: true, version: 1, last_used_at: null, has_secret: true }
    vi.mocked(credentials.clients).mockResolvedValue({ items: [client], total: 1, page: 1, per_page: 50 })
    vi.mocked(credentials.groupRoutes).mockResolvedValue([])
    vi.mocked(credentials.groupRouteOptions).mockResolvedValue({ bot_chats: [], alert_sources: [], service_users: [] })
    const wrapper = mount(CredentialsView, { global: { plugins }, attachTo: document.body })
    await flushPromises()
    const guide = wrapper.get('details.mode-guide')
    expect(guide.attributes('open')).toBeUndefined()
    await guide.get('summary').trigger('click')
    expect(guide.attributes('open')).toBeDefined()
    expect(guide.findAll('tbody tr').map(row => [
      ...row.findAll('td').slice(0, 2).map(cell => cell.text()),
      ...row.findAll('svg[role="img"]').map(icon => icon.attributes('aria-label')),
    ])).toEqual([
      ['false', '省略', '是', '否', '否'],
      ['true', '省略', '否', '否', '否'],
      ['false', 'false', '是', '是', '是'],
      ['true', 'false', '否', '是', '是'],
      ['false', 'true', '是', '否', '否'],
      ['true', 'true', '否', '否', '否'],
      ['true', '省略', '否', '否', '否'],
    ])
    expect(wrapper.get('a[href*="business-system-tasks"]').attributes('href')).toBe('/docs/business-system-tasks#承接模式与参数速查')
    await wrapper.get('[data-test="client-groups"]').trigger('click')
    await flushPromises()
    expect(document.querySelector<HTMLDetailsElement>('.el-dialog .mode-guide')?.open).toBe(false)
    wrapper.unmount()
  })
  it('adds a silent-only delivery without a group', async () => {
    const client = { app_key: 'growth', name: 'Growth', scopes: ['tasks'], bot_ids: ['b1'], silent_writes: [], task_creator_ids: [], enabled: true, version: 1, last_used_at: null, has_secret: true }
    vi.mocked(credentials.clients).mockResolvedValue({ items: [client], total: 1, page: 1, per_page: 50 })
    vi.mocked(credentials.groupRoutes).mockResolvedValue([])
    vi.mocked(credentials.groupRouteOptions).mockResolvedValue({ bot_chats: [], alert_sources: [], service_users: [{ id: 'svc', login_name: 'svc-demo', display_name: null }] })
    vi.mocked(credentials.addGroupRoute).mockResolvedValue({ id: 'r1', bot_id: 'b1', bot_key: 'intake', bot_name: null, chat_id: null, service_user_id: 'svc', service_user: 'svc-demo', created_at: '2026-01-01T00:00:00Z' })
    const wrapper = mount(CredentialsView, { global: { plugins }, attachTo: document.body })
    await flushPromises()
    await wrapper.get('[data-test="client-groups"]').trigger('click')
    await flushPromises()
    const vm = wrapper.vm as unknown as { groupForm: { silent_only: boolean; service_user_id: string } }
    expect(document.querySelector('[data-test="group-chat"]')).not.toBeNull()
    vm.groupForm.silent_only = true
    vm.groupForm.service_user_id = 'svc'
    await flushPromises()
    expect(document.querySelector('[data-test="group-chat"]')).toBeNull()
    document.querySelector<HTMLButtonElement>('[data-test="group-add"]')!.click()
    await flushPromises()
    expect(credentials.addGroupRoute).toHaveBeenCalledWith('growth', { bot_id: 'b1', chat_id: null, service_user_id: 'svc' })
    expect(document.querySelector('.el-dialog .el-table')?.textContent).toContain('仅静默')
    wrapper.unmount()
  })
  it('asks which AI employees a tasks client may drive and saves them', async () => {
    const { bots } = await import('@/api/admin')
    vi.mocked(bots.list).mockResolvedValueOnce({ items: [{ id: 'b1', name: '录入助手', bot_key: 'intake', platform: 'feishu' }, { id: 'b2', name: '企微', bot_key: 'wx', platform: 'wecom' }], total: 2 } as never)
    vi.mocked(credentials.create).mockResolvedValue({ app_key: 'intake', name: '录入', scopes: ['tasks'], bot_ids: ['b1'], silent_writes: [], task_creator_ids: [], enabled: true, version: 1, last_used_at: null, has_secret: true, secret: 's' })
    const wrapper = mount(CredentialsView, { global: { plugins }, attachTo: document.body })
    await flushPromises()
    await wrapper.get('[data-test="create-client"]').trigger('click'); await flushPromises()
    const vm = wrapper.vm as unknown as { form: { app_key: string; name: string; scopes: string[]; bot_ids: string[] }; botOptions: { id: string }[]; save: () => Promise<void> }
    expect(vm.botOptions.map(o => o.id)).toEqual(['b1'])
    expect(document.querySelector('[data-test="client-task-bots"]')).toBeNull()
    expect(document.querySelector('.el-dialog .mode-guide')).toBeNull()
    vm.form.app_key = 'intake'; vm.form.name = '录入'; vm.form.scopes = ['tasks']; await flushPromises()
    expect(document.querySelector('[data-test="client-task-bots"]')).not.toBeNull()
    expect(document.querySelector<HTMLDetailsElement>('.el-dialog .mode-guide')?.open).toBe(false)
    vm.form.bot_ids = ['b1']
    await vm.save(); await flushPromises()
    expect(credentials.create).toHaveBeenCalledWith(expect.objectContaining({ scopes: ['tasks'], bot_ids: ['b1'] }))
    wrapper.unmount()
  })
  it('offers no retired cron scope and drops it when editing an old client', async () => {
    const old = { app_key: 'old', name: 'Old', scopes: ['cron', 'org'], bot_ids: [] as string[], silent_writes: [] as string[], task_creator_ids: [] as string[], enabled: true, version: 3, last_used_at: null, has_secret: true }
    vi.mocked(credentials.clients).mockResolvedValue({ items: [old], total: 1, page: 1, per_page: 50 })
    vi.mocked(credentials.update).mockResolvedValue({ ...old, scopes: ['org'], version: 4 })
    const wrapper = mount(CredentialsView, { global: { plugins }, attachTo: document.body })
    await flushPromises()
    const vm = wrapper.vm as unknown as { scopes: string[]; form: { scopes: string[] }; edit: (row: typeof old) => Promise<void>; save: () => Promise<void> }
    expect(vm.scopes).not.toContain('cron')
    await vm.edit(old); await flushPromises()
    expect(vm.form.scopes).toEqual(['org'])
    await vm.save(); await flushPromises()
    expect(credentials.update).toHaveBeenCalledWith(expect.objectContaining({ app_key: 'old', scopes: ['org'] }))
    wrapper.unmount()
  })
  it('saves grants with the loaded version and excludes disallowed systems', async () => {
    vi.mocked(systems.list).mockResolvedValue({ ...page, total: 2, items: [erp, { ...erp, key: 'blocked', name: 'Blocked', allowed_bot_ids: [] }] })
    vi.mocked(systems.grants).mockResolvedValue({ is_assistant: false, system_keys: ['erp'], write_keys: [], version: 7 })
    vi.mocked(systems.saveGrants).mockResolvedValue({ system_keys: [], write_keys: [], version: 8 })
    const wrapper = mount(SystemGrants, { props: { botId: 'bot1' }, global: { plugins } })
    await flushPromises()
    const vm = wrapper.vm as unknown as { options: typeof erp[]; keys: string[]; save: () => Promise<void> }
    expect(vm.options.map(s => s.key)).toEqual(['erp'])
    expect(wrapper.text()).toContain('（1）')
    vm.keys = []; await vm.save(); await flushPromises()
    expect(systems.saveGrants).toHaveBeenCalledWith('bot1', [], 7, [])
    expect(wrapper.emitted('saved')).toHaveLength(1)
    // 保存后页面上直接反映新状态：计数归零，保存按钮回到不可点。
    expect(wrapper.text()).toContain('（0）')
    expect(wrapper.get('[data-test="save-grants"]').attributes('disabled')).toBeDefined()
    wrapper.unmount()
  })
  it('offers allow-write only for granted proxied systems and saves it', async () => {
    const proxied = { ...erp, key: 'stock', name: 'Stock', token_delivery: 'proxy' as const }
    vi.mocked(systems.list).mockResolvedValue({ ...page, total: 2, items: [{ ...erp, token_delivery: 'mcp' }, proxied] })
    vi.mocked(systems.grants).mockResolvedValue({ is_assistant: false, system_keys: ['erp', 'stock'], write_keys: [], version: 3 })
    vi.mocked(systems.saveGrants).mockResolvedValue({ system_keys: ['erp', 'stock'], write_keys: ['stock'], version: 4 })
    const wrapper = mount(SystemGrants, { props: { botId: 'bot1' }, global: { plugins } })
    await flushPromises()
    expect(wrapper.find('[data-test="allow-write-erp"]').exists()).toBe(false)
    expect(wrapper.text()).not.toContain('Tower')
    await wrapper.get('[data-test="allow-write-stock"]').trigger('click'); await flushPromises()
    expect(wrapper.get('[data-test="save-grants"]').attributes('disabled')).toBeUndefined()
    await wrapper.get('[data-test="save-grants"]').trigger('click'); await flushPromises()
    expect(systems.saveGrants).toHaveBeenCalledWith('bot1', ['erp', 'stock'], 3, ['stock'])
    // Unticking the system hides its switch and drops it from write_keys.
    const vm = wrapper.vm as unknown as { keys: string[]; save: () => Promise<void> }
    vm.keys = ['erp']; await flushPromises()
    expect(wrapper.find('[data-test="allow-write-stock"]').exists()).toBe(false)
    await vm.save(); await flushPromises()
    expect(systems.saveGrants).toHaveBeenLastCalledWith('bot1', ['erp'], 4, [])
    wrapper.unmount()
  })
  it('shows allowed assistant MCPs automatically and preserves legacy grants while editing other access', async () => {
    const mcp = { ...erp, token_delivery: 'mcp' as const }
    const items = [
      mcp, { ...mcp, key: 'crm', name: 'CRM', allowed_bot_ids: ['assistant1'] },
      { ...mcp, key: 'migrated', name: 'Migrated', managed_mcp_skill_id: 'sso-skill' },
      { ...mcp, key: 'blocked', name: 'Blocked', allowed_bot_ids: [] },
      { ...mcp, key: 'disabled', name: 'Disabled', enabled: false },
      { ...erp, key: 'stock', name: 'Stock', token_delivery: 'proxy' as const },
    ]
    vi.mocked(systems.list).mockResolvedValue({ ...page, items, total: items.length })
    vi.mocked(systems.grants).mockResolvedValue({ is_assistant: true, system_keys: ['erp'], write_keys: ['erp'], version: 5 })
    vi.mocked(systems.saveGrants).mockResolvedValue({ system_keys: ['erp', 'stock'], write_keys: ['erp', 'stock'], version: 6 })
    const wrapper = mount(SystemGrants, { props: { botId: 'assistant1' }, global: { plugins } })
    await flushPromises()
    expect(wrapper.text()).toContain(i18n.global.t('assistant.extensions.systemAccess'))
    expect(wrapper.text()).toContain('（2）')
    expect(wrapper.text()).not.toContain('Blocked')
    expect(wrapper.text()).not.toContain('Disabled')
    expect(wrapper.findAll('.grant-auto').map(el => el.text())).toEqual(['ERP', 'CRM'].map(name => name + i18n.global.t('assistant.extensions.automatic')))
    expect(wrapper.findAll('input[type="checkbox"]')).toHaveLength(1)
    expect(wrapper.find('[data-test="allow-write-erp"]').exists()).toBe(false)
    expect(wrapper.get('[data-test="save-grants"]').attributes('disabled')).toBeDefined()
    await wrapper.get('input[type="checkbox"]').setValue(true)
    await wrapper.get('[data-test="allow-write-stock"]').trigger('click')
    await wrapper.get('[data-test="save-grants"]').trigger('click'); await flushPromises()
    expect(systems.saveGrants).toHaveBeenCalledWith('assistant1', ['erp', 'stock'], 5, ['erp', 'stock'])
    wrapper.unmount()
  })
  it.each(['sand', 'test'])('defaults to production and creates a system under %s', async env => {
    vi.mocked(systems.create).mockResolvedValue(erp)
    const wrapper = mount(SystemsView, { global: { plugins }, attachTo: document.body })
    await flushPromises()
    expect(systems.list).toHaveBeenLastCalledWith(1, 'production')
    const tabs = wrapper.get('[data-test="environment-tabs"]').findAll('.el-tabs__item')
    await tabs.find(tab => tab.text() === i18n.global.t(`infra.environments.${env}`))!.trigger('click'); await flushPromises()
    expect(systems.list).toHaveBeenLastCalledWith(1, env)
    expect(wrapper.text().includes(i18n.global.t('infra.sandWarning'))).toBe(env === 'sand')
    await wrapper.get('[data-test="create-system"]').trigger('click'); await flushPromises()
    const vm = wrapper.vm as unknown as { form: typeof erp & { environment: string } }
    expect(vm.form.environment).toBe(env)
    vm.form.key = 'erp_' + env; vm.form.name = 'ERP ' + env
    document.querySelector<HTMLButtonElement>('[data-test="save-system"]')!.click(); await flushPromises()
    expect(systems.create).toHaveBeenCalledWith(expect.objectContaining({ key: 'erp_' + env, environment: env }))
    wrapper.unmount()
  })
  it('separates grants by environment and preserves selections across tabs', async () => {
    const test = { ...erp, key: 'erp_test', name: 'ERP test', environment: 'test' as const }
    const sand = { ...erp, key: 'erp_sand', name: 'ERP Sand', environment: 'sand' as const }
    vi.mocked(systems.list).mockResolvedValue({ ...page, total: 3, items: [erp, sand, test] })
    vi.mocked(systems.grants).mockResolvedValue({ is_assistant: false, system_keys: ['erp', 'erp_test'], write_keys: [], version: 2 })
    vi.mocked(systems.saveGrants).mockResolvedValue({ system_keys: ['erp', 'erp_test', 'erp_sand'], write_keys: [], version: 3 })
    const wrapper = mount(SystemGrants, { props: { botId: 'bot1' }, global: { plugins } })
    await flushPromises()
    expect(wrapper.text()).toContain('ERP')
    expect(wrapper.text()).not.toContain('ERP test')
    const tabs = wrapper.get('[data-test="grants-environment-tabs"]').findAll('.el-tabs__item')
    expect(wrapper.text()).not.toContain('ERP Sand')
    expect(tabs.map(tab => tab.text())).toEqual([
      `${i18n.global.t('infra.environments.production')}（1）`,
      `${i18n.global.t('infra.environments.sand')}（0）`,
      `${i18n.global.t('infra.environments.test')}（1）`,
    ])
    await tabs[1].trigger('click'); await flushPromises()
    expect(wrapper.text()).toContain('ERP Sand')
    expect(wrapper.text()).toContain(i18n.global.t('infra.sandWarning'))
    expect(wrapper.findAll('.grant-cell')).toHaveLength(1)
    await wrapper.get('input[type="checkbox"]').setValue(true)
    expect(tabs[1].text()).toContain('（1）')
    await tabs[2].trigger('click'); await flushPromises()
    expect(wrapper.text()).toContain('ERP test')
    expect(wrapper.text()).not.toContain('ERP Sand')
    await wrapper.get('[data-test="save-grants"]').trigger('click'); await flushPromises()
    expect(systems.saveGrants).toHaveBeenCalledWith('bot1', ['erp', 'erp_test', 'erp_sand'], 2, [])
    wrapper.unmount()
  })
  it('shows batch writes in their own tab, loaded only when opened', async () => {
    const wrapper = mount(SystemsView, { global: { plugins }, attachTo: document.body })
    await flushPromises()
    expect(systemBatches.list).not.toHaveBeenCalled()
    expect(wrapper.text()).toContain('ERP')
    await wrapper.findAll('.el-tabs__item').find(tab => tab.text() === i18n.global.t('systemBatches.title'))!.trigger('click')
    await flushPromises()
    expect(systemBatches.list).toHaveBeenCalledTimes(1)
    expect(wrapper.text()).toContain(i18n.global.t('systemBatches.hint'))
    wrapper.unmount()
  })
  it('switches a system to proxied token delivery', async () => {
    vi.mocked(systems.update).mockResolvedValue({ ...erp, token_delivery: 'proxy' })
    const wrapper = mount(SystemsView, { global: { plugins }, attachTo: document.body })
    await flushPromises()
    await wrapper.findAll('button').find(b => b.text() === i18n.global.t('common.edit'))!.trigger('click'); await flushPromises()
    expect(document.body.textContent).toContain(i18n.global.t('infra.tokenDeliveryEnvHint'))
    const vm = wrapper.vm as unknown as { form: { token_delivery: string } }
    vm.form.token_delivery = 'proxy'; await flushPromises()
    expect(document.body.textContent).toContain(i18n.global.t('infra.tokenDeliveryProxyHint'))
    document.querySelector<HTMLButtonElement>('[data-test="save-system"]')!.click(); await flushPromises()
    expect(systems.update).toHaveBeenCalledWith(expect.objectContaining({ key: 'erp' }), expect.objectContaining({ token_delivery: 'proxy' }))
    wrapper.unmount()
  })
  it('edits batch and call limits only for proxied systems', async () => {
    const proxied = { ...erp, token_delivery: 'proxy' as const, batch_write_max: 1000, batch_destructive_max: 50, proxy_calls_per_turn: 3000, batch_interval_ms: 0 }
    vi.mocked(systems.list).mockResolvedValue({ ...page, items: [proxied] })
    vi.mocked(systems.update).mockResolvedValue(proxied)
    const wrapper = mount(SystemsView, { global: { plugins }, attachTo: document.body })
    await flushPromises()
    await wrapper.findAll('button').find(b => b.text() === i18n.global.t('common.edit'))!.trigger('click'); await flushPromises()
    expect(document.querySelector('[data-test="limit-batch_write_max"]')).not.toBeNull()
    const vm = wrapper.vm as unknown as { form: { token_delivery: string; batch_write_max: number; batch_interval_ms: number } }
    // 清空数字框不留空值：回到默认值，保存时不会被后端拒绝。
    const input = document.querySelector<HTMLInputElement>('[data-test="limit-proxy_calls_per_turn"] input')!
    input.value = ''; input.dispatchEvent(new Event('input')); input.dispatchEvent(new Event('change')); await flushPromises()
    expect((vm.form as unknown as Record<string, unknown>).proxy_calls_per_turn).toBe(3000)
    vm.form.batch_write_max = 50000; vm.form.batch_interval_ms = 200; await flushPromises()
    document.querySelector<HTMLElement>('[data-test="own-approval"]')!.click(); await flushPromises()
    document.querySelector<HTMLButtonElement>('[data-test="save-system"]')!.click(); await flushPromises()
    expect(systems.update).toHaveBeenCalledWith(expect.anything(), expect.objectContaining({ batch_write_max: 50000, batch_interval_ms: 200, proxy_calls_per_turn: 3000, own_approval: true }))
    vm.form.token_delivery = 'env'; await flushPromises()
    expect(document.querySelector('[data-test="limit-batch_write_max"]')).toBeNull()
    wrapper.unmount()
  })

  it('offers the write confirmation switch only for proxied test systems', async () => {
    const proxied = { ...erp, token_delivery: 'proxy' as const, environment: 'test' as const }
    vi.mocked(systems.list).mockResolvedValue({ ...page, items: [proxied] })
    vi.mocked(systems.update).mockResolvedValue(proxied)
    const wrapper = mount(SystemsView, { global: { plugins }, attachTo: document.body })
    await flushPromises()
    await wrapper.findAll('button').find(b => b.text() === i18n.global.t('common.edit'))!.trigger('click'); await flushPromises()
    const vm = wrapper.vm as unknown as { form: { environment: string } }
    vm.form.environment = 'sand'; await flushPromises()
    expect(document.querySelector('[data-test="test-write-confirm"]')).toBeNull()
    vm.form.environment = 'test'; await flushPromises()
    document.querySelector<HTMLElement>('[data-test="test-write-confirm"]')!.click(); await flushPromises()
    document.querySelector<HTMLButtonElement>('[data-test="save-system"]')!.click(); await flushPromises()
    expect(systems.update).toHaveBeenLastCalledWith(expect.anything(), expect.objectContaining({ test_write_confirm: true }))
    wrapper.unmount()
  })
  it('creates an MCP system with a companion skill and drops the hidden OpenAPI URL', async () => {
    vi.mocked(allSkills).mockResolvedValue([guide, { ...guide, id: 'sk2', name: 'needs-input', user_env_vars: { API_KEY: { label: 'Key', placeholder: '', required: true } } }] as never)
    vi.mocked(systems.create).mockResolvedValue(erp)
    const wrapper = mount(SystemsView, { global: { plugins }, attachTo: document.body })
    await flushPromises()
    await wrapper.get('[data-test="create-system"]').trigger('click'); await flushPromises()
    const vm = wrapper.vm as unknown as { form: Record<string, unknown>; companionOptions: { id: string }[] }
    expect(vm.companionOptions.map(s => s.id)).toEqual(['sk1'])
    vm.form.key = 'lookup'; vm.form.name = 'Lookup'; vm.form.openapi_url = 'https://erp.example/openapi.json'
    vm.form.token_delivery = 'mcp'; await flushPromises()
    expect(document.querySelector('[data-test="openapi-url"]')).toBeNull()
    expect(document.body.textContent).toContain(i18n.global.t('infra.tokenDeliveryMcpHint'))
    vm.form.mcp_url = 'https://mcp.example.test/mcp'; vm.form.companion_skill_id = 'sk1'
    document.querySelector<HTMLButtonElement>('[data-test="save-system"]')!.click(); await flushPromises()
    expect(systems.create).toHaveBeenCalledWith(expect.objectContaining({ token_delivery: 'mcp', mcp_url: 'https://mcp.example.test/mcp', openapi_url: '', companion_skill_id: 'sk1' }))
    wrapper.unmount()
  })
  // AI 委员会能管 API 调用方，看不到 JWT 签名密钥（接口只给平台管理员）。
  it('hides the signing keys tab from the AI committee', async () => {
    const role = 'ai_committee'
    useAuthStore().user = { id: 'me', login_name: 'x', display_name: 'X', role, locale: 'zh', email: null, avatar_url: null, source: 'sync', team_id: null }
    const wrapper = mount(CredentialsView, { global: { plugins }, attachTo: document.body })
    await flushPromises()
    expect(credentials.clients).toHaveBeenCalled()
    expect(credentials.keys).not.toHaveBeenCalled()
    expect(wrapper.text()).not.toContain(i18n.global.t('infra.jwtKeys'))
    wrapper.unmount()
  })

  it('does not load or advertise companion skills when changing assistant grants', async () => {
    const lookup = { ...erp, key: 'lookup', token_delivery: 'proxy' as const, companion_skill_id: 'sk1' }
    vi.mocked(systems.list).mockResolvedValue({ ...page, total: 2, items: [lookup, { ...lookup, key: 'other' }] })
    vi.mocked(systems.grants).mockResolvedValue({ is_assistant: true, system_keys: ['other'], write_keys: [], version: 2 })
    const wrapper = mount(SystemGrants, { props: { botId: 'assistant1' }, global: { plugins } })
    await flushPromises()
    expect(allSkills).not.toHaveBeenCalled()
    await wrapper.get('input[value="lookup"]').setValue(true)
    await wrapper.get('input[value="other"]').setValue(false)
    expect(wrapper.find('[data-test="companion-lookup"]').exists()).toBe(false)
    expect(wrapper.find('[data-test="companion-other"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('tells which companion skill a grant change installs or removes', async () => {
    const lookup = { ...erp, key: 'lookup', name: 'Lookup', token_delivery: 'mcp' as const, mcp_url: 'https://mcp.example.test/mcp', companion_skill_id: 'sk1' }
    const other = { ...lookup, key: 'other', name: 'Other' }
    vi.mocked(allSkills).mockResolvedValue([guide] as never)
    vi.mocked(systems.list).mockResolvedValue({ ...page, total: 2, items: [lookup, other] })
    vi.mocked(systems.grants).mockResolvedValue({ is_assistant: false, system_keys: ['other'], write_keys: [], version: 2 })
    const wrapper = mount(SystemGrants, { props: { botId: 'bot1' }, global: { plugins } })
    await flushPromises()
    expect(wrapper.find('[data-test="companion-lookup"]').exists()).toBe(false)
    const vm = wrapper.vm as unknown as { keys: string[] }
    vm.keys = ['lookup']; await flushPromises()
    expect(wrapper.get('[data-test="companion-lookup"]').text()).toBe(i18n.global.t('infra.companionWillInstall', { name: 'lookup-guide' }))
    expect(wrapper.get('[data-test="companion-other"]').text()).toBe(i18n.global.t('infra.companionWillUninstall', { name: 'lookup-guide' }))
    wrapper.unmount()
  })
})
