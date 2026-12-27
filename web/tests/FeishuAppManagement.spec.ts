import { type DOMWrapper, flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import ElementPlus, { ElMessage, ElMessageBox } from 'element-plus'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

vi.mock('qrcode', () => ({ default: { toDataURL: vi.fn().mockResolvedValue('data:image/png;base64,qr') } }))
vi.mock('@/api/admin', () => ({ departments: { tree: vi.fn() }, users: { list: vi.fn() } }))
vi.mock('@/api/feishuApps', () => ({
  feishuApps: {
    overview: vi.fn(), updateBase: vi.fn(), uploadAvatar: vi.fn(), updateBot: vi.fn(), updateVisibility: vi.fn(), visibility: vi.fn(),
    publish: vi.fn(), applyScopes: vi.fn(), createCommand: vi.fn(), updateCommand: vi.fn(), deleteCommand: vi.fn(), addDefaultCommands: vi.fn(),
    startRegistration: vi.fn(), registration: vi.fn(), cancelRegistration: vi.fn(),
  },
}))

import { departments } from '@/api/admin'
import {
  feishuApps,
  type FeishuAppOverview,
  type FeishuAppVersion,
  type FeishuMenu,
  type FeishuSlashCommand,
  type FeishuVisibility,
} from '@/api/feishuApps'
import FeishuAppPanel from '@/components/feishuApp/FeishuAppPanel.vue'
import FeishuAppVisibility from '@/components/feishuApp/FeishuAppVisibility.vue'
import FeishuRegistrationDialog from '@/components/feishuApp/FeishuRegistrationDialog.vue'
import UserPicker from '@/components/UserPicker.vue'
import { i18n } from '@/i18n'

const t = (key: string, params: Record<string, unknown> = {}) => i18n.global.t(key, params)

const MENU: FeishuMenu = { menu_id: 'm1', parent_menu_id: null, name: '文档', kind: 'link', pc_url: 'https://example.com/doc', mobile_url: 'https://example.com/doc', event_key: null, sort: 0 }
const COMMAND: FeishuSlashCommand = { command_id: '9', command: 'report', description: '日报', icon_key: 'robot_outlined', update_time: null }

function version(name: string, menus: FeishuMenu[], over: Partial<NonNullable<FeishuAppVersion['bot']>> = {}): FeishuAppVersion {
  return {
    version_id: `oav_${name}`, version: name, status: 1, create_time: null, publish_time: '1758000000', remark: null, update_remark: null,
    visibility: null, events: [], bot: { menu_enabled: true, menu_display_strategy: 1, menus, ...over },
  }
}

function overview(over: Partial<FeishuAppOverview> = {}, menus: FeishuMenu[] = [MENU]): FeishuAppOverview {
  return {
    app_id: 'cli_1',
    app: { app_id: 'cli_1', name: '销售助手', description: '卖货', avatar_url: null, status: 1, create_source: null, primary_language: 'zh_cn', help_use: null, online_version_id: 'oav_1', under_review: false },
    scopes: [],
    missing_scopes: { tenant: [], user: [] },
    pending_grants: [],
    personal_levels: { messages_readonly: true, all_except_send: true, all: true, no_messages: true },
    personal_connections: 0,
    versions: { online: version('1.0.2', menus), under_review: null },
    slash_commands: [COMMAND],
    errors: { app: null, grants: null, versions: null, slash_commands: null },
    origin: { one_click: false },
    employee: { name: '销售助手', description: '负责销售问答' },
    next_version: '1.0.3',
    console_url: 'https://example.com/app/cli_1',
    ...over,
  }
}

function granted(over: Partial<Extract<FeishuVisibility, { permission: 'granted' }>> = {}): FeishuVisibility {
  return {
    permission: 'granted', platform_app: '飞书登录', via: 'platform', visible_to_all: false,
    users: [{ feishu_id: 'fs_1', id: 'u1', display_name: '张三', login_name: 'zhangsan' }],
    departments: [
      { feishu_id: 'D1', id: 'd1', name: '销售部', path: '/D1' },
      { feishu_id: 'D9', id: null, name: null, path: null },
    ],
    groups: [], invisible: { users: [], departments: [], groups: [] },
    ...over,
  }
}

const mounted: VueWrapper[] = []
function track<T extends VueWrapper>(wrapper: T): T {
  mounted.push(wrapper)
  return wrapper
}

async function openPanel(data = overview()) {
  vi.mocked(feishuApps.overview).mockResolvedValue(data)
  const wrapper = track(mount(FeishuAppPanel, { props: { botId: 'b1' }, global: { plugins: [ElementPlus, i18n] }, attachTo: document.body }))
  await flushPromises()
  return wrapper
}

const errors = () => vi.mocked(ElMessage.error).mock.calls.map(([message]) => message)
const buttonIn = (row: Pick<DOMWrapper<Element>, 'findAll'>, label: string) => row.findAll('button').find((b) => b.text() === label)!

beforeEach(() => {
  for (const fn of Object.values(feishuApps)) vi.mocked(fn as () => unknown).mockReset()
  vi.mocked(departments.tree).mockReset().mockResolvedValue([])
  vi.mocked(feishuApps.visibility).mockResolvedValue({ permission: 'missing', platform_app: null, via: null })
  vi.spyOn(ElMessage, 'success').mockReturnValue({ close: () => {} })
  vi.spyOn(ElMessage, 'error').mockReturnValue({ close: () => {} })
})
afterEach(() => {
  // 弹窗和下拉都挂在 body 上：断言失败的用例也要卸掉，免得下一条点到旧的。
  mounted.splice(0).forEach((wrapper) => wrapper.unmount())
  document.body.innerHTML = ''
  vi.restoreAllMocks()
})

describe('Feishu bot menus', () => {
  type Panel = Awaited<ReturnType<typeof openPanel>>
  const section = (panel: Panel) => panel.get('[data-test="feishu-app-bot"]')
  const rows = (panel: Panel) => section(panel).findAll('[data-test="menu-table"] tbody tr')
  const names = (panel: Panel) => rows(panel).map((row) => (row.get('input[maxlength="60"]').element as HTMLInputElement).value)
  /** 每行两个下拉：先是类型，再是上级菜单。 */
  const select = (panel: Panel, index: number, which: 'kind' | 'parent') =>
    (section(panel).get('[data-test="menu-table"]').findAllComponents({ name: 'ElSelect' }) as VueWrapper[])[index * 2 + (which === 'kind' ? 0 : 1)]!
  const options = (panel: Panel, index: number, which: 'kind' | 'parent') =>
    select(panel, index, which).findAllComponents({ name: 'ElOption' })
  async function choose(panel: Panel, index: number, which: 'kind' | 'parent', label: string) {
    await options(panel, index, which).find((o) => o.props('label') === label)!.trigger('click')
    await flushPromises()
  }
  const setName = (panel: Panel, index: number, value: string) => rows(panel)[index]!.get('input[maxlength="60"]').setValue(value)
  const setUrl = (panel: Panel, index: number, value: string) => rows(panel)[index]!.get('input[placeholder="https://"]').setValue(value)
  async function save(panel: Panel) {
    await section(panel).get('[data-test="bot-save"]').trigger('click')
    await flushPromises()
  }
  const sent = () => vi.mocked(feishuApps.updateBot).mock.calls.slice(-1)[0]![1]

  const PARENT: FeishuMenu = { ...MENU, menu_id: 'p1', name: '更多', kind: 'submenu', pc_url: null, mobile_url: null }
  const CHILD: FeishuMenu = { ...MENU, menu_id: 'c1', parent_menu_id: 'p1', name: '周报' }

  it('adds a parent and a child, and sends the tree as laid out in the table', async () => {
    vi.mocked(feishuApps.updateBot).mockResolvedValue({ ok: true, publish_required: true })
    const panel = await openPanel()
    const add = section(panel).get('[data-test="menu-add"]')
    await add.trigger('click')
    await add.trigger('click')
    await setName(panel, 1, ' 更多 ')
    await choose(panel, 1, 'kind', t('feishuApp.menuKinds.submenu'))
    await setName(panel, 2, '周报')
    await setUrl(panel, 2, 'https://example.com/weekly')
    // 只有「展开子菜单」能当上级，普通链接菜单不在候选里。
    expect(options(panel, 2, 'parent').map((o) => o.props('label').trim())).toEqual(['更多'])
    await options(panel, 2, 'parent')[0]!.trigger('click')
    await save(panel)

    const menus = sent().menus
    expect(menus.map((m) => [m.name, m.kind, m.pc_url, m.mobile_url, m.sort])).toEqual([
      ['文档', 'link', 'https://example.com/doc', 'https://example.com/doc', 0],
      ['更多', 'submenu', null, null, 1],
      ['周报', 'link', 'https://example.com/weekly', 'https://example.com/weekly', 2],
    ])
    expect(menus.map((m) => m.parent_menu_id)).toEqual([null, null, menus[1]!.menu_id])
    expect(new Set(menus.map((m) => m.menu_id)).size).toBe(3)
    expect(feishuApps.overview).toHaveBeenCalledTimes(2)
  })

  it('removes the children together with their parent, but only its own', async () => {
    vi.mocked(feishuApps.updateBot).mockResolvedValue({ ok: true, publish_required: true })
    const other = { ...PARENT, menu_id: 'p2', name: '工具' }
    const panel = await openPanel(overview({}, [MENU, PARENT, CHILD, other, { ...CHILD, menu_id: 'c2', parent_menu_id: 'p2', name: '日历' }]))
    await buttonIn(rows(panel)[1]!, t('common.delete')).trigger('click')
    expect(names(panel)).toEqual(['文档', '工具', '日历'])
    await buttonIn(rows(panel)[0]!, t('common.delete')).trigger('click')
    expect(names(panel)).toEqual(['工具', '日历'])
    await save(panel)
    expect(sent().menus.map((m) => [m.menu_id, m.parent_menu_id, m.sort])).toEqual([['p2', null, 0], ['c2', 'p2', 1]])
  })

  it('moves the children to the top level when their parent stops being a submenu', async () => {
    vi.mocked(feishuApps.updateBot).mockResolvedValue({ ok: true, publish_required: true })
    const panel = await openPanel(overview({}, [PARENT, CHILD, { ...PARENT, menu_id: 'p2', name: '工具' }, { ...CHILD, menu_id: 'c2', parent_menu_id: 'p2' }]))
    await choose(panel, 0, 'kind', t('feishuApp.menuKinds.message'))
    await save(panel)
    expect(sent().menus.map((m) => [m.menu_id, m.kind, m.parent_menu_id])).toEqual([
      ['p1', 'message', null], ['c1', 'link', null], ['p2', 'submenu', null], ['c2', 'link', 'p2'],
    ])
  })

  it('moves a child out of its parent when it becomes a submenu itself, since only two levels are allowed', async () => {
    vi.mocked(feishuApps.updateBot).mockResolvedValue({ ok: true, publish_required: true })
    const panel = await openPanel(overview({}, [PARENT, CHILD]))
    await choose(panel, 1, 'kind', t('feishuApp.menuKinds.submenu'))
    await save(panel)
    expect(sent().menus.map((m) => [m.menu_id, m.kind, m.parent_menu_id, m.pc_url])).toEqual([['p1', 'submenu', null, null], ['c1', 'submenu', null, null]])
  })

  it('drops the leftovers of the previous type when a menu changes type', async () => {
    vi.mocked(feishuApps.updateBot).mockResolvedValue({ ok: true, publish_required: true })
    const panel = await openPanel(overview({}, [MENU, { ...MENU, menu_id: 'e1', name: '打卡', kind: 'event', pc_url: null, mobile_url: null, event_key: 'check_in' }]))
    await choose(panel, 0, 'kind', t('feishuApp.menuKinds.message'))
    await choose(panel, 1, 'kind', t('feishuApp.menuKinds.link'))
    await setUrl(panel, 1, 'https://example.com/check-in')
    await save(panel)
    expect(sent().menus.map((m) => [m.kind, m.pc_url, m.mobile_url, m.event_key])).toEqual([
      ['message', null, null, null],
      ['link', 'https://example.com/check-in', 'https://example.com/check-in', null],
    ])
  })

  it.each([
    { what: 'no menu at all', menus: [], message: 'feishuApp.menuEmpty' },
    { what: 'a blank name', menus: [{ ...PARENT, name: '  ' }], message: 'feishuApp.menuNameRequired' },
    { what: 'a link that is not https', menus: [{ ...MENU, pc_url: 'http://example.com/doc' }], message: 'feishuApp.menuLinkRequired' },
    { what: 'an event without a key', menus: [{ ...MENU, kind: 'event' as const, pc_url: null, mobile_url: null }], message: 'feishuApp.menuEventRequired' },
  ])('explains $what instead of sending it', async ({ menus, message }) => {
    const panel = await openPanel(overview({}, menus))
    await save(panel)
    expect(errors()).toEqual([t(message)])
    expect(feishuApps.updateBot).not.toHaveBeenCalled()
  })

  it('saves the welcome text and a switched-off menu without asking for menus', async () => {
    vi.mocked(feishuApps.updateBot).mockResolvedValue({ ok: true, publish_required: true })
    const data = overview()
    const panel = await openPanel({ ...data, versions: { ...data.versions, online: version('1.0.2', [], { menu_display_strategy: 2 }) } })
    await section(panel).get('input[maxlength="64"]').setValue(' 有问题随时问我 ')
    await section(panel).get('[data-test="menu-enabled"]').trigger('click')
    expect(section(panel).find('[data-test="menu-table"]').exists()).toBe(false)
    await save(panel)
    expect(errors()).toEqual([])
    expect(sent()).toEqual({ language: 'zh_cn', get_started_desc: '有问题随时问我', menu_enabled: false, menu_display_strategy: 2, menus: [] })
  })

  it('shows why saving failed and keeps the edited menus', async () => {
    vi.mocked(feishuApps.updateBot).mockRejectedValue(new Error('飞书认为参数不合法'))
    const panel = await openPanel()
    await setName(panel, 0, '新文档')
    await save(panel)
    expect(errors()).toEqual(['飞书认为参数不合法'])
    expect(ElMessage.success).not.toHaveBeenCalled()
    expect(names(panel)).toEqual(['新文档'])
    expect(section(panel).get('[data-test="bot-save"]').classes()).not.toContain('is-loading')
  })

  it('shows the menus of the version under review rather than the older online ones', async () => {
    const data = overview()
    const panel = await openPanel({
      ...data,
      app: { ...data.app!, under_review: true },
      versions: { ...data.versions, under_review: version('1.0.3', [{ ...MENU, name: '刚提交的菜单' }]) },
    })
    expect(names(panel)).toEqual(['刚提交的菜单'])
  })
})

describe('Feishu slash commands', () => {
  const field = (name: string) => document.querySelector<HTMLInputElement>(`input[data-test="${name}"]`)!
  async function type(name: string, value: string) {
    field(name).value = value
    field(name).dispatchEvent(new Event('input'))
    await flushPromises()
  }
  async function submit() {
    document.querySelector<HTMLButtonElement>('[data-test="command-save"]')!.click()
    await flushPromises()
  }

  it('edits the description of an existing command without touching its name', async () => {
    vi.mocked(feishuApps.updateCommand).mockResolvedValue({ ok: true })
    const panel = await openPanel()
    await buttonIn(panel.get('[data-test="feishu-app-commands"] tbody tr'), t('common.edit')).trigger('click')
    await flushPromises()
    expect(field('command-name').value).toBe('report')
    expect(field('command-name').disabled).toBe(true)
    await type('command-description', ' 每日汇总 ')
    vi.mocked(feishuApps.overview).mockResolvedValue(overview({ slash_commands: [{ ...COMMAND, description: '每日汇总' }] }))
    await submit()
    expect(feishuApps.updateCommand).toHaveBeenCalledWith('b1', '9', { description: '每日汇总', icon_key: 'robot_outlined' })
    expect(feishuApps.createCommand).not.toHaveBeenCalled()
    expect(panel.get('[data-test="feishu-app-commands"]').text()).toContain('每日汇总')
  })

  it('starts blank when a command is added after another one was opened for editing', async () => {
    vi.mocked(feishuApps.createCommand).mockResolvedValue({ command_id: '10' })
    const panel = await openPanel()
    await buttonIn(panel.get('[data-test="feishu-app-commands"] tbody tr'), t('common.edit')).trigger('click')
    await flushPromises()
    await panel.get('[data-test="command-add"]').trigger('click')
    await flushPromises()
    expect([field('command-name').value, field('command-description').value]).toEqual(['', ''])
    expect(field('command-name').disabled).toBe(false)
    await type('command-name', 'daily')
    await type('command-description', '生成日报')
    await submit()
    expect(vi.mocked(feishuApps.createCommand).mock.calls).toEqual([['b1', { command: 'daily', description: '生成日报', icon_key: 'skill_outlined' }]])
    expect(feishuApps.updateCommand).not.toHaveBeenCalled()
  })

  it.each([
    { what: 'an unsupported character', command: '日报', description: '生成日报' },
    { what: 'a space', command: 'daily report', description: '生成日报' },
    { what: 'a blank description', command: 'daily', description: '  ' },
  ])('rejects $what before sending', async ({ command, description }) => {
    const panel = await openPanel()
    await panel.get('[data-test="command-add"]').trigger('click')
    await flushPromises()
    await type('command-name', command)
    await type('command-description', description)
    await submit()
    expect(errors()).toEqual([t('feishuApp.commandInvalid')])
    expect(feishuApps.createCommand).not.toHaveBeenCalled()
    // 留在弹窗里继续改，不用重填。
    expect(field('command-name').value).toBe(command)
  })

  it('deletes only after confirmation and refreshes the list', async () => {
    vi.mocked(feishuApps.deleteCommand).mockResolvedValue({ ok: true })
    const confirm = vi.spyOn(ElMessageBox, 'confirm').mockRejectedValueOnce('cancel')
    const panel = await openPanel()
    const list = panel.get('[data-test="feishu-app-commands"]')
    await buttonIn(list.get('tbody tr'), t('common.delete')).trigger('click')
    await flushPromises()
    expect(confirm.mock.calls[0]![0]).toBe(t('feishuApp.commandDeleteConfirm', { command: 'report' }))
    expect(feishuApps.deleteCommand).not.toHaveBeenCalled()

    confirm.mockResolvedValue('confirm' as never)
    vi.mocked(feishuApps.overview).mockResolvedValue(overview({ slash_commands: [] }))
    await buttonIn(list.get('tbody tr'), t('common.delete')).trigger('click')
    await flushPromises()
    expect(feishuApps.deleteCommand).toHaveBeenCalledWith('b1', '9')
    expect(list.text()).not.toContain('/report')
  })

  it('reports a failed save or delete instead of claiming success', async () => {
    vi.mocked(feishuApps.updateCommand).mockRejectedValue(new Error('指令已被删除'))
    vi.mocked(feishuApps.deleteCommand).mockRejectedValue(new Error('请求过于频繁'))
    vi.spyOn(ElMessageBox, 'confirm').mockResolvedValue('confirm' as never)
    const panel = await openPanel()
    const row = panel.get('[data-test="feishu-app-commands"] tbody tr')
    await buttonIn(row, t('common.delete')).trigger('click')
    await flushPromises()
    await buttonIn(row, t('common.edit')).trigger('click')
    await flushPromises()
    await submit()
    expect(errors()).toEqual(['请求过于频繁', '指令已被删除'])
    expect(ElMessage.success).not.toHaveBeenCalled()
    expect(document.querySelector('[data-test="command-save"]')!.classList.contains('is-loading')).toBe(false)
  })
})

describe('Feishu app avatar', () => {
  /** 按浏览器的行为模拟文件框：清空 value 会一并清掉已选文件。 */
  function pick(panel: Awaited<ReturnType<typeof openPanel>>, file: File) {
    const input = panel.get('input[data-test="avatar-input"]')
    let files = [file]
    Object.defineProperty(input.element, 'files', { configurable: true, get: () => files })
    Object.defineProperty(input.element, 'value', { configurable: true, get: () => files[0]?.name ?? '', set: () => { files = [] } })
    return input
  }
  const image = (type: string, size = 1024) => new File([new Uint8Array(size)], 'avatar', { type })

  it('opens the file picker, uploads the chosen image and shows the new one', async () => {
    vi.mocked(feishuApps.uploadAvatar).mockResolvedValue({ avatar_url: 'https://example.com/new.png', publish_required: true })
    const panel = await openPanel()
    const file = image('image/png', 2 * 1024 * 1024)
    const input = pick(panel, file)
    const chooser = vi.spyOn(input.element as HTMLInputElement, 'click').mockImplementation(() => {})
    await buttonIn(panel.get('[data-test="feishu-app-profile"]'), t('feishuApp.uploadAvatar')).trigger('click')
    expect(chooser).toHaveBeenCalledTimes(1)

    const app = { ...overview().app!, avatar_url: 'https://example.com/new.png' }
    vi.mocked(feishuApps.overview).mockResolvedValue(overview({ app }))
    await input.trigger('change')
    await flushPromises()
    expect(vi.mocked(feishuApps.uploadAvatar).mock.calls).toEqual([['b1', file]])
    expect(ElMessage.success).toHaveBeenCalledWith(t('feishuApp.savedPublish'))
    expect(panel.get('[data-test="feishu-app-profile"] img').attributes('src')).toBe('https://example.com/new.png')
    // 文件框要清空，否则改完再选同一个文件浏览器不会触发上传。
    expect((input.element as HTMLInputElement).files).toHaveLength(0)
  })

  it.each([
    { what: 'an unsupported format', file: image('image/gif') },
    { what: 'an image over 2 MB', file: image('image/jpeg', 2 * 1024 * 1024 + 1) },
  ])('refuses $what without uploading', async ({ file }) => {
    const panel = await openPanel()
    await pick(panel, file).trigger('change')
    await flushPromises()
    expect(errors()).toEqual([t('feishuApp.avatarInvalid')])
    expect(feishuApps.uploadAvatar).not.toHaveBeenCalled()
  })

  it('reports a failed upload and can be retried', async () => {
    vi.mocked(feishuApps.uploadAvatar).mockRejectedValue(new Error('图标不在飞书支持的范围内'))
    const panel = await openPanel()
    await pick(panel, image('image/jpeg')).trigger('change')
    await flushPromises()
    expect(errors()).toEqual(['图标不在飞书支持的范围内'])
    expect(ElMessage.success).not.toHaveBeenCalled()
    expect(buttonIn(panel.get('[data-test="feishu-app-profile"]'), t('feishuApp.uploadAvatar')).classes()).not.toContain('is-loading')
  })
})

describe('Feishu app scan and publish', () => {
  it('re-reads the app and its availability after the scan added permissions', async () => {
    const data = overview({ missing_scopes: { tenant: ['im:chat:readonly'], user: [] } })
    vi.mocked(feishuApps.startRegistration).mockResolvedValue({
      id: 'reg1', purpose: 'update', status: 'consumed', bot_id: 'b1', app_id: 'cli_1', url: null, expires_at: '', retry_after: null, error: null, created_at: null, reused: false,
    })
    const panel = await openPanel(data)
    expect(panel.find('[data-test="missing-scopes"]').exists()).toBe(true)
    vi.mocked(feishuApps.overview).mockResolvedValue(overview())
    vi.mocked(feishuApps.visibility).mockResolvedValue(granted())
    await panel.get('[data-test="visibility-scan"]').trigger('click')
    await flushPromises()
    expect(feishuApps.startRegistration).toHaveBeenCalledWith({ purpose: 'update', bot_id: 'b1', visibility: true })
    expect(ElMessage.success).toHaveBeenCalledWith(t('feishuApp.updated'))
    expect(panel.findComponent(FeishuRegistrationDialog).props('visible')).toBe(false)
    // 不用刷新页面：缺权限的提示消失，可用范围换成刚读到的名单。
    expect(panel.find('[data-test="missing-scopes"]').exists()).toBe(false)
    expect(panel.find('[data-test="visibility-scan"]').exists()).toBe(false)
    expect(panel.get('[data-test="visibility-user"]').text()).toBe('张三 (zhangsan)')
  })

  it('asks for the availability permissions only when the scan starts from the availability section', async () => {
    vi.mocked(feishuApps.startRegistration).mockResolvedValue({
      id: 'reg1', purpose: 'update', status: 'pending', bot_id: 'b1', app_id: null, url: 'https://example.com/scan', expires_at: '', retry_after: 600, error: null, created_at: null, reused: false,
    })
    const panel = await openPanel()
    await panel.get('[data-test="visibility-scan"]').trigger('click')
    await flushPromises()
    panel.findComponent(FeishuRegistrationDialog).findComponent({ name: 'ElDialog' }).vm.$emit('close')
    await flushPromises()
    await panel.get('[data-test="feishu-app-update"]').trigger('click')
    await flushPromises()
    expect(vi.mocked(feishuApps.startRegistration).mock.calls).toEqual([
      [{ purpose: 'update', bot_id: 'b1', visibility: true }],
      [{ purpose: 'update', bot_id: 'b1' }],
    ])
  })

  it('publishes once however often the button is pressed, then clears the changelog and suggests the next version', async () => {
    let finish: (result: { version_id: string; version: string }) => void = () => {}
    vi.mocked(feishuApps.publish).mockImplementation(() => new Promise((resolve) => { finish = resolve }))
    const panel = await openPanel()
    const changelog = panel.get<HTMLTextAreaElement>('textarea[data-test="publish-changelog"]')
    await changelog.setValue('更新菜单')
    await panel.get('[data-test="publish-submit"]').trigger('click')
    await panel.get('[data-test="publish-submit"]').trigger('click')
    expect(feishuApps.publish).toHaveBeenCalledTimes(1)
    vi.mocked(feishuApps.overview).mockResolvedValue(overview({ next_version: '1.0.4' }))
    finish({ version_id: 'oav_2', version: '1.0.3' })
    await flushPromises()
    expect(ElMessage.success).toHaveBeenCalledWith(t('feishuApp.published', { version: '1.0.3' }))
    expect(changelog.element.value).toBe('')
    expect(panel.get<HTMLInputElement>('input[data-test="publish-version"]').element.value).toBe('1.0.4')
  })

  it.each(['version', 'changelog', 'remark'])('asks for the %s before publishing', async (missing) => {
    const panel = await openPanel()
    const form = panel.get('[data-test="feishu-app-publish"]')
    const [changelog, remark] = form.findAll('textarea')
    await form.get('input[data-test="publish-version"]').setValue(missing === 'version' ? '' : '1.0.3')
    await changelog!.setValue(missing === 'changelog' ? ' ' : '更新菜单')
    await remark!.setValue(missing === 'remark' ? ' ' : '例行更新')
    await form.get('[data-test="publish-submit"]').trigger('click')
    await flushPromises()
    expect(errors()).toEqual([t('feishuApp.publishRequired')])
    expect(feishuApps.publish).not.toHaveBeenCalled()
  })

  it('reports a rejected release and keeps what was typed for another try', async () => {
    vi.mocked(feishuApps.publish).mockRejectedValue(new Error('版本号须高于当前版本'))
    const panel = await openPanel()
    const changelog = panel.get('textarea[data-test="publish-changelog"]')
    await changelog.setValue('更新菜单')
    await panel.get('[data-test="publish-submit"]').trigger('click')
    await flushPromises()
    expect(errors()).toEqual(['版本号须高于当前版本'])
    expect(ElMessage.success).not.toHaveBeenCalled()
    expect((changelog.element as HTMLTextAreaElement).value).toBe('更新菜单')
    expect(panel.get('[data-test="publish-submit"]').classes()).not.toContain('is-loading')
  })

  it('shows why a refresh failed without losing the page, and clears it once a refresh works', async () => {
    const panel = await openPanel()
    const refresh = panel.findAll('button').find((b) => b.text() === t('feishuApp.refresh'))!
    vi.mocked(feishuApps.overview).mockRejectedValueOnce(new Error('请求过于频繁，请稍后再试'))
    await refresh.trigger('click')
    await flushPromises()
    expect(panel.text()).toContain('请求过于频繁，请稍后再试')
    expect(panel.text()).toContain('cli_1')
    await refresh.trigger('click')
    await flushPromises()
    expect(panel.text()).not.toContain('请求过于频繁，请稍后再试')
  })
})

describe('Feishu app availability changes', () => {
  async function openVisibility(state: FeishuVisibility) {
    vi.mocked(feishuApps.visibility).mockResolvedValue(state)
    const wrapper = track(mount(FeishuAppVisibility, { props: { botId: 'b1' }, global: { plugins: [ElementPlus, i18n] }, attachTo: document.body }))
    await flushPromises()
    return wrapper
  }
  type Visibility = Awaited<ReturnType<typeof openVisibility>>
  const users = (wrapper: Visibility) => wrapper.findComponent(UserPicker)
  const depts = (wrapper: Visibility) => wrapper.findComponent({ name: 'ElTreeSelect' })
  async function pick(wrapper: Visibility, userIds: string[], departmentIds: string[]) {
    users(wrapper).vm.$emit('update:modelValue', userIds)
    depts(wrapper).vm.$emit('update:modelValue', departmentIds)
    await flushPromises()
  }
  const press = async (wrapper: Visibility, name: string) => {
    await wrapper.get(`[data-test="${name}"]`).trigger('click')
    await flushPromises()
  }

  it('turns off company-wide access when the first people are chosen', async () => {
    vi.mocked(feishuApps.updateVisibility).mockResolvedValue(granted())
    const wrapper = await openVisibility(granted({ visible_to_all: true, users: [], departments: [] }))
    await press(wrapper, 'visibility-restrict')
    await pick(wrapper, ['u1'], [])
    await press(wrapper, 'visibility-add')
    // 只加人不关掉全员可见的话，应用仍对全公司开放。
    expect(vi.mocked(feishuApps.updateVisibility).mock.calls).toEqual([['b1', { add_user_ids: ['u1'], add_department_ids: [], visible_to_all: false }]])
    expect(wrapper.get('[data-test="visibility-current"]').text()).toContain(t('feishuApp.visibilitySome'))
    expect(wrapper.get('[data-test="visibility-user"]').text()).toBe('张三 (zhangsan)')

    // 之后再放开给全员，不会还停在「正在限制」的表单上。
    vi.spyOn(ElMessageBox, 'confirm').mockResolvedValue('confirm' as never)
    vi.mocked(feishuApps.updateVisibility).mockResolvedValue(granted({ visible_to_all: true, users: [], departments: [] }))
    await press(wrapper, 'visibility-open-all')
    expect(wrapper.find('[data-test="visibility-add"]').exists()).toBe(false)
    expect(wrapper.find('[data-test="visibility-restrict"]').exists()).toBe(true)
  })

  it('adds people and departments to a limited app and clears the pickers', async () => {
    vi.mocked(feishuApps.updateVisibility).mockResolvedValue(granted())
    const wrapper = await openVisibility(granted())
    await pick(wrapper, ['u2'], ['d2'])
    await press(wrapper, 'visibility-add')
    expect(vi.mocked(feishuApps.updateVisibility).mock.calls).toEqual([['b1', { add_user_ids: ['u2'], add_department_ids: ['d2'] }]])
    expect(ElMessage.success).toHaveBeenCalledWith(t('feishuApp.visibilitySaved'))
    expect(users(wrapper).props('modelValue')).toEqual([])
    expect(depts(wrapper).props('modelValue')).toEqual([])
    // 只选部门也算选了。
    await pick(wrapper, [], ['d3'])
    await press(wrapper, 'visibility-add')
    expect(feishuApps.updateVisibility).toHaveBeenLastCalledWith('b1', { add_user_ids: [], add_department_ids: ['d3'] })
  })

  it('keeps the selection when the change is rejected', async () => {
    vi.mocked(feishuApps.updateVisibility).mockRejectedValue(new Error('请检查所选人员与部门'))
    const wrapper = await openVisibility(granted({ visible_to_all: true, users: [], departments: [] }))
    await press(wrapper, 'visibility-restrict')
    await pick(wrapper, ['u1'], ['d1'])
    await press(wrapper, 'visibility-add')
    expect(errors()).toEqual(['请检查所选人员与部门'])
    expect(ElMessage.success).not.toHaveBeenCalled()
    expect(users(wrapper).props('modelValue')).toEqual(['u1'])
    expect(depts(wrapper).props('modelValue')).toEqual(['d1'])
    expect(wrapper.get('[data-test="visibility-current"]').text()).toContain(t('feishuApp.visibilityAll'))
    expect(wrapper.get('[data-test="visibility-add"]').classes()).not.toContain('is-loading')
  })

  it('leaves everyone-access untouched when limiting is cancelled', async () => {
    const wrapper = await openVisibility(granted({ visible_to_all: true, users: [], departments: [] }))
    await press(wrapper, 'visibility-restrict')
    await wrapper.findAll('.add-form button').find((b) => b.text() === t('common.cancel'))!.trigger('click')
    expect(wrapper.find('[data-test="visibility-add"]').exists()).toBe(false)
    expect(wrapper.find('[data-test="visibility-restrict"]').exists()).toBe(true)
    expect(feishuApps.updateVisibility).not.toHaveBeenCalled()
  })

  it.each([
    {
      what: 'opening to everyone', click: '[data-test="visibility-open-all"]', message: () => t('feishuApp.visibilityAllConfirm'),
      body: { visible_to_all: true }, after: granted({ visible_to_all: true }),
    },
    {
      what: 'removing a person', click: '[data-test="visibility-user"] .el-tag__close', message: () => t('feishuApp.visibilityRemoveConfirm', { name: '张三 (zhangsan)' }),
      body: { remove_user_ids: ['u1'] }, after: granted({ users: [] }),
    },
    {
      what: 'removing a department', click: '[data-test="visibility-dept"] .el-tag__close', message: () => t('feishuApp.visibilityRemoveConfirm', { name: '销售部' }),
      body: { remove_department_ids: ['d1'] }, after: granted({ departments: [] }),
    },
  ])('asks before $what and does nothing when declined', async ({ click, message, body, after }) => {
    vi.mocked(feishuApps.updateVisibility).mockResolvedValue(after)
    const confirm = vi.spyOn(ElMessageBox, 'confirm').mockRejectedValueOnce('cancel')
    const wrapper = await openVisibility(granted())
    await wrapper.get(click).trigger('click')
    await flushPromises()
    expect(confirm.mock.calls.map(([text]) => text)).toEqual([message()])
    expect(feishuApps.updateVisibility).not.toHaveBeenCalled()
    expect(wrapper.find(click).exists()).toBe(true)

    confirm.mockResolvedValue('confirm' as never)
    await wrapper.get(click).trigger('click')
    await flushPromises()
    expect(vi.mocked(feishuApps.updateVisibility).mock.calls).toEqual([['b1', body]])
    expect(wrapper.find(click).exists()).toBe(false)
  })

  it('offers no removal for people and departments the platform cannot identify', async () => {
    const wrapper = await openVisibility(granted({
      users: [{ feishu_id: 'fs_1', id: 'u1', display_name: '张三', login_name: null }, { feishu_id: 'fs_9', id: null, display_name: null, login_name: null }],
    }))
    const tags = (name: string) => wrapper.findAll(`[data-test="${name}"]`).map((tag) => [tag.text(), tag.find('.el-tag__close').exists()])
    expect(tags('visibility-user')).toEqual([['张三', true], [t('feishuApp.visibilityUnknownUser', { id: 'fs_9' }), false]])
    expect(tags('visibility-dept')).toEqual([['销售部', true], [t('feishuApp.visibilityUnknownDept', { id: 'D9' }), false]])
  })

  it('explains a failed read, and still works without a synced department tree', async () => {
    vi.mocked(feishuApps.visibility).mockRejectedValueOnce(new Error('飞书接口返回错误'))
    const broken = track(mount(FeishuAppVisibility, { props: { botId: 'b1' }, global: { plugins: [ElementPlus, i18n] } }))
    await flushPromises()
    expect(broken.get('.el-alert').text()).toContain('飞书接口返回错误')
    expect(broken.find('[data-test="visibility-add"]').exists()).toBe(false)

    vi.mocked(departments.tree).mockRejectedValue(new Error('没有同步通讯录'))
    vi.mocked(feishuApps.updateVisibility).mockResolvedValue(granted())
    const wrapper = await openVisibility(granted())
    expect(errors()).toEqual([])
    await pick(wrapper, ['u2'], [])
    await press(wrapper, 'visibility-add')
    expect(feishuApps.updateVisibility).toHaveBeenCalledWith('b1', { add_user_ids: ['u2'], add_department_ids: [] })
  })
})
