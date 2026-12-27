import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus, { ElMessage } from 'element-plus'
import { beforeEach, describe, expect, it, vi } from 'vitest'

vi.mock('qrcode', () => ({ default: { toDataURL: vi.fn().mockResolvedValue('data:image/png;base64,qr') } }))
vi.mock('@/api/admin', () => ({
  departments: { tree: vi.fn().mockResolvedValue([]) },
  users: { list: vi.fn().mockResolvedValue({ items: [], total: 0, page: 1, per_page: 20 }) },
}))
vi.mock('@/api/feishuApps', () => ({
  feishuApps: {
    overview: vi.fn(), updateBase: vi.fn(), uploadAvatar: vi.fn(), updateBot: vi.fn(), updateVisibility: vi.fn(), visibility: vi.fn(),
    publish: vi.fn(), applyScopes: vi.fn(), createCommand: vi.fn(), updateCommand: vi.fn(), deleteCommand: vi.fn(), addDefaultCommands: vi.fn(),
    startRegistration: vi.fn(), registration: vi.fn(), cancelRegistration: vi.fn(),
  },
}))

import { feishuApps, type FeishuAppOverview, type FeishuMenu } from '@/api/feishuApps'
import FeishuAppPanel from '@/components/feishuApp/FeishuAppPanel.vue'
import FeishuRegistrationDialog from '@/components/feishuApp/FeishuRegistrationDialog.vue'
import { i18n } from '@/i18n'

function overview(over: Partial<FeishuAppOverview> = {}): FeishuAppOverview {
  return {
    app_id: 'cli_1',
    app: { app_id: 'cli_1', name: '销售助手', description: '卖货', avatar_url: null, status: 1, create_source: null, primary_language: 'zh_cn', help_use: null, online_version_id: 'oav_1', under_review: false },
    scopes: [{ scope: 'im:message:send_as_bot', token_types: ['tenant'], level: 1, granted: true }],
    missing_scopes: { tenant: [], user: ['im:message.send_as_user'] },
    pending_grants: ['contact:user.employee_id:readonly'],
    personal_levels: { messages_readonly: true, all_except_send: true, all: false, no_messages: true },
    personal_connections: 2,
    versions: {
      online: { version_id: 'oav_1', version: '1.0.2', status: 1, create_time: null, publish_time: '1758000000', remark: null, update_remark: null, visibility: { is_all: true, open_ids: [], department_ids: [] }, events: [], bot: { menu_enabled: true, menu_display_strategy: 1, menus: [{ menu_id: 'm1', parent_menu_id: null, name: '文档', kind: 'link', pc_url: 'https://doc', mobile_url: 'https://doc', event_key: null, sort: 0 }] } },
      under_review: null,
    },
    slash_commands: [{ command_id: '9', command: 'report', description: '日报', icon_key: 'skill_outlined', update_time: null }],
    errors: { app: null, grants: null, versions: null, slash_commands: null },
    origin: { one_click: true, created_by_name: '张三', created_at: '2026-09-17T00:00:00Z' },
    employee: { name: '销售助手 AI', description: '负责销售问答' },
    next_version: '1.0.3',
    console_url: 'https://open.feishu.cn/app/cli_1',
    ...over,
  }
}

function withMenus(menus: Partial<FeishuMenu>[]): FeishuAppOverview {
  const value = overview()
  value.versions.online!.bot!.menus = menus.map((menu, sort) => ({ menu_id: `m${sort}`, parent_menu_id: null, name: '文档', kind: 'link', pc_url: null, mobile_url: null, event_key: null, sort, ...menu }))
  return value
}

const sentBot = () => vi.mocked(feishuApps.updateBot).mock.lastCall![1]

function mountPanel() {
  return mount(FeishuAppPanel, { props: { botId: 'b1' }, global: { plugins: [ElementPlus, i18n] }, attachTo: document.body })
}

describe('FeishuAppPanel', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    vi.mocked(feishuApps.visibility).mockResolvedValue({ permission: 'missing', platform_app: null, via: null })
    vi.spyOn(ElMessage, 'success').mockReturnValue({ close: () => {} })
    vi.spyOn(ElMessage, 'error').mockReturnValue({ close: () => {} })
  })

  it('shows origin, connection tiers, missing scopes and pending approvals', async () => {
    vi.mocked(feishuApps.overview).mockResolvedValue(overview())
    const wrapper = mountPanel()
    await flushPromises()
    expect(feishuApps.overview).toHaveBeenCalledWith('b1')
    const text = wrapper.text()
    expect(text).toContain('cli_1')
    expect(text).toContain(i18n.global.t('feishuApp.originOneClick', { name: '张三', time: '' }).split(' ')[0])
    expect(wrapper.get('[data-test="level-all"]').text()).toContain('✗')
    expect(wrapper.get('[data-test="level-messages_readonly"]').text()).toContain('✓')
    expect(wrapper.get('[data-test="missing-scopes"]').text()).toContain('im:message.send_as_user')
    expect(wrapper.get('[data-test="pending-grants"]').text()).toContain('contact:user.employee_id:readonly')
    vi.mocked(feishuApps.applyScopes).mockResolvedValue({ ok: true })
    await wrapper.get('[data-test="apply-scopes"]').trigger('click')
    await flushPromises()
    expect(feishuApps.applyScopes).toHaveBeenCalledWith('b1')
    wrapper.unmount()
  })

  it('syncs employee profile, publishes the suggested next version and opens the update scan', async () => {
    vi.mocked(feishuApps.overview).mockResolvedValue(overview())
    vi.mocked(feishuApps.updateBase).mockResolvedValue({ ok: true, publish_required: true })
    vi.mocked(feishuApps.publish).mockResolvedValue({ version_id: 'oav_2', version: '1.0.3' })
    const wrapper = mountPanel()
    await flushPromises()
    await wrapper.get('[data-test="use-employee"]').trigger('click')
    await wrapper.get('[data-test="profile-save"]').trigger('click')
    await flushPromises()
    expect(feishuApps.updateBase).toHaveBeenCalledWith('b1', { language: 'zh_cn', name: '销售助手 AI', description: '负责销售问答', help_use: null })

    expect((wrapper.get('input[data-test="publish-version"]').element as HTMLInputElement).value).toBe('1.0.3')
    await wrapper.get('textarea[data-test="publish-changelog"]').setValue('更新名称')
    await wrapper.get('[data-test="publish-submit"]').trigger('click')
    await flushPromises()
    expect(feishuApps.publish).toHaveBeenCalledWith('b1', expect.objectContaining({ version: '1.0.3', changelog: '更新名称', remark: i18n.global.t('feishuApp.publishRemarkDefault') }))

    await wrapper.get('[data-test="feishu-app-update"]').trigger('click')
    await flushPromises()
    const dialog = wrapper.findComponent(FeishuRegistrationDialog)
    expect((dialog.props() as { visible: boolean; purpose: string; botId: string })).toMatchObject({ visible: true, purpose: 'update', botId: 'b1', visibility: false })
    wrapper.unmount()
  })

  it('scans with the availability permissions from the availability panel', async () => {
    vi.mocked(feishuApps.overview).mockResolvedValue(overview())
    const wrapper = mountPanel()
    await flushPromises()
    await wrapper.get('[data-test="visibility-scan"]').trigger('click')
    await flushPromises()
    expect(wrapper.findComponent(FeishuRegistrationDialog).props()).toMatchObject({ visible: true, visibility: true })
    wrapper.unmount()
  })

  it('saves bot menus with their tree order and disables edits while under review', async () => {
    vi.mocked(feishuApps.overview).mockResolvedValue(overview())
    vi.mocked(feishuApps.updateBot).mockResolvedValue({ ok: true, publish_required: true })
    const wrapper = mountPanel()
    await flushPromises()
    await wrapper.get('[data-test="bot-save"]').trigger('click')
    await flushPromises()
    expect(feishuApps.updateBot).toHaveBeenCalledWith('b1', expect.objectContaining({
      menu_enabled: true,
      menus: [expect.objectContaining({ menu_id: 'm1', kind: 'link', pc_url: 'https://doc', sort: 0 })],
    }))
    wrapper.unmount()

    vi.mocked(feishuApps.overview).mockResolvedValue(overview({ app: { ...overview().app!, under_review: true } }))
    const review = mountPanel()
    await flushPromises()
    expect(review.text()).toContain(i18n.global.t('feishuApp.underReviewHint'))
    expect(review.get('[data-test="publish-submit"]').attributes('disabled')).toBeDefined()
    review.unmount()
  })

  it('keeps separately configured mobile links when saving menus', async () => {
    vi.mocked(feishuApps.overview).mockResolvedValue(withMenus([
      { pc_url: 'https://pc.example.com', mobile_url: 'https://m.example.com' },
      { mobile_url: 'https://only-m.example.com' },
      { pc_url: 'https://same.example.com', mobile_url: 'https://same.example.com' },
    ]))
    vi.mocked(feishuApps.updateBot).mockResolvedValue({ ok: true, publish_required: true })
    const wrapper = mountPanel()
    await flushPromises()
    const links = wrapper.findAll('[data-test="menu-table"] input[placeholder="https://"]')
    expect(links.map(input => (input.element as HTMLInputElement).value)).toEqual([
      'https://pc.example.com', 'https://m.example.com', '', 'https://only-m.example.com', 'https://same.example.com',
    ])
    await links[4]!.setValue('https://new.example.com')
    await wrapper.get('[data-test="bot-save"]').trigger('click')
    await flushPromises()
    expect(ElMessage.error).not.toHaveBeenCalled()
    expect(sentBot().menus.map(menu => [menu.pc_url, menu.mobile_url])).toEqual([
      ['https://pc.example.com', 'https://m.example.com'],
      [null, 'https://only-m.example.com'],
      ['https://new.example.com', 'https://new.example.com'],
    ])
    wrapper.unmount()
  })

  it('sends back menu icons and names in other languages untouched', async () => {
    const extras: Partial<FeishuMenu>[] = [
      { i18n_name: { zh_cn: '文档', en_us: 'Docs' }, icon_file_key: null, ud_icon: { token: 'app_outlined', color: 'blue' } },
      { i18n_name: { zh_cn: '文档' }, icon_file_key: 'img_v3_demo', ud_icon: null },
    ]
    vi.mocked(feishuApps.overview).mockResolvedValue(withMenus(extras.map(extra => ({ pc_url: 'https://doc', mobile_url: 'https://doc', ...extra }))))
    vi.mocked(feishuApps.updateBot).mockResolvedValue({ ok: true, publish_required: true })
    const wrapper = mountPanel()
    await flushPromises()
    await wrapper.get('[data-test="bot-save"]').trigger('click')
    await flushPromises()
    expect(sentBot().menus).toMatchObject(extras)
    wrapper.unmount()
  })

  it('keeps a saved but unpublished menu so the next save does not drop it', async () => {
    // 线上版本不含还没发布的修改，保存后重读的仍是旧菜单。
    vi.mocked(feishuApps.overview).mockImplementation(async () => withMenus([{ pc_url: 'https://doc.example.com', mobile_url: 'https://doc.example.com' }]))
    vi.mocked(feishuApps.updateBot).mockResolvedValue({ ok: true, publish_required: true })
    const wrapper = mountPanel()
    await flushPromises()
    await wrapper.get('[data-test="menu-add"]').trigger('click')
    const added = wrapper.findAll('[data-test="menu-table"] tbody tr')[1]!
    await added.get('input[maxlength="60"]').setValue('周报')
    await added.get('input[placeholder="https://"]').setValue('https://weekly.example.com')
    await wrapper.get('[data-test="bot-save"]').trigger('click')
    await flushPromises()
    // 这次没读到版本信息时也不能把表格清空。
    vi.mocked(feishuApps.overview).mockResolvedValueOnce(overview({ versions: { online: null, under_review: null } }))
    await wrapper.get('[data-test="bot-save"]').trigger('click')
    await flushPromises()
    await wrapper.get('[data-test="bot-save"]').trigger('click')
    await flushPromises()
    expect(feishuApps.updateBot).toHaveBeenCalledTimes(3)
    expect(sentBot().menus.map(menu => menu.name)).toEqual(['文档', '周报'])

    // 版本真的变了（别处发布了新菜单）就换成新的。
    vi.mocked(feishuApps.overview).mockResolvedValue(withMenus([{ name: '新菜单', pc_url: 'https://doc.example.com', mobile_url: 'https://doc.example.com' }]))
    await wrapper.get('[data-test="bot-save"]').trigger('click')
    await flushPromises()
    const names = wrapper.findAll('[data-test="menu-table"] input[maxlength="60"]').map(input => (input.element as HTMLInputElement).value)
    expect(names).toEqual(['新菜单'])
    wrapper.unmount()
  })

  it('sends the welcome text only when it was filled in', async () => {
    vi.mocked(feishuApps.overview).mockResolvedValue(overview())
    vi.mocked(feishuApps.updateBot).mockResolvedValue({ ok: true, publish_required: true })
    const wrapper = mountPanel()
    await flushPromises()
    // 平台读不到现有说明：留空表示不修改，由占位文字告诉用户，提交 null。
    const welcome = wrapper.get(`input[placeholder="${i18n.global.t('feishuApp.getStartedPlaceholder')}"]`)
    await wrapper.get('[data-test="bot-save"]').trigger('click')
    await flushPromises()
    expect(sentBot().get_started_desc).toBeNull()
    await welcome.setValue(' 直接提问 ')
    await wrapper.get('[data-test="bot-save"]').trigger('click')
    await flushPromises()
    expect(sentBot().get_started_desc).toBe('直接提问')
    wrapper.unmount()
  })

  it('lets the menu be turned off while a hidden row is incomplete', async () => {
    vi.mocked(feishuApps.overview).mockResolvedValue(withMenus([{ name: '' }]))
    vi.mocked(feishuApps.updateBot).mockResolvedValue({ ok: true, publish_required: true })
    const wrapper = mountPanel()
    await flushPromises()
    await wrapper.get('[data-test="menu-enabled"] input').setValue(false)
    await wrapper.get('[data-test="bot-save"]').trigger('click')
    await flushPromises()
    expect(ElMessage.error).not.toHaveBeenCalled()
    expect(sentBot()).toMatchObject({ menu_enabled: false, menus: [] })
    wrapper.unmount()
  })

  it('creates slash commands without requiring a release', async () => {
    vi.mocked(feishuApps.overview).mockResolvedValue(overview())
    vi.mocked(feishuApps.createCommand).mockResolvedValue({ command_id: '10' })
    const wrapper = mountPanel()
    await flushPromises()
    await wrapper.get('[data-test="command-add"]').trigger('click')
    await flushPromises()
    const name = document.querySelector('input[data-test="command-name"]') as HTMLInputElement
    name.value = 'weekly'
    name.dispatchEvent(new Event('input'))
    const description = document.querySelector('input[data-test="command-description"]') as HTMLInputElement
    description.value = '生成周报'
    description.dispatchEvent(new Event('input'))
    ;(document.querySelector('[data-test="command-save"]') as HTMLButtonElement).click()
    await flushPromises()
    expect(feishuApps.createCommand).toHaveBeenCalledWith('b1', { command: 'weekly', description: '生成周报', icon_key: 'skill_outlined' })

    // 老机器人可一键补齐 CoreMan 内置指令，完成后刷新列表。
    vi.mocked(feishuApps.addDefaultCommands).mockResolvedValue({ created: ['new', 'sessions'] })
    const reloads = vi.mocked(feishuApps.overview).mock.calls.length
    await wrapper.get('[data-test="command-defaults"]').trigger('click')
    await flushPromises()
    expect(feishuApps.addDefaultCommands).toHaveBeenCalledWith('b1')
    expect(ElMessage.success).toHaveBeenCalledWith(i18n.global.t('feishuApp.defaultCommandsAdded', { commands: '/new /sessions' }))
    expect(vi.mocked(feishuApps.overview).mock.calls.length).toBe(reloads + 1)
    wrapper.unmount()
  })

  it('explains when slash commands or the app cannot be read', async () => {
    vi.mocked(feishuApps.overview).mockResolvedValue(overview({ errors: { app: 99991672, grants: null, versions: null, slash_commands: 99991672 }, slash_commands: null }))
    const wrapper = mountPanel()
    await flushPromises()
    expect(wrapper.text()).toContain(i18n.global.t('feishuApp.appReadError', { code: 99991672 }))
    expect(wrapper.text()).toContain(i18n.global.t('feishuApp.commandsError', { code: 99991672 }))
    expect(wrapper.find('[data-test="command-add"]').exists()).toBe(false)
    wrapper.unmount()

    // 凭证无效时读不到应用：不报「缺少全部权限」，也不展示注定失败的修改表单。
    vi.mocked(feishuApps.overview).mockResolvedValue(overview({ app: null, scopes: [], missing_scopes: { tenant: [], user: [] }, pending_grants: [], errors: { app: 10003, grants: 10003, versions: null, slash_commands: 10003 }, slash_commands: null }))
    const broken = mountPanel()
    await flushPromises()
    expect(broken.get('[data-test="app-error"]').text()).toContain(i18n.global.t('feishuApp.appCredentialError', { code: 10003 }))
    for (const section of ['feishu-app-permissions', 'feishu-app-profile', 'feishu-app-bot', 'feishu-app-commands', 'feishu-app-publish']) {
      expect(broken.find(`[data-test="${section}"]`).exists(), section).toBe(false)
    }
    expect(broken.find('[data-test="feishu-app-update"]').exists()).toBe(true)
    broken.unmount()
  })

  it('blocks menu editing when the current menus could not be read, until a retry succeeds', async () => {
    vi.mocked(feishuApps.overview).mockResolvedValueOnce(overview({
      versions: { online: null, under_review: null },
      errors: { app: null, grants: null, versions: 99991400, slash_commands: null },
    }))
    vi.mocked(feishuApps.updateBot).mockResolvedValue({ ok: true, publish_required: true })
    const wrapper = mountPanel()
    await flushPromises()
    const panel = wrapper.get('[data-test="feishu-app-bot"]')
    expect(panel.find('[data-test="bot-save"]').exists()).toBe(false)
    expect(panel.text()).toContain('99991400')

    vi.mocked(feishuApps.overview).mockResolvedValue(overview())
    await panel.get('.cm-state button').trigger('click')
    await flushPromises()
    await wrapper.get('[data-test="bot-save"]').trigger('click')
    await flushPromises()
    expect(feishuApps.updateBot).toHaveBeenCalledWith('b1', expect.objectContaining({
      menu_enabled: true, menus: [expect.objectContaining({ menu_id: 'm1', name: '文档' })],
    }))
    wrapper.unmount()
  })

  it('does not let half-filled menus block saving once the menu is switched off and hidden', async () => {
    vi.mocked(feishuApps.overview).mockResolvedValue(overview())
    vi.mocked(feishuApps.updateBot).mockReset().mockResolvedValue({ ok: true, publish_required: true })
    const error = vi.spyOn(ElMessage, 'error').mockReturnValue({ close: () => {} })
    const wrapper = mountPanel()
    await flushPromises()
    await wrapper.get('[data-test="menu-add"]').trigger('click')
    await wrapper.get('[data-test="menu-enabled"] input').setValue(false)
    await wrapper.get('[data-test="bot-save"]').trigger('click')
    await flushPromises()
    expect(error).not.toHaveBeenCalled()
    expect(feishuApps.updateBot).toHaveBeenCalledWith('b1', expect.objectContaining({ menu_enabled: false, menus: [] }))
    error.mockRestore()
    wrapper.unmount()
  })
})
