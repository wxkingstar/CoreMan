import { DOMWrapper, flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import ElementPlus, { ElMessage } from 'element-plus'
import { createPinia, setActivePinia } from 'pinia'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

vi.mock('@/api/runtimeNodes', () => ({ runtimeNodes: { list: vi.fn(), createLink: vi.fn(), patch: vi.fn() } }))
vi.mock('@/api/admin', () => ({ relays: {}, teams: { list: vi.fn() }, catalog: { list: vi.fn(async () => []) } }))

import { teams } from '@/api/admin'
import { runtimeNodes, type RuntimeNode } from '@/api/runtimeNodes'
import { i18n } from '@/i18n'
import { useAuthStore } from '@/stores/auth'
import RuntimeNodesView from '@/views/RuntimeNodesView.vue'
import { choose, item, pickRadio, press, type, typeAndLeave } from './helpers/formControls'

const t = i18n.global.t
const NODE = {
  id: 'node1', name: 'demo-node', hostname: 'host1', username: 'ai', platform: 'linux', architecture: 'arm64', environment: 'host',
  workspace_root: '/work', online: true, is_active: true, draining: false, team_id: null, team_name: null, visibility: 'all',
  owner_id: null, owner_name: null, can_manage: true, root_edit_supported: true, capabilities: {}, backends: [],
} as unknown as RuntimeNode

let wrapper: VueWrapper
async function render(role: string) {
  useAuthStore().user = { id: 'me', role, display_name: 'Test', locale: 'zh' } as never
  wrapper = mount(RuntimeNodesView, { global: { plugins: [ElementPlus, i18n] }, attachTo: document.body }) as VueWrapper
  await flushPromises()
}
const dialog = (title: string) => wrapper.findAllComponents({ name: 'ElDialog' }).find((d) => d.props('title') === title)! as VueWrapper
async function openInstall() {
  await press(wrapper, 'install-runtime')
  return dialog(t('runtimeNodes.install'))
}
/** 编辑在「更多」菜单里，菜单项渲染在 body 上。 */
async function openEdit() {
  await press(wrapper, 'runtime-more')
  await new DOMWrapper(document.body.querySelector('[data-test="edit-runtime"]')!).trigger('click')
  await flushPromises()
  return dialog(t('runtimeNodes.edit'))
}
const requested = () => {
  expect(runtimeNodes.createLink).toHaveBeenCalledTimes(1)
  return vi.mocked(runtimeNodes.createLink).mock.lastCall![0]
}

beforeEach(() => {
  setActivePinia(createPinia())
  vi.mocked(runtimeNodes.list).mockReset().mockImplementation(async () => [{ ...NODE }])
  vi.mocked(runtimeNodes.patch).mockReset().mockResolvedValue(NODE as never)
  vi.mocked(runtimeNodes.createLink).mockReset().mockResolvedValue({ id: 'link1', command: 'curl -fsSL https://example.com/install | sh', expires_at: '2030-01-01T00:00:00Z' } as never)
  vi.mocked(teams.list).mockReset().mockResolvedValue([{ id: 'team1', slug: 'dev', name_zh: '研发' }] as never)
  for (const kind of ['success', 'info', 'error'] as const) vi.spyOn(ElMessage, kind).mockReturnValue({ close: () => {} })
})
afterEach(() => {
  wrapper.unmount()
  document.body.innerHTML = ''
  vi.restoreAllMocks()
})

describe('install runtime form', () => {
  it('puts everything typed into its own place in the install command request', async () => {
    await render('platform_admin')
    const form = await openInstall()
    await type(item(form, t('runtimeNodes.workspace')), '/srv/ai')
    await type(item(form, t('runtimeNodes.name')), 'build-node')
    await choose(item(form, t('runtimeNodes.team')), '研发')
    await type(item(form, t('runtimeNodes.proxy')), 'http://192.0.2.1:7890')
    await type(item(form, t('runtimeNodes.controlProxy')), 'http://192.0.2.2:7891')
    await choose(item(form, t('runtimeNodes.environment')), 'nspawn')
    await type(item(form, 'Claude CLI'), '/opt/bin/claude')
    await type(item(form, 'Codex CLI'), '/opt/bin/codex')
    const hosts = item(form, t('runtimeNodes.gitHosts'))
    await type(hosts, 'git.example.com')
    await choose(hosts, 'git.example.com')
    await typeAndLeave(item(form, t('runtimeNodes.concurrency')), '4')
    await press(form, 'create-runtime-link')
    expect(requested()).toEqual({
      name: 'build-node', workspace_root: '/srv/ai', team_id: 'team1', visibility: 'all',
      options: {
        proxy: 'http://192.0.2.1:7890', control_proxy: 'http://192.0.2.2:7891', environment: 'nspawn',
        claude_path: '/opt/bin/claude', codex_path: '/opt/bin/codex', git_hosts: ['github.com', 'git.example.com'], max_concurrent: 4,
      },
    })
    expect((form.get('[data-test="runtime-install-command"]').element as HTMLTextAreaElement).value).toBe('curl -fsSL https://example.com/install | sh')
  })

  it.each([
    ['member', 'visibilityPrivate', 'private'],
    ['platform_admin', 'visibilityAdmins', 'admins'],
  ])('installs for a %s with the visibility that was clicked (%s)', async (role, label, visibility) => {
    await render(role)
    const form = await openInstall()
    await pickRadio(item(form, t('runtimeNodes.visibility')), t(`runtimeNodes.${label}`))
    await press(form, 'create-runtime-link')
    expect(requested().visibility).toBe(visibility)
  })
})

describe('edit runtime form', () => {
  it('saves the typed name and project root each in its own field', async () => {
    await render('platform_admin')
    const form = await openEdit()
    await type(item(form, t('runtimeNodes.name')), 'renamed-node')
    await type(item(form, t('runtimeNodes.workspace')), '/srv/new')
    await press(form, 'save-runtime')
    expect(vi.mocked(runtimeNodes.patch).mock.calls).toEqual([['node1', { name: 'renamed-node', workspace_root: '/srv/new' }]])
  })

  it.each([
    ['member', 'visibilityPrivate', 'private'],
    ['platform_admin', 'visibilityAdmins', 'admins'],
  ])('lets a %s change the visibility by clicking it (%s)', async (role, label, visibility) => {
    await render(role)
    const form = await openEdit()
    await pickRadio(item(form, t('runtimeNodes.visibility')), t(`runtimeNodes.${label}`))
    await press(form, 'save-runtime')
    expect(vi.mocked(runtimeNodes.patch).mock.calls).toEqual([['node1', { visibility }]])
  })
})
