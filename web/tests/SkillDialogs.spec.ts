import { type DOMWrapper, flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import ElementPlus, { ElMessage, ElMessageBox } from 'element-plus'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

vi.mock('@/stores/auth', () => ({ useAuthStore: () => ({ user: { role: 'platform_admin' } }) }))
vi.mock('@/api/skills', () => ({
  skills: {
    save: vi.fn(), sourceSave: vi.fn(), presetSave: vi.fn(), localInstall: vi.fn(), envExports: vi.fn(),
    mcpLoginStart: vi.fn(), mcpLoginComplete: vi.fn(),
    mcpPool: vi.fn(), mcpPoolSet: vi.fn(), mcpPoolLoginStart: vi.fn(), mcpPoolLoginComplete: vi.fn(), mcpPoolAccount: vi.fn(), mcpPoolRemove: vi.fn(),
  },
}))

import { skills, type Installed, type McpPool, type McpPoolAccount, type Preset, type Skill, type SkillInput, type Source } from '@/api/skills'
import McpAuthorizeDialog from '@/components/skills/McpAuthorizeDialog.vue'
import SkillEditorDialog from '@/components/skills/SkillEditorDialog.vue'
import SkillLocalInstallDialog from '@/components/skills/SkillLocalInstallDialog.vue'
import SkillMcpPoolDialog from '@/components/skills/SkillMcpPoolDialog.vue'
import SkillPresetDialog from '@/components/skills/SkillPresetDialog.vue'
import SkillSourceDialog from '@/components/skills/SkillSourceDialog.vue'
import { i18n } from '@/i18n'

const t = (key: string, params: Record<string, unknown> = {}) => i18n.global.t(key, params)

const SOURCES: Source[] = [{ id: 'tools', key: 'tools', label: 'Tools', git_url: 'https://example.com/tools.git', categories: {}, sort_order: 0, version: 3, has_access_token: true }]
const PRESETS: Preset[] = [
  { group_key: 'db_orders', label: '订单库', vars: {}, tags: [], version: 1 },
  { group_key: 'db_users', label: '用户库', vars: {}, tags: [], version: 1 },
]
const CONTENT: SkillInput = {
  name: 'demo-query', source_id: 'tools', description: '查数', category: null, security_level: 'public', version: '1.0',
  env_groups: [], selectable_env_groups: {}, data_sources: null, default_data_source: null, doris_enabled_groups: [], user_env_vars: {},
  install_type: 'git', external_repo_url: null, mcp_oauth: false, security_prompt_template: null, enabled: true,
}
const SKILL: Skill = { ...CONTENT, id: 's1', revision: 4, has_mcp_config: false }

let wrapper: VueWrapper
const global = { plugins: [ElementPlus, i18n] }
const errors = () => vi.mocked(ElMessage.error).mock.calls.map(([message]) => message)
const buttonIn = (root: Pick<DOMWrapper<Element>, 'findAll'>, label: string) => root.findAll('button').find((b) => b.text() === label)!
/** 弹窗主体；destroy-on-close 的弹窗关上后这里面就空了。 */
const dialog = () => wrapper.findComponent({ name: 'ElDialog' })
const isOpen = () => dialog().props('modelValue') as boolean
async function press(label: string) {
  await buttonIn(dialog(), label).trigger('click')
  await flushPromises()
}
/** 按表单项的标签找输入框或下拉。 */
const item = (label: string) => wrapper.findAllComponents({ name: 'ElFormItem' }).find((i) => i.props('label') === label)!
const pick = async (label: string, value: unknown) => {
  const select = item(label).findComponent({ name: 'ElSelect' })
  select.vm.$emit('update:modelValue', value)
  select.vm.$emit('change', value)
  await flushPromises()
}

beforeEach(() => {
  for (const fn of Object.values(skills)) vi.mocked(fn as () => unknown).mockReset()
  vi.spyOn(ElMessage, 'success').mockReturnValue({ close: () => {} })
  vi.spyOn(ElMessage, 'info').mockReturnValue({ close: () => {} })
  vi.spyOn(ElMessage, 'error').mockReturnValue({ close: () => {} })
})
afterEach(() => {
  wrapper.unmount()
  document.body.innerHTML = ''
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
})

describe('SkillEditorDialog', () => {
  beforeEach(() => {
    wrapper = mount(SkillEditorDialog, { props: { sources: SOURCES, presets: PRESETS }, global, attachTo: document.body }) as VueWrapper
  })
  async function open(row: Skill | null) {
    ;(wrapper.vm as unknown as { open: (row: Skill | null, source: string) => void }).open(row, 'tools')
    await flushPromises()
  }
  const input = (label: string) => item(label).get('input, textarea')
  const sent = () => vi.mocked(skills.save).mock.calls.slice(-1)[0]!
  const save = () => press(t('common.save'))

  async function newStaticMcp(config: string) {
    await open(null)
    await input(t('skillEditor.skillName')).setValue('demo-mcp')
    await wrapper.get('input[value="mcp"]').setValue(true)
    await input(t('skill.mcpConfig')).setValue(config)
  }

  it('sends the static MCP configuration as the JSON object that was typed', async () => {
    vi.mocked(skills.save).mockResolvedValue(SKILL)
    await newStaticMcp(' {"type": "http", "url": "https://example.com/mcp"} ')
    await save()
    expect(sent()[0]).toBeNull()
    expect(sent()[1]).toMatchObject({
      name: 'demo-mcp', source_id: 'tools', install_type: 'mcp', mcp_oauth: false, mcp_sso: null,
      mcp_config: { type: 'http', url: 'https://example.com/mcp' },
    })
    expect(isOpen()).toBe(false)
    expect(wrapper.emitted('saved')).toHaveLength(1)
  })

  it('replaces the stored configuration when a new one is typed for an existing MCP', async () => {
    vi.mocked(skills.save).mockResolvedValue(SKILL)
    const row: Skill = { ...SKILL, install_type: 'mcp', has_mcp_config: true }
    await open(row)
    expect(input(t('skill.mcpConfig')).attributes('placeholder')).toBe(t('skill.preserveConfig'))
    await input(t('skill.mcpConfig')).setValue('{"command": "demo"}')
    await save()
    expect(sent()[0]).toEqual(row)
    expect(sent()[1].mcp_config).toEqual({ command: 'demo' })
  })

  it('refuses a broken MCP configuration and keeps it for correction', async () => {
    await newStaticMcp('{"type": "http",')
    await save()
    expect(errors()).toHaveLength(1)
    expect(skills.save).not.toHaveBeenCalled()
    expect(isOpen()).toBe(true)
    expect((input(t('skill.mcpConfig')).element as HTMLTextAreaElement).value).toBe('{"type": "http",')
    expect(wrapper.emitted('saved')).toBeUndefined()
  })

  it('does not carry an abandoned MCP configuration into the next skill', async () => {
    await newStaticMcp('{"token": "typed-for-another-skill"}')
    await press(t('common.cancel'))
    await open({ ...SKILL, install_type: 'mcp', has_mcp_config: true })
    expect((input(t('skill.mcpConfig')).element as HTMLTextAreaElement).value).toBe('')
  })

  it.each([
    { to: 'a Git skill', input: 'input[value="git"]', body: { install_type: 'git', mcp_oauth: false } },
    { to: 'OAuth', input: 'input[value="oauth"]', body: { install_type: 'mcp', mcp_oauth: true } },
  ])('goes by the type chosen last when a delegated MCP is changed to $to', async ({ input: choice, body }) => {
    vi.mocked(skills.save).mockResolvedValue(SKILL)
    await open({ ...SKILL, install_type: 'mcp', mcp_sso: { url: 'https://example.com/mcp', audience: 'mcp' } })
    await wrapper.get(choice).setValue(true)
    await save()
    expect(sent()[1]).toMatchObject({ ...body, mcp_sso: null, mcp_config: null })
  })

  it('leaves out a typed static configuration once another type was chosen', async () => {
    vi.mocked(skills.save).mockResolvedValue(SKILL)
    await newStaticMcp('{"token": "typed-before-changing-my-mind"}')
    await wrapper.get('input[value="sso"]').setValue(true)
    await input(t('infra.mcpUrl')).setValue('https://example.com/mcp')
    await input(t('skillEditor.ssoAudience')).setValue('mcp')
    await save()
    expect(sent()[1]).toMatchObject({ mcp_oauth: false, mcp_sso: { url: 'https://example.com/mcp', audience: 'mcp' }, mcp_config: null })

    await newStaticMcp('{"token": "typed-before-changing-my-mind"}')
    await wrapper.get('input[value="git"]').setValue(true)
    await save()
    expect(sent()[1]).toMatchObject({ install_type: 'git', mcp_config: null })
  })

  it('drops the data source choices when the data source is cleared', async () => {
    vi.mocked(skills.save).mockResolvedValue(SKILL)
    await open({ ...SKILL, data_sources: { mysql: 'MySQL', doris: 'Doris' }, default_data_source: 'mysql' })
    await pick(t('skill.dataSource'), null)
    expect(item(t('skill.dorisGroups'))).toBeUndefined()
    await save()
    expect(sent()[1]).toMatchObject({ data_sources: null, default_data_source: null })
  })

  it('saves selectable databases with their labels and the fields users have to fill in', async () => {
    vi.mocked(skills.save).mockResolvedValue(SKILL)
    await open(SKILL)
    await pick(t('skill.selectableGroups'), ['db_orders', 'db_archive'])
    await pick(t('skill.dataSource'), 'mysql')
    await pick(t('skill.dorisGroups'), ['db_orders'])
    await press(t('skillEditor.addField'))
    await press(t('skillEditor.addField'))
    const [dropped, field] = wrapper.findAll('.user-field')
    await dropped!.get('input').setValue('OLD_KEY')
    const [key, label, hint] = field!.findAll('input')
    await key!.setValue('API_KEY')
    await label!.setValue('接口密钥')
    await hint!.setValue('在个人中心生成')
    await field!.get('input[type="checkbox"]').setValue(true)
    await buttonIn(dropped!, t('common.delete')).trigger('click')
    await save()
    expect(sent()[1]).toMatchObject({
      // 预设里有的用预设名称，手工新增的标识没有名称，就用标识本身。
      selectable_env_groups: { db_orders: '订单库', db_archive: 'db_archive' },
      data_sources: { mysql: 'MySQL', doris: 'Doris' }, default_data_source: 'mysql', doris_enabled_groups: ['db_orders'],
      user_env_vars: { API_KEY: { label: '接口密钥', placeholder: '在个人中心生成', required: true } },
      mcp_config: null,
    })
  })

  it('returns databases and user fields unchanged when an existing skill is saved untouched', async () => {
    vi.mocked(skills.save).mockResolvedValue(SKILL)
    const content: SkillInput = {
      ...CONTENT, env_groups: ['db_users'],
      selectable_env_groups: { db_orders: '订单库（只读）', db_archive: '归档库' }, data_sources: { mysql: 'MySQL', doris: 'Doris' }, default_data_source: 'doris',
      doris_enabled_groups: ['db_archive'], user_env_vars: { API_KEY: { label: '接口密钥', placeholder: '在个人中心生成', required: true } },
    }
    const row: Skill = { ...SKILL, ...content }
    await open(row)
    // 配过数据库的技能打开就展开这一段，免得以为没配。
    expect(wrapper.get('.el-collapse-item').classes()).toContain('is-active')
    await save()
    expect(sent()[0]).toEqual(row)
    expect(sent()[1]).toEqual({ ...content, mcp_sso: null, mcp_config: null })
    await open(SKILL)
    expect(wrapper.get('.el-collapse-item').classes()).not.toContain('is-active')
    expect(wrapper.findAll('.user-field')).toHaveLength(0)
  })

  it('rejects two user fields with the same key instead of dropping one of them', async () => {
    await open({ ...SKILL, user_env_vars: { API_KEY: { label: '旧密钥', placeholder: '', required: true } } })
    await press(t('skillEditor.addField'))
    await wrapper.findAll('.user-field')[1]!.get('input').setValue('API_KEY')
    await save()
    expect(errors()).toEqual([t('skill.duplicateKey')])
    expect(skills.save).not.toHaveBeenCalled()
  })

  it.each([
    { what: 'the name', row: { ...SKILL, name: ' ' }, message: 'skillEditor.requiredBasics' },
    { what: 'the source', row: { ...SKILL, source_id: '' }, message: 'skillEditor.requiredBasics' },
    { what: 'the delegated MCP address', row: { ...SKILL, install_type: 'mcp' as const, mcp_sso: { url: '', audience: 'mcp' } }, message: 'skillEditor.ssoRequired' },
    { what: 'the delegated MCP audience', row: { ...SKILL, install_type: 'mcp' as const, mcp_sso: { url: 'https://example.com/mcp', audience: '' } }, message: 'skillEditor.ssoRequired' },
  ])('asks for $what before saving', async ({ row, message }) => {
    await open(row)
    await save()
    expect(errors()).toEqual([t(message)])
    expect(skills.save).not.toHaveBeenCalled()
  })

  it('keeps the form open and usable when the save is rejected', async () => {
    vi.mocked(skills.save).mockRejectedValue(new Error('技能标识已存在'))
    await open(SKILL)
    await input(t('skillEditor.skillName')).setValue('taken')
    await save()
    expect(errors()).toEqual(['技能标识已存在'])
    expect(isOpen()).toBe(true)
    expect((input(t('skillEditor.skillName')).element as HTMLInputElement).value).toBe('taken')
    expect(buttonIn(dialog(), t('common.save')).classes()).not.toContain('is-loading')
  })
})

describe('SkillSourceDialog', () => {
  async function open(row: Source) {
    wrapper = mount(SkillSourceDialog, { global, attachTo: document.body }) as VueWrapper
    ;(wrapper.vm as unknown as { open: (row: Source) => void }).open(row)
    await flushPromises()
  }
  const token = () => wrapper.get<HTMLInputElement>('input[autocomplete="new-password"]')

  it('removes the stored access token when asked to, and never sends a new one along', async () => {
    vi.mocked(skills.sourceSave).mockResolvedValue(SOURCES[0]!)
    await open(SOURCES[0]!)
    await token().setValue('typed-by-mistake')
    await wrapper.get('input[type="checkbox"]').setValue(true)
    expect(token().element.disabled).toBe(true)
    await press(t('skillEditor.saveSource'))
    expect(vi.mocked(skills.sourceSave).mock.calls).toEqual([[SOURCES[0], expect.objectContaining({ key: 'tools', remove_access_token: true, access_token: '' })]])
    expect(isOpen()).toBe(false)
    expect(wrapper.emitted('saved')).toHaveLength(1)
  })

  it('offers removal only when a token is stored', async () => {
    await open({ ...SOURCES[0]!, has_access_token: false })
    expect(wrapper.find('input[type="checkbox"]').exists()).toBe(false)
    expect(token().attributes('placeholder')).toBe(t('skillEditor.tokenPlaceholder'))
  })

  it('does not carry an abandoned removal over to the next source', async () => {
    vi.mocked(skills.sourceSave).mockResolvedValue(SOURCES[0]!)
    await open(SOURCES[0]!)
    await wrapper.get('input[type="checkbox"]').setValue(true)
    await press(t('common.cancel'))
    const next = { ...SOURCES[0]!, id: 'docs', key: 'docs' }
    ;(wrapper.vm as unknown as { open: (row: Source) => void }).open(next)
    await flushPromises()
    await press(t('skillEditor.saveSource'))
    // 带过去的话，另一个来源的令牌会在用户没勾选时被删掉。
    expect(vi.mocked(skills.sourceSave).mock.calls).toEqual([[next, expect.objectContaining({ key: 'docs', remove_access_token: false })]])
  })

  it('reports a rejected save and keeps the dialog open', async () => {
    vi.mocked(skills.sourceSave).mockRejectedValue(new Error('来源标识已存在'))
    await open(SOURCES[0]!)
    await press(t('skillEditor.saveSource'))
    expect(errors()).toEqual(['来源标识已存在'])
    expect(isOpen()).toBe(true)
    expect(buttonIn(dialog(), t('skillEditor.saveSource')).classes()).not.toContain('is-loading')
    expect(wrapper.emitted('saved')).toBeUndefined()
  })
})

describe('SkillPresetDialog', () => {
  it.each([
    { what: 'the key', key: ' ', label: '订单库' },
    { what: 'the name', key: 'db_orders', label: ' ' },
  ])('asks for $what of a new preset before sending', async ({ key, label }) => {
    vi.mocked(skills.presetSave).mockResolvedValue(PRESETS[0]!)
    wrapper = mount(SkillPresetDialog, { global, attachTo: document.body }) as VueWrapper
    ;(wrapper.vm as unknown as { open: (row: Preset | null) => void }).open(null)
    await flushPromises()
    await item(t('common.name')).get('input').setValue(label)
    await item(t('infra.key')).get('input').setValue(key)
    await press(t('common.save'))
    expect(errors()).toEqual([t('skillEditor.presetRequired')])
    expect(skills.presetSave).not.toHaveBeenCalled()
    expect(isOpen()).toBe(true)

    await item(t('common.name')).get('input').setValue('订单库')
    await item(t('infra.key')).get('input').setValue('db_orders')
    await press(t('common.save'))
    expect(skills.presetSave).toHaveBeenCalledWith(expect.objectContaining({ group_key: 'db_orders', label: '订单库', version: 0 }))
    expect(isOpen()).toBe(false)
    expect(wrapper.emitted('saved')).toHaveLength(1)
  })
})

describe('McpAuthorizeDialog', () => {
  const INSTALLED = { skill_id: 's3', name: 'demo-design', mcp_oauth: true } as Installed
  async function open() {
    wrapper = mount(McpAuthorizeDialog, { props: { botId: 'b1' }, global, attachTo: document.body }) as VueWrapper
    void (wrapper.vm as unknown as { open: (row: Installed) => Promise<void> }).open(INSTALLED)
    await flushPromises()
  }

  it('says why no authorization address came back and closes the empty dialog', async () => {
    vi.mocked(skills.mcpLoginStart).mockRejectedValue(new Error('运行时节点不在线'))
    await open()
    expect(errors()).toEqual(['运行时节点不在线'])
    expect(isOpen()).toBe(false)
    expect(wrapper.emitted('authorized')).toBeUndefined()
  })

  it('starts over for the next skill after an unfinished authorization', async () => {
    vi.mocked(skills.mcpLoginStart).mockResolvedValue({ session_id: 'session-1', authorization_url: 'https://example.com/oauth?state=x', expires_in: 600 })
    await open()
    await wrapper.get('textarea[data-test="mcp-callback"]').setValue('http://127.0.0.1:5000/callback?code=c')
    await press(t('common.cancel'))

    vi.mocked(skills.mcpLoginStart).mockResolvedValue({ session_id: 'session-2', authorization_url: 'https://example.com/oauth?state=y', expires_in: 600 })
    void (wrapper.vm as unknown as { open: (row: Installed) => Promise<void> }).open({ ...INSTALLED, skill_id: 's4' })
    await flushPromises()
    expect(skills.mcpLoginStart).toHaveBeenLastCalledWith('b1', 's4')
    expect(wrapper.get('[data-test="mcp-open"]').attributes('href')).toBe('https://example.com/oauth?state=y')
    expect(wrapper.get<HTMLTextAreaElement>('textarea[data-test="mcp-callback"]').element.value).toBe('')
    expect(wrapper.get<HTMLButtonElement>('[data-test="mcp-complete"]').element.disabled).toBe(true)
  })

  it('keeps the pasted callback after a rejected completion so it can be sent again', async () => {
    vi.mocked(skills.mcpLoginStart).mockResolvedValue({ session_id: 'session-1', authorization_url: 'https://example.com/oauth?state=x', expires_in: 600 })
    vi.mocked(skills.mcpLoginComplete).mockRejectedValueOnce(new Error('回调地址不匹配')).mockResolvedValueOnce(undefined as never)
    await open()
    const callback = wrapper.get<HTMLTextAreaElement>('textarea[data-test="mcp-callback"]')
    await callback.setValue('http://127.0.0.1:5000/callback?code=c')
    const complete = wrapper.get<HTMLButtonElement>('[data-test="mcp-complete"]')
    await complete.trigger('click')
    await flushPromises()
    expect(errors()).toEqual(['回调地址不匹配'])
    expect(ElMessage.success).not.toHaveBeenCalled()
    expect(isOpen()).toBe(true)
    expect(callback.element.value).toBe('http://127.0.0.1:5000/callback?code=c')
    expect(wrapper.emitted('authorized')).toBeUndefined()

    expect(complete.element.disabled).toBe(false)
    await complete.trigger('click')
    await flushPromises()
    const sent = ['b1', 's3', { session_id: 'session-1', callback_url: 'http://127.0.0.1:5000/callback?code=c' }]
    expect(vi.mocked(skills.mcpLoginComplete).mock.calls).toEqual([sent, sent])
    expect(ElMessage.success).toHaveBeenCalledWith(t('skillEditor.mcpDone'))
    expect(isOpen()).toBe(false)
    expect(wrapper.emitted('authorized')).toHaveLength(1)
  })
})

describe('SkillLocalInstallDialog', () => {
  const COMMAND = "curl -fsSL 'https://example.com/api/skill-install/abc' | sh"
  async function open(stubs = {}) {
    wrapper = mount(SkillLocalInstallDialog, { global: { ...global, stubs }, attachTo: document.body }) as VueWrapper
    void (wrapper.vm as unknown as { open: (row: Skill) => Promise<void> }).open(SKILL)
    await flushPromises()
  }
  const command = () => wrapper.find<HTMLTextAreaElement>('textarea[data-test="local-install-command"]')
  const exported = () => wrapper.find<HTMLTextAreaElement>('textarea[data-test="env-export-text"]')
  const clipboard = (writeText: ReturnType<typeof vi.fn>) => vi.stubGlobal('navigator', { ...navigator, clipboard: { writeText } })

  beforeEach(() => {
    vi.mocked(skills.localInstall).mockResolvedValue({ command: COMMAND, expires_at: '2026-10-15T10:30:00Z' })
    vi.mocked(skills.envExports).mockResolvedValue({ text: "export API_KEY='plain'\n" })
  })

  it('copies the install command and the exports exactly as shown', async () => {
    const writeText = vi.fn().mockResolvedValue(undefined)
    clipboard(writeText)
    await open()
    await wrapper.get('[data-test="local-install-copy"]').trigger('click')
    await flushPromises()
    await press(t('skillEditor.envExportShow'))
    await press(t('skillEditor.copyExports'))
    expect(writeText.mock.calls).toEqual([[COMMAND], ["export API_KEY='plain'\n"]])
    expect(vi.mocked(ElMessage.success).mock.calls).toEqual([[t('common.copied')], [t('common.copied')]])
    expect(ElMessage.info).not.toHaveBeenCalled()
  })

  it('asks to copy by hand when the browser denies the clipboard', async () => {
    clipboard(vi.fn().mockRejectedValue(new Error('denied')))
    await open()
    await wrapper.get('[data-test="local-install-copy"]').trigger('click')
    await flushPromises()
    expect(ElMessage.success).not.toHaveBeenCalled()
    expect(ElMessage.info).toHaveBeenCalledWith(t('skillEditor.copyManually'))
    expect(command().element.value).toBe(COMMAND)
  })

  it('does not issue a command for a disabled skill and says so', async () => {
    wrapper = mount(SkillLocalInstallDialog, { global, attachTo: document.body }) as VueWrapper
    void (wrapper.vm as unknown as { open: (row: Skill) => Promise<void> }).open({ ...SKILL, enabled: false })
    await flushPromises()
    expect(skills.localInstall).not.toHaveBeenCalled()
    expect(dialog().text()).toContain(t('skillEditor.localInstallDisabled'))
    expect(command().exists()).toBe(false)
  })

  it('says why no command could be generated instead of loading forever', async () => {
    vi.mocked(skills.localInstall).mockRejectedValue(new Error('技能包还没有同步'))
    await open()
    expect(errors()).toEqual(['技能包还没有同步'])
    expect(command().exists()).toBe(false)
    expect(wrapper.find('.loading').exists()).toBe(false)
  })

  it('says why the exports could not be shown and allows another try', async () => {
    vi.mocked(skills.envExports).mockRejectedValueOnce(new Error('没有权限查看明文'))
    await open()
    await press(t('skillEditor.envExportShow'))
    expect(errors()).toEqual(['没有权限查看明文'])
    expect(exported().exists()).toBe(false)
    await press(t('skillEditor.envExportShow'))
    expect(exported().element.value).toContain("export API_KEY='plain'")
  })

  it('forgets the command and the plain-text variables once closed', async () => {
    // 弹窗在收起动画结束后才算关上，默认的动画替身不会发这个事件。
    await open({ transition: false })
    await press(t('skillEditor.envExportShow'))
    const state = wrapper.vm as unknown as { command: string; exports: string }
    expect([state.command, state.exports]).toEqual([COMMAND, "export API_KEY='plain'\n"])
    await press(t('common.close'))
    // 明文和带临时凭证的命令不该在关窗后还留在页面内存里。
    await vi.waitFor(() => expect([state.command, state.exports]).toEqual(['', '']))
  })
})

describe('SkillMcpPoolDialog', () => {
  const POOLED: Skill = { ...SKILL, name: 'demo-design', install_type: 'mcp', mcp_oauth: true }
  const ACCOUNT: McpPoolAccount = {
    id: 'a1', label: '设计1', enabled: true, status: 'active', cooling_until: null, usage_today: 3, limited_today: 0, last_limited_at: null,
    last_used_at: null, last_error: null, authorized_by: '王', authorized_at: '2026-12-11T00:00:00Z',
  }
  const pool = (over: Partial<McpPool> = {}): McpPool => ({ enabled: true, poolable: true, accounts: [ACCOUNT, { ...ACCOUNT, id: 'a2', label: '设计2' }], ...over })
  async function open(current: McpPool) {
    vi.mocked(skills.mcpPool).mockResolvedValue(current)
    wrapper = mount(SkillMcpPoolDialog, { global, attachTo: document.body }) as VueWrapper
    void (wrapper.vm as unknown as { open: (row: Skill) => Promise<void> }).open(POOLED)
    await flushPromises()
  }
  const poolSwitch = () => wrapper.get('[data-test="mcp-pool-switch"]')
  const flip = async (target: Pick<DOMWrapper<Element>, 'get'>) => {
    await target.get('input').trigger('change')
    await flushPromises()
  }
  const account = (label: string) => wrapper.findAll('[data-test="mcp-pool-accounts"] tbody tr').find((row) => row.text().includes(label))!

  it.each([
    { turn: 'on', before: false, message: 'skillEditor.mcpPoolOnConfirm' },
    { turn: 'off', before: true, message: 'skillEditor.mcpPoolOffConfirm' },
  ])('turns the pool $turn only after confirmation', async ({ before, message }) => {
    const confirm = vi.spyOn(ElMessageBox, 'confirm').mockRejectedValueOnce('cancel')
    await open(pool({ enabled: before }))
    const listed = () => wrapper.find('[data-test="mcp-pool-accounts"]').exists()
    expect(listed()).toBe(before)
    await flip(poolSwitch())
    expect(confirm.mock.calls[0]![0]).toBe(t(message))
    expect(skills.mcpPoolSet).not.toHaveBeenCalled()
    expect(listed()).toBe(before)

    confirm.mockResolvedValue('confirm' as never)
    let finish: (value: McpPool) => void = () => {}
    vi.mocked(skills.mcpPoolSet).mockImplementation(() => new Promise((resolve) => { finish = resolve }))
    await flip(poolSwitch())
    expect(poolSwitch().find('.is-loading').exists()).toBe(true)
    finish(pool({ enabled: !before }))
    await flushPromises()
    expect(poolSwitch().find('.is-loading').exists()).toBe(false)
    expect(vi.mocked(skills.mcpPoolSet).mock.calls).toEqual([['s1', !before]])
    expect(ElMessage.success).toHaveBeenCalledWith(t('common.saved'))
    expect(listed()).toBe(!before)
  })

  it('cannot be turned on for a skill that does not support it, but can still be turned off', async () => {
    await open(pool({ enabled: false, poolable: false }))
    expect(poolSwitch().classes()).toContain('is-disabled')
    wrapper.unmount()
    await open(pool({ enabled: true, poolable: false }))
    expect(poolSwitch().classes()).not.toContain('is-disabled')
  })

  it('pauses and resumes exactly the account that was switched', async () => {
    await open(pool())
    vi.mocked(skills.mcpPoolAccount).mockResolvedValueOnce(pool({ accounts: [ACCOUNT, { ...ACCOUNT, id: 'a2', label: '设计2', enabled: false }] }))
    await flip(account('设计2'))
    expect(skills.mcpPoolAccount).toHaveBeenLastCalledWith('s1', 'a2', { enabled: false })
    expect(account('设计2').text()).toContain(t('skillEditor.mcpPoolPaused'))
    expect(account('设计1').text()).toContain(t('skillEditor.mcpPoolActive'))
    vi.mocked(skills.mcpPoolAccount).mockResolvedValueOnce(pool())
    await flip(account('设计2'))
    expect(skills.mcpPoolAccount).toHaveBeenLastCalledWith('s1', 'a2', { enabled: true })
    expect(account('设计2').text()).toContain(t('skillEditor.mcpPoolActive'))
  })

  it('renames an account with what was typed, and leaves it alone when cancelled', async () => {
    const prompt = vi.spyOn(ElMessageBox, 'prompt').mockRejectedValueOnce('cancel')
    await open(pool())
    await buttonIn(account('设计1'), t('common.edit')).trigger('click')
    await flushPromises()
    const options = prompt.mock.calls[0]![2] as { inputValue: string; inputPattern: RegExp }
    expect(options.inputValue).toBe('设计1')
    // 名称不能改成空白。
    expect([options.inputPattern.test('  '), options.inputPattern.test('设计组')]).toEqual([false, true])
    expect(skills.mcpPoolAccount).not.toHaveBeenCalled()

    prompt.mockResolvedValue({ value: ' 设计组 ', action: 'confirm' } as never)
    vi.mocked(skills.mcpPoolAccount).mockResolvedValue(pool({ accounts: [{ ...ACCOUNT, label: '设计组' }] }))
    await buttonIn(account('设计1'), t('common.edit')).trigger('click')
    await flushPromises()
    expect(vi.mocked(skills.mcpPoolAccount).mock.calls).toEqual([['s1', 'a1', { label: '设计组' }]])
    expect(account('设计组').exists()).toBe(true)
  })

  it('removes an account only after confirmation', async () => {
    const confirm = vi.spyOn(ElMessageBox, 'confirm').mockRejectedValueOnce('cancel')
    vi.mocked(skills.mcpPoolRemove).mockResolvedValue(pool({ accounts: [ACCOUNT] }))
    await open(pool())
    await buttonIn(account('设计2'), t('common.delete')).trigger('click')
    await flushPromises()
    expect(confirm.mock.calls[0]![0]).toBe(t('skillEditor.mcpPoolRemoveConfirm', { name: '设计2' }))
    expect(skills.mcpPoolRemove).not.toHaveBeenCalled()

    confirm.mockResolvedValue('confirm' as never)
    await buttonIn(account('设计2'), t('common.delete')).trigger('click')
    await flushPromises()
    expect(vi.mocked(skills.mcpPoolRemove).mock.calls).toEqual([['s1', 'a2']])
    expect(account('设计2')).toBeUndefined()
    expect(account('设计1')).toBeDefined()
  })

  it('reports each failed change, keeps the real state and unlocks the controls', async () => {
    vi.spyOn(ElMessageBox, 'confirm').mockResolvedValue('confirm' as never)
    vi.spyOn(ElMessageBox, 'prompt').mockResolvedValue({ value: '设计组', action: 'confirm' } as never)
    vi.mocked(skills.mcpPoolAccount).mockRejectedValueOnce(new Error('停用失败')).mockRejectedValueOnce(new Error('改名失败'))
    vi.mocked(skills.mcpPoolRemove).mockRejectedValue(new Error('移除失败'))
    vi.mocked(skills.mcpPoolSet).mockRejectedValue(new Error('关闭失败'))
    await open(pool())
    await flip(account('设计1'))
    await buttonIn(account('设计1'), t('common.edit')).trigger('click')
    await flushPromises()
    await buttonIn(account('设计1'), t('common.delete')).trigger('click')
    await flushPromises()
    await flip(poolSwitch())
    expect(errors()).toEqual(['停用失败', '改名失败', '移除失败', '关闭失败'])
    expect(ElMessage.success).not.toHaveBeenCalled()
    expect(account('设计1').text()).toContain(t('skillEditor.mcpPoolActive'))
    expect(account('设计1').get('.el-switch').classes()).toContain('is-checked')
    expect(buttonIn(account('设计1'), t('common.delete')).attributes('disabled')).toBeUndefined()
  })

  it('closes with the reason when the pool cannot be read', async () => {
    vi.mocked(skills.mcpPool).mockRejectedValue(new Error('没有权限管理账号池'))
    wrapper = mount(SkillMcpPoolDialog, { global, attachTo: document.body }) as VueWrapper
    void (wrapper.vm as unknown as { open: (row: Skill) => Promise<void> }).open(POOLED)
    await flushPromises()
    expect(errors()).toEqual(['没有权限管理账号池'])
    expect(isOpen()).toBe(false)
  })

  it('starts over after an unfinished login, also when another skill is opened', async () => {
    vi.mocked(skills.mcpPoolLoginStart).mockResolvedValue({ login_id: 'login-1', authorization_url: 'https://example.com/oauth', expires_in: 600 })
    await open(pool())
    const add = async () => {
      await wrapper.get('[data-test="mcp-pool-add"]').trigger('click')
      await flushPromises()
    }
    const typed = () => ['callback', 'label'].map((name) => {
      const node = wrapper.get(`[data-test="mcp-pool-${name}"]`)
      return (node.element.matches('input, textarea') ? node : node.get('input, textarea')) as DOMWrapper<HTMLInputElement>
    })
    const fill = async () => { for (const node of typed()) await node.setValue('上次填的') }
    await add()
    await fill()
    await press(t('common.cancel'))
    await add()
    expect(typed().map((node) => node.element.value)).toEqual(['', ''])

    await fill()
    dialog().vm.$emit('update:modelValue', false)
    await flushPromises()
    let load: (value: McpPool) => void = () => {}
    vi.mocked(skills.mcpPool).mockImplementation(() => new Promise((resolve) => { load = resolve }))
    void (wrapper.vm as unknown as { open: (row: Skill) => Promise<void> }).open({ ...POOLED, id: 's2' })
    await flushPromises()
    // 新技能的账号还没读到时，不能先列着上一个技能的。
    expect(wrapper.find('[data-test="mcp-pool-accounts"]').exists()).toBe(false)
    load(pool({ accounts: [] }))
    await flushPromises()
    expect(account('设计1')).toBeUndefined()
    await add()
    expect(skills.mcpPoolLoginStart).toHaveBeenLastCalledWith('s2')
    expect(typed().map((node) => node.element.value)).toEqual(['', ''])
  })

  it('offers adding again after the login could not start or could not be completed', async () => {
    await open(pool())
    vi.mocked(skills.mcpPoolLoginStart).mockRejectedValueOnce(new Error('没有可用节点'))
    await wrapper.get('[data-test="mcp-pool-add"]').trigger('click')
    await flushPromises()
    expect(errors()).toEqual(['没有可用节点'])
    expect(wrapper.find('[data-test="mcp-pool-add"]').exists()).toBe(true)

    vi.mocked(skills.mcpPoolLoginStart).mockResolvedValue({ login_id: 'login-1', authorization_url: 'https://example.com/oauth', expires_in: 600 })
    vi.mocked(skills.mcpPoolLoginComplete).mockRejectedValue(new Error('授权已过期'))
    await wrapper.get('[data-test="mcp-pool-add"]').trigger('click')
    await flushPromises()
    const callback = wrapper.get<HTMLTextAreaElement>('textarea[data-test="mcp-pool-callback"]')
    await callback.setValue('http://localhost:1/callback?code=c')
    await wrapper.get('[data-test="mcp-pool-complete"]').trigger('click')
    await flushPromises()
    expect(errors()).toEqual(['没有可用节点', '授权已过期'])
    expect(callback.element.value).toBe('http://localhost:1/callback?code=c')
    expect(wrapper.get('[data-test="mcp-pool-complete"]').classes()).not.toContain('is-loading')
  })
})
