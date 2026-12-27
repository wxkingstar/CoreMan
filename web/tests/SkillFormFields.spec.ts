import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import ElementPlus, { ElMessage } from 'element-plus'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

vi.mock('@/stores/auth', () => ({ useAuthStore: () => ({ user: { role: 'platform_admin' } }) }))
vi.mock('@/api/skills', () => ({ skills: { save: vi.fn(), sourceSave: vi.fn(), presetSave: vi.fn(), localInstall: vi.fn(), envExports: vi.fn() } }))

import { skills, type Preset, type Skill, type Source } from '@/api/skills'
import SkillEditorDialog from '@/components/skills/SkillEditorDialog.vue'
import SkillLocalInstallDialog from '@/components/skills/SkillLocalInstallDialog.vue'
import SkillPresetDialog from '@/components/skills/SkillPresetDialog.vue'
import SkillSourceDialog from '@/components/skills/SkillSourceDialog.vue'
import { i18n } from '@/i18n'
import { choose, flip, item, pickRadio, press, type, typeAndLeave } from './helpers/formControls'

const t = i18n.global.t
const SOURCES: Source[] = [
  { id: 'tools', key: 'tools', label: '工具库', git_url: 'https://example.com/tools.git', git_username: 'reader', categories: { data: '数据' }, sort_order: 5, version: 3 },
  { id: 'extra', key: 'extra', label: '扩展库', git_url: null, categories: {}, sort_order: 0, version: 1 },
]
const PRESETS: Preset[] = [
  { group_key: 'db_orders', label: '订单库', vars: {}, tags: [], version: 1 },
  { group_key: 'db_users', label: '用户库', vars: {}, tags: [], version: 1 },
]
const CONTENT = {
  name: 'demo-query', source_id: 'extra', description: '查数', category: 'data', security_level: 'public' as const, version: '1.0',
  env_groups: ['db_users'], selectable_env_groups: {}, data_sources: null, default_data_source: null, doris_enabled_groups: [], user_env_vars: {},
  install_type: 'git' as const, external_repo_url: 'https://example.com/demo.git', mcp_oauth: false, security_prompt_template: null, enabled: true,
}
const SKILL: Skill = { ...CONTENT, id: 's1', revision: 4, has_mcp_config: false }

let wrapper: VueWrapper
const global = { plugins: [ElementPlus, i18n] }
async function show(component: unknown, props: Record<string, unknown>, ...args: unknown[]) {
  wrapper = mount(component as typeof SkillEditorDialog, { props: props as never, global, attachTo: document.body }) as unknown as VueWrapper
  await (wrapper.vm as unknown as { open: (...args: unknown[]) => unknown }).open(...args)
  await flushPromises()
}
const editor = (row: Skill | null) => show(SkillEditorDialog, { sources: SOURCES, presets: PRESETS }, row, 'tools')

beforeEach(() => {
  for (const fn of Object.values(skills)) vi.mocked(fn as () => unknown).mockReset().mockResolvedValue({})
  for (const kind of ['success', 'info', 'error'] as const) vi.spyOn(ElMessage, kind).mockReturnValue({ close: () => {} })
})
afterEach(() => {
  wrapper.unmount()
  document.body.innerHTML = ''
  vi.restoreAllMocks()
})

describe('skill editor', () => {
  it('creates a Git skill with every field that was filled in', async () => {
    await editor(null)
    await type(item(wrapper, t('skillEditor.skillName')), 'order-query')
    await choose(item(wrapper, t('skill.sources')), '扩展库')
    await type(item(wrapper, t('common.description')), '查订单')
    await type(item(wrapper, t('skill.packageVersion')), '1.2.0')
    await type(item(wrapper, t('skill.repositoryOverride')), 'https://example.com/orders.git')
    await pickRadio(item(wrapper, t('skill.security')), t('skill.internal'))
    await choose(item(wrapper, t('skillEditor.fixedPresets')), '订单库')
    await type(item(wrapper, t('skillEditor.defaultPolicy')), '只读')
    await flip(wrapper)
    await press(wrapper, t('common.save'))
    expect(vi.mocked(skills.save).mock.calls).toEqual([[null, {
      ...CONTENT, name: 'order-query', source_id: 'extra', description: '查订单', category: null, version: '1.2.0', external_repo_url: 'https://example.com/orders.git',
      security_level: 'internal', env_groups: ['db_orders'], security_prompt_template: '只读', enabled: true, mcp_sso: null, mcp_config: null,
    }]])
  })

  it('leaves a new skill public and unpublished unless told otherwise', async () => {
    await editor(null)
    await type(item(wrapper, t('skillEditor.skillName')), 'draft-query')
    await press(wrapper, t('common.save'))
    expect(skills.save).toHaveBeenCalledTimes(1)
    expect(vi.mocked(skills.save).mock.lastCall![1]).toMatchObject({
      name: 'draft-query', source_id: 'tools', security_level: 'public', enabled: false, version: null, external_repo_url: null, env_groups: [],
    })
  })

  it('makes an existing skill need approval without touching its other fields', async () => {
    await editor(SKILL)
    await pickRadio(item(wrapper, t('skill.security')), t('skill.internal'))
    await press(wrapper, t('common.save'))
    expect(vi.mocked(skills.save).mock.calls).toEqual([[SKILL, { ...CONTENT, security_level: 'internal', mcp_sso: null, mcp_config: null }]])
  })
})

describe('skill source form', () => {
  it('creates a source with every field that was filled in', async () => {
    await show(SkillSourceDialog, {}, null)
    await type(item(wrapper, t('common.name')), '团队技能')
    await type(item(wrapper, t('infra.key')), 'team-skills')
    await type(item(wrapper, t('skill.repository')), 'https://example.com/team.git')
    await type(item(wrapper, t('skillEditor.gitUsername')), ' robot ')
    await typeAndLeave(item(wrapper, t('infra.sortOrder')), '7')
    await press(wrapper, t('skillEditor.saveSource'))
    expect(vi.mocked(skills.sourceSave).mock.calls.map(([row]) => row)).toEqual([null])
    expect(vi.mocked(skills.sourceSave).mock.lastCall![1]).toMatchObject({
      key: 'team-skills', label: '团队技能', git_url: 'https://example.com/team.git', git_username: 'robot', categories: {}, sort_order: 7,
    })
  })

  it('keeps the repository and account when only the order changes', async () => {
    await show(SkillSourceDialog, {}, SOURCES[0])
    await typeAndLeave(item(wrapper, t('infra.sortOrder')), '9')
    await press(wrapper, t('skillEditor.saveSource'))
    expect(vi.mocked(skills.sourceSave).mock.lastCall![0]).toEqual(SOURCES[0])
    expect(vi.mocked(skills.sourceSave).mock.lastCall![1]).toMatchObject({
      key: 'tools', label: '工具库', git_url: 'https://example.com/tools.git', git_username: 'reader', categories: { data: '数据' }, sort_order: 9,
    })
  })

  it('keeps the order when only the name changes', async () => {
    await show(SkillSourceDialog, {}, SOURCES[0])
    await type(item(wrapper, t('common.name')), '新工具库')
    await press(wrapper, t('skillEditor.saveSource'))
    expect(vi.mocked(skills.sourceSave).mock.lastCall![1]).toMatchObject({ key: 'tools', label: '新工具库', sort_order: 5 })
  })
})

it('saves an environment preset from its save button', async () => {
  await show(SkillPresetDialog, {}, PRESETS[0])
  await type(item(wrapper, t('common.name')), '订单从库')
  await press(wrapper, t('common.save'))
  expect(vi.mocked(skills.presetSave).mock.calls).toEqual([[{ group_key: 'db_orders', label: '订单从库', vars: {}, tags: [], version: 1 }]])
})

it('exports the environment for the data source that was chosen', async () => {
  const row: Skill = { ...SKILL, data_sources: { mysql: 'MySQL', doris: 'Doris' }, default_data_source: 'mysql' }
  await show(SkillLocalInstallDialog, {}, row)
  // 没选过时用技能的默认数据源；请求参数是同一个表单对象，要在改选之前核对。
  await press(wrapper, 'env-export-reveal')
  expect(vi.mocked(skills.envExports).mock.lastCall).toEqual([row, { selected_env_groups: [], data_source: 'mysql' }])
  await pickRadio(item(wrapper, t('skill.dataSource')), 'Doris')
  await press(wrapper, 'env-export-reveal')
  expect(skills.envExports).toHaveBeenCalledTimes(2)
  expect(vi.mocked(skills.envExports).mock.lastCall).toEqual([row, { selected_env_groups: [], data_source: 'doris' }])
})
