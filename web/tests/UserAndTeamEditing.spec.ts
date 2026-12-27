import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import ElementPlus, { ElMessage } from 'element-plus'
import { createPinia, setActivePinia } from 'pinia'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type { TeamOut, UserOut } from '@/api/types'

vi.mock('@/api/admin', () => ({
  users: { list: vi.fn(), patch: vi.fn() },
  teams: { list: vi.fn(), create: vi.fn(), update: vi.fn(), remove: vi.fn(), replaceRules: vi.fn() },
  departments: { tree: vi.fn() },
}))

import { teams, users } from '@/api/admin'
import { i18n } from '@/i18n'
import { useAuthStore } from '@/stores/auth'
import TeamsPanel from '@/views/TeamsPanel.vue'
import UsersView from '@/views/UsersView.vue'
import { clearSelect, optionValues, pickOption } from './elementSelect'

function user(id: string, over: Partial<UserOut> = {}): UserOut {
  return {
    id, login_name: id, display_name: `用户 ${id}`, email: null, mobile: null, avatar_url: null, status: 'active', locale: 'zh',
    role: 'member', source: 'sync', team_id: 't1', team_name: '甲', position: null, skills: null, bot_accessible: true,
    manual_fields: [], last_login_at: null, identities: [], departments: [], ...over,
  } as UserOut
}

function team(id: string, name: string, over: Partial<TeamOut> = {}): TeamOut {
  return { id, slug: `team-${id}`, name_zh: name, name_ja: null, name_en: null, sort_order: 0, enabled: true, is_default: false, member_count: 0, rules: [], ...over }
}

let wrapper: VueWrapper
const error = vi.spyOn(ElMessage, 'error')

function login(role: string, id = 'me', teamId: string | null = null) {
  useAuthStore().user = { id, login_name: 'me', display_name: 'Me', role, locale: 'zh', email: null, avatar_url: null, source: 'sync', team_id: teamId }
}

async function openUsers(items: UserOut[]) {
  vi.mocked(users.list).mockResolvedValue({ items, total: items.length, page: 1, per_page: 50 })
  wrapper = mount(UsersView, { global: { plugins: [ElementPlus, i18n] }, attachTo: document.body })
  await flushPromises()
}

async function openTeams(items: TeamOut[]) {
  vi.mocked(teams.list).mockResolvedValue(items)
  wrapper = mount(TeamsPanel, { global: { plugins: [ElementPlus, i18n] }, attachTo: document.body })
  await flushPromises()
}

async function click(test: string) {
  await wrapper.findComponent(`[data-test="${test}"]`).trigger('click')
  await flushPromises()
}

const has = (test: string) => wrapper.find(`[data-test="${test}"]`).exists()
const select = (test: string) => wrapper.findAllComponents({ name: 'ElSelect' }).find((s) => s.attributes('data-test') === test)!
/** 弹层里的表单项渲染在 body 下，按标题从组件树里找。 */
const item = (label: string) => wrapper.findAllComponents({ name: 'ElFormItem' }).filter((i) => i.props('label') === i18n.global.t(label)).pop()!

beforeEach(() => {
  setActivePinia(createPinia())
  for (const fn of [...Object.values(users), ...Object.values(teams)]) vi.mocked(fn as () => unknown).mockReset()
  vi.mocked(users.patch).mockImplementation(async (_id, body) => ({ ...body }) as UserOut)
  vi.mocked(teams.list).mockResolvedValue([team('t1', '甲'), team('t2', '乙')])
  error.mockReset().mockReturnValue({ close: () => {} })
})
afterEach(() => wrapper.unmount())

describe('UsersView inline editing', () => {
  beforeEach(() => login('platform_admin'))

  it('moves a user to another team and takes the user out of a team', async () => {
    await openUsers([user('u1')])
    await pickOption(select('team-select-u1'), 't2')
    expect(users.patch).toHaveBeenLastCalledWith('u1', { team_id: 't2' })
    await clearSelect(select('team-select-u1'))
    expect(users.patch).toHaveBeenLastCalledWith('u1', { team_id: null })
    expect(users.patch).toHaveBeenCalledTimes(2)
  })

  it('grants the picked role', async () => {
    await openUsers([user('u1')])
    await pickOption(select('role-select-u1'), 'team_lead')
    expect(vi.mocked(users.patch).mock.calls).toEqual([['u1', { role: 'team_lead' }]])
  })

  it('turns whether a user can be asked for help off and on again', async () => {
    await openUsers([user('u1')])
    const toggle = wrapper.getComponent('.el-table .el-switch')
    await toggle.trigger('click')
    await flushPromises()
    expect(users.patch).toHaveBeenLastCalledWith('u1', { bot_accessible: false })
    await toggle.trigger('click')
    await flushPromises()
    expect(users.patch).toHaveBeenLastCalledWith('u1', { bot_accessible: true })
  })
})

describe('UsersView edit drawer', () => {
  beforeEach(() => login('platform_admin'))

  it('disables an account and shows the new status in the list', async () => {
    await openUsers([user('u1')])
    await click('edit-u1')
    await pickOption(item('users.status').getComponent({ name: 'ElSelect' }), 'disabled')
    await click('save-edit')
    expect(vi.mocked(users.patch).mock.calls).toEqual([['u1', { status: 'disabled' }]])
    expect(wrapper.get('.el-table').text()).toContain(i18n.global.t('users.statuses.disabled'))
  })

  it('enables a disabled account again', async () => {
    await openUsers([user('u1', { status: 'disabled' })])
    await click('edit-u1')
    await pickOption(item('users.status').getComponent({ name: 'ElSelect' }), 'active')
    await click('save-edit')
    expect(vi.mocked(users.patch).mock.calls).toEqual([['u1', { status: 'active' }]])
  })

  it('submits a changed language', async () => {
    await openUsers([user('u1')])
    await click('edit-u1')
    await pickOption(item('users.locale').getComponent({ name: 'ElSelect' }), 'ja')
    await click('save-edit')
    expect(vi.mocked(users.patch).mock.calls).toEqual([['u1', { locale: 'ja' }]])
  })

  it('submits changed skills and clears them with null', async () => {
    await openUsers([user('u1', { skills: '翻译' })])
    await click('edit-u1')
    await item('users.skills').get('textarea').setValue('翻译、校对')
    await click('save-edit')
    expect(users.patch).toHaveBeenLastCalledWith('u1', { skills: '翻译、校对' })
    await click('edit-u1')
    await item('users.skills').get('textarea').setValue('')
    await click('save-edit')
    expect(users.patch).toHaveBeenLastCalledWith('u1', { skills: null })
  })
})

describe('UsersView permissions', () => {
  it('keeps the AI committee away from platform admins, the bootstrap account and its own role', async () => {
    login('ai_committee')
    await openUsers([user('boss', { role: 'platform_admin' }), user('boot', { source: 'bootstrap' }), user('me', { role: 'ai_committee' }), user('u1')])
    for (const id of ['boss', 'boot']) {
      expect([has(`team-select-${id}`), has(`role-select-${id}`), has(`edit-${id}`)]).toEqual([false, false, false])
    }
    expect(wrapper.findAllComponents('.el-table .el-switch').map((s) => s.classes('is-disabled'))).toEqual([true, true, false, false])
    expect(select('role-select-me').props('disabled')).toBe(true)
    expect(select('role-select-u1').props('disabled')).toBe(false)
    expect(optionValues(select('role-select-u1'))).toEqual(['ai_committee', 'team_lead', 'member'])
    expect(optionValues(select('team-select-u1'))).toEqual(['t1', 't2'])
    // 自己不能停用自己。
    await click('edit-me')
    expect(item('users.status').getComponent({ name: 'ElSelect' }).props('disabled')).toBe(true)
    await click('edit-u1')
    expect(item('users.status').getComponent({ name: 'ElSelect' }).props('disabled')).toBe(false)
  })

  it('lets a platform admin change other platform admins but not the bootstrap account', async () => {
    login('platform_admin')
    await openUsers([user('boss', { role: 'platform_admin' }), user('boot', { role: 'platform_admin', source: 'bootstrap' })])
    expect(optionValues(select('role-select-boss'))).toEqual(['platform_admin', 'ai_committee', 'team_lead', 'member'])
    expect([has('role-select-boot'), has('edit-boot')]).toEqual([false, false])
  })

  it('limits a team lead to members and leads of the own team', async () => {
    login('team_lead', 'me', 't1')
    await openUsers([
      user('mate'), user('lead2', { role: 'team_lead' }), user('committee', { role: 'ai_committee' }),
      user('other', { team_id: 't2', team_name: '乙' }), user('nobody', { team_id: null, team_name: null }),
    ])
    expect(['mate', 'lead2', 'committee', 'other', 'nobody'].map((id) => has(`edit-${id}`))).toEqual([true, true, false, false, false])
    expect(optionValues(select('role-select-mate'))).toEqual(['team_lead', 'member'])
    expect(optionValues(select('team-select-mate'))).toEqual(['t1'])
  })

  it('gives a team lead without a team nobody to edit', async () => {
    login('team_lead')
    await openUsers([user('nobody', { team_id: null, team_name: null })])
    expect(has('edit-nobody')).toBe(false)
  })
})

describe('TeamsPanel permissions', () => {
  it.each([['platform_admin', true], ['ai_committee', true], ['team_lead', false], ['member', false]])('shows the write buttons to %s: %s', async (role, shown) => {
    login(role, 'me', 't1')
    await openTeams([team('t1', '甲')])
    expect(['create-team', 'edit-team-t1', 'rules-t1', 'delete-team-t1'].map(has)).toEqual([shown, shown, shown, shown])
  })
})

describe('TeamsPanel creating a team', () => {
  beforeEach(() => login('ai_committee'))

  const field = (label: string) => item(label).get('input')
  const dialogShown = () => wrapper.findAllComponents({ name: 'ElDialog' })[0]!.get('.el-overlay').isVisible()

  // 先看过别的团队再点新建：不能把那个团队改成新填的内容。
  it('creates a new team from a blank form after another team was opened', async () => {
    await openTeams([team('t2', '乙', { name_ja: '乙ja', sort_order: 5, is_default: true })])
    await click('edit-team-t2')
    await click('create-team')
    expect((field('teams.slug').element as HTMLInputElement).value).toBe('')
    await field('teams.slug').setValue('new-team')
    await field('teams.nameZh').setValue('新团队')
    await field('teams.nameJa').setValue('新チーム')
    await field('teams.nameEn').setValue('New team')
    vi.mocked(teams.list).mockResolvedValue([team('t3', '新团队')])
    await click('save-team')
    await vi.waitFor(() => expect(teams.create).toHaveBeenCalledTimes(1))
    expect(teams.create).toHaveBeenCalledWith({ slug: 'new-team', name_zh: '新团队', name_ja: '新チーム', name_en: 'New team', sort_order: 0, enabled: true, is_default: false })
    expect(teams.update).not.toHaveBeenCalled()
    await vi.waitFor(() => expect(dialogShown()).toBe(false))
    expect(has('edit-team-t3')).toBe(true)
  })

  it.each([['New', '新团队', 'teams.slug'], ['new team', '新团队', 'teams.slug'], ['-new', '新团队', 'teams.slug'], ['n', '新团队', 'teams.slug'], ['', '新团队', 'teams.slug'], ['new-team', '', 'teams.nameZh']])(
    'does not submit slug "%s" with name "%s"', async (slug, name, invalid) => {
      await openTeams([])
      await click('create-team')
      await field('teams.slug').setValue(slug)
      await field('teams.nameZh').setValue(name)
      await click('save-team')
      await vi.waitFor(() => expect(item(invalid).classes('is-error')).toBe(true))
      expect(teams.create).not.toHaveBeenCalled()
      expect(dialogShown()).toBe(true)
    })

  it('keeps the dialog open with the reason when saving fails', async () => {
    vi.mocked(teams.create).mockRejectedValueOnce(new Error('标识已被占用'))
    await openTeams([])
    await click('create-team')
    await field('teams.slug').setValue('new-team')
    await field('teams.nameZh').setValue('新团队')
    await click('save-team')
    await vi.waitFor(() => expect(error).toHaveBeenCalledWith('标识已被占用'))
    expect(dialogShown()).toBe(true)
    expect((field('teams.slug').element as HTMLInputElement).value).toBe('new-team')
  })
})

describe('TeamsPanel assignment rules', () => {
  const rules = [
    { id: 'r1', platform: 'wecom' as const, dept_path_contains: '技术', sort_order: 1 },
    { id: 'r2', platform: null, dept_path_contains: '销售', sort_order: 2 },
  ]
  const dialog = () => wrapper.findAllComponents({ name: 'ElDialog' })[1]!
  const row = (index: number) => dialog().findAll('tbody tr')[index]!
  const platform = (index: number) => dialog().findAllComponents({ name: 'ElSelect' })[index]!

  beforeEach(async () => {
    login('ai_committee')
    await openTeams([team('t1', '甲', { rules })])
    await click('rules-t1')
  })

  it('removes the chosen rule, adds one for Feishu and saves exactly what is shown', async () => {
    await row(1).get('button.el-button--danger').trigger('click')
    expect(dialog().findAll('tbody tr')).toHaveLength(1)
    await click('add-rule')
    await pickOption(platform(1), 'feishu')
    // 第二、三格是「部门路径包含」和「排序」。
    await row(1).findAll('td')[1]!.get('input').setValue('市场')
    await row(1).findAll('td')[2]!.get('input').setValue('7')
    await row(1).findAll('td')[2]!.get('input').trigger('change')
    await click('save-rules')
    expect(vi.mocked(teams.replaceRules).mock.calls).toEqual([['t1', [
      { platform: 'wecom', dept_path_contains: '技术', sort_order: 1 },
      { platform: 'feishu', dept_path_contains: '市场', sort_order: 7 },
    ]]])
    expect(dialog().get('.el-overlay').isVisible()).toBe(false)
  })

  it('drops the edits when the dialog is cancelled', async () => {
    await row(0).get('button.el-button--danger').trigger('click')
    await row(0).findAll('td')[1]!.get('input').setValue('改了一半')
    await dialog().findAll('.el-dialog__footer button')[0]!.trigger('click')
    await click('rules-t1')
    expect(dialog().findAll('tbody tr')).toHaveLength(2)
    expect((row(1).findAll('td')[1]!.get('input').element as HTMLInputElement).value).toBe('销售')
    expect(teams.replaceRules).not.toHaveBeenCalled()
  })

  it('switches a rule to WeCom and back to any platform', async () => {
    await pickOption(platform(1), 'wecom')
    await clearSelect(platform(0))
    await click('save-rules')
    expect(vi.mocked(teams.replaceRules).mock.calls[0]![1].map((r) => r.platform)).toEqual([null, 'wecom'])
  })

  it('keeps the dialog open with the edited rules when saving fails', async () => {
    vi.mocked(teams.replaceRules).mockRejectedValueOnce(new Error('规则保存失败'))
    await click('add-rule')
    await click('save-rules')
    expect(error).toHaveBeenCalledWith('规则保存失败')
    expect(dialog().get('.el-overlay').isVisible()).toBe(true)
    expect(dialog().findAll('tbody tr')).toHaveLength(3)
  })
})
