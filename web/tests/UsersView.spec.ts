import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus, { ElMessage } from 'element-plus'
import { createPinia, setActivePinia } from 'pinia'
import { beforeEach, describe, expect, it, vi } from 'vitest'

// vi.mock() 的工厂会被提升到模块顶层 const 之上，用 vi.hoisted 才能在工厂里安全引用。
const { mockUser } = vi.hoisted(() => ({
  mockUser: { id: 'u1', login_name: 'zhangsan', display_name: '张三', email: 'zs@example.com', mobile: null, avatar_url: null,
    status: 'active', locale: 'zh', role: 'member', source: 'sync', team_id: null, team_name: null, position: null,
    skills: null, bot_accessible: true, manual_fields: [], last_login_at: null, identities: [], departments: ['公司/技术'] },
}))

vi.mock('@/api/admin', () => ({
  users: {
    list: vi.fn().mockResolvedValue({ items: [mockUser], total: 1, page: 1, per_page: 50 }),
    patch: vi.fn().mockImplementation(async (_id: string, body: Record<string, unknown>) => ({ ...body })),
  },
  teams: { list: vi.fn().mockResolvedValue([{ id: 't1', slug: 'a', name_zh: '甲', name_ja: null, name_en: null, sort_order: 0, enabled: true, is_default: false, member_count: 0, rules: [] }]) },
  departments: { tree: vi.fn().mockResolvedValue([]) },
}))

import { departments, users } from '@/api/admin'
import { i18n } from '@/i18n'
import { useAuthStore } from '@/stores/auth'
import UsersView from '@/views/UsersView.vue'

describe('UsersView', () => {
  beforeEach(() => setActivePinia(createPinia()))

  it('renders users and lets platform_admin change team inline', async () => {
    const auth = useAuthStore()
    auth.user = { id: 'me', login_name: 'admin', display_name: 'A', role: 'platform_admin', locale: 'zh' } as never
    const wrapper = mount(UsersView, { global: { plugins: [ElementPlus, i18n] } })
    await flushPromises()
    expect(wrapper.text()).toContain('张三')
    expect(wrapper.text()).toContain('公司/技术')
    expect(wrapper.find('[data-test="team-select-u1"]').exists()).toBe(true)
    expect(users.list).toHaveBeenCalledWith(expect.objectContaining({ page: 1, per_page: 50 }))
  })

  it('only submits the fields the drawer actually changed', async () => {
    const auth = useAuthStore()
    auth.user = { id: 'me', login_name: 'admin', display_name: 'A', role: 'platform_admin', locale: 'zh' } as never
    const wrapper = mount(UsersView, { global: { plugins: [ElementPlus, i18n] }, attachTo: document.body })
    await flushPromises()
    await wrapper.get('[data-test="edit-u1"]').trigger('click')
    await flushPromises()
    const input = document.querySelector<HTMLInputElement>('[data-test="edit-position"] input')!
    input.value = '研发'
    input.dispatchEvent(new Event('input'))
    await flushPromises()
    document.querySelector<HTMLButtonElement>('[data-test="save-edit"]')!.click()
    await flushPromises()
    // locale/skills/status 没动过就不能出现在 body 里：后端会把它们记进 manual_fields，
    // 之后通讯录同步就永远不再刷新这些字段了。
    const calls = vi.mocked(users.patch).mock.calls
    expect(calls[calls.length - 1]).toEqual(['u1', { position: '研发' }])
    wrapper.unmount()
  })

  it('keeps the edit drawer open with what was typed when saving fails', async () => {
    const auth = useAuthStore()
    auth.user = { id: 'me', login_name: 'admin', display_name: 'A', role: 'platform_admin', locale: 'zh' } as never
    // 和真实接口一样，每次取列表拿到的都是新对象：第一次是打开页面，第二次是保存失败后的重新取。
    const page = () => ({ items: [{ ...mockUser, position: null }], total: 1, page: 1, per_page: 50 }) as never
    vi.mocked(users.list).mockResolvedValueOnce(page()).mockResolvedValueOnce(page())
    vi.mocked(users.patch).mockRejectedValueOnce(new Error('network down'))
    const wrapper = mount(UsersView, { global: { plugins: [ElementPlus, i18n] }, attachTo: document.body })
    await flushPromises()
    await wrapper.get('[data-test="edit-u1"]').trigger('click')
    await flushPromises()
    const input = document.querySelector<HTMLInputElement>('[data-test="edit-position"] input')!
    input.value = '测试负责人'
    input.dispatchEvent(new Event('input'))
    await flushPromises()
    const save = document.querySelector<HTMLButtonElement>('[data-test="save-edit"]')!
    const drawerOpen = () => save.closest('.el-drawer')!.classList.contains('open')
    save.click()
    await flushPromises()
    // 失败：抽屉还开着，填的职位还在。
    expect(drawerOpen()).toBe(true)
    expect(input.value).toBe('测试负责人')
    // 直接再点保存：这次成功才关。
    save.click()
    await flushPromises()
    expect(vi.mocked(users.patch).mock.lastCall).toEqual(['u1', { position: '测试负责人' }])
    expect(drawerOpen()).toBe(false)
    // 再存的那一次改到的是列表里现在这一行：重新打开能看到刚存的职位。
    await wrapper.get('[data-test="edit-u1"]').trigger('click')
    await flushPromises()
    expect(document.querySelector<HTMLInputElement>('[data-test="edit-position"] input')!.value).toBe('测试负责人')
    wrapper.unmount()
  })

  it('hides the status control from team_lead', async () => {
    const auth = useAuthStore()
    auth.user = { id: 'me', login_name: 'lead', display_name: 'L', role: 'team_lead', team_id: 't1', locale: 'zh' } as never
    vi.mocked(users.list).mockResolvedValueOnce({ items: [{ ...mockUser, team_id: 't1', team_name: '甲' }], total: 1, page: 1, per_page: 50 } as never)
    const wrapper = mount(UsersView, { global: { plugins: [ElementPlus, i18n] }, attachTo: document.body })
    await flushPromises()
    await wrapper.get('[data-test="edit-u1"]').trigger('click')
    await flushPromises()
    expect(document.querySelector('[data-test="edit-position"]')).not.toBeNull()
    expect(document.querySelector('[data-test="edit-status"]')).toBeNull()
    wrapper.unmount()
  })

  it('still loads the user list and reports the error when the team list fails', async () => {
    const { teams } = await import('@/api/admin')
    const { ElMessage } = await import('element-plus')
    const error = vi.spyOn(ElMessage, 'error').mockImplementation(() => ({ close: () => {} }) as never)
    vi.mocked(teams.list).mockRejectedValueOnce(new Error('teams unavailable'))
    vi.mocked(users.list).mockClear()
    const auth = useAuthStore()
    auth.user = { id: 'me', login_name: 'admin', display_name: 'A', role: 'platform_admin', locale: 'zh' } as never
    const wrapper = mount(UsersView, { global: { plugins: [ElementPlus, i18n] } })
    await flushPromises()
    expect(error).toHaveBeenCalledWith('teams unavailable')
    expect(users.list).toHaveBeenCalledTimes(1)
    expect(wrapper.text()).toContain('张三')
    error.mockRestore()
    wrapper.unmount()
  })

  it('member sees read-only rows', async () => {
    const auth = useAuthStore()
    auth.user = { id: 'me', login_name: 'm', display_name: 'M', role: 'member', locale: 'zh' } as never
    const wrapper = mount(UsersView, { global: { plugins: [ElementPlus, i18n] } })
    await flushPromises()
    expect(wrapper.find('[data-test="team-select-u1"]').exists()).toBe(false)
    expect(wrapper.find('[data-test="edit-u1"]').exists()).toBe(false)
  })

  // 非管理角色拿到的用户只有基础字段（后端按角色裁剪）。
  const restrictedUser = {
    id: 'u1', login_name: 'zhangsan', display_name: '张三', avatar_url: null, status: 'active', role: 'member',
    team_id: 't1', team_name: '甲', source: 'sync', locale: 'zh',
  }

  it('hides detail columns the backend withholds from non-manager roles', async () => {
    const auth = useAuthStore()
    auth.user = { id: 'me', login_name: 'lead', display_name: 'L', role: 'team_lead', team_id: 't1', locale: 'zh' } as never
    vi.mocked(users.list).mockResolvedValueOnce({ items: [restrictedUser], total: 1, page: 1, per_page: 50 } as never)
    const wrapper = mount(UsersView, { global: { plugins: [ElementPlus, i18n] } })
    await flushPromises()
    expect(wrapper.text()).toContain('张三')
    const headers = wrapper.findAll('th').map((th) => th.text())
    for (const key of ['users.email', 'users.departments', 'users.botAccessible', 'users.lastLogin']) {
      expect(headers).not.toContain(i18n.global.t(key))
    }
    expect(headers).toContain(i18n.global.t('users.team'))
    wrapper.unmount()
  })

  it('keeps detail columns for managers', async () => {
    const auth = useAuthStore()
    auth.user = { id: 'me', login_name: 'admin', display_name: 'A', role: 'ai_committee', locale: 'zh' } as never
    const wrapper = mount(UsersView, { global: { plugins: [ElementPlus, i18n] } })
    await flushPromises()
    const headers = wrapper.findAll('th').map((th) => th.text())
    for (const key of ['users.email', 'users.departments', 'users.botAccessible', 'users.lastLogin']) {
      expect(headers).toContain(i18n.global.t(key))
    }
    wrapper.unmount()
  })

  // team_lead 编辑本团队成员时看不到职位原值：输入框留空、没改不提交，改了只提交这一项。
  it('lets team_lead fill a withheld field without clearing untouched ones', async () => {
    const auth = useAuthStore()
    auth.user = { id: 'me', login_name: 'lead', display_name: 'L', role: 'team_lead', team_id: 't1', locale: 'zh' } as never
    vi.mocked(users.list).mockResolvedValueOnce({ items: [{ ...restrictedUser }], total: 1, page: 1, per_page: 50 } as never)
    vi.mocked(users.patch).mockClear()
    const wrapper = mount(UsersView, { global: { plugins: [ElementPlus, i18n] }, attachTo: document.body })
    await flushPromises()
    await wrapper.get('[data-test="edit-u1"]').trigger('click')
    await flushPromises()
    const input = document.querySelector<HTMLInputElement>('[data-test="edit-position"] input')!
    expect(input.value).toBe('')
    document.querySelector<HTMLButtonElement>('[data-test="save-edit"]')!.click()
    await flushPromises()
    expect(users.patch).not.toHaveBeenCalled()
    await wrapper.get('[data-test="edit-u1"]').trigger('click')
    await flushPromises()
    input.value = '研发'
    input.dispatchEvent(new Event('input'))
    await flushPromises()
    document.querySelector<HTMLButtonElement>('[data-test="save-edit"]')!.click()
    await flushPromises()
    expect(vi.mocked(users.patch).mock.calls).toEqual([['u1', { position: '研发' }]])
    wrapper.unmount()
  })

  // 管理角色能看到全部九列，合计超过常见笔记本的内容区，表格会横向滚动；操作列固定在右侧，才不用先滚到头再操作。
  // jsdom 不排版，只能守住列属性。「团队」页签里还有一张表，这里只看第一张（用户列表）。
  it('pins the actions column to the right so it stays reachable when the table scrolls sideways', async () => {
    const auth = useAuthStore()
    auth.user = { id: 'me', login_name: 'admin', display_name: 'A', role: 'platform_admin', locale: 'zh' } as never
    const wrapper = mount(UsersView, { global: { plugins: [ElementPlus, i18n] } })
    await flushPromises()
    const usersTable = wrapper.findAllComponents({ name: 'ElTable' })[0]!
    const actions = usersTable.findAllComponents({ name: 'ElTableColumn' }).filter((c) => c.props('label') === i18n.global.t('common.actions'))
    expect(actions.map((c) => c.props('fixed'))).toEqual(['right'])
    wrapper.unmount()
  })

  const dept = (id: string, name: string, count: number, children: unknown[] = []) =>
    ({ id, platform_dept_id: id, name, path: name, sort_order: 0, member_count: count, children }) as never
  async function openTree(byPlatform: Record<string, never[]>) {
    vi.mocked(departments.tree).mockReset().mockImplementation(async (platform = 'wecom') => byPlatform[platform] ?? [])
    const wrapper = mount(UsersView, { global: { plugins: [ElementPlus, i18n] }, attachTo: document.body })
    await flushPromises()
    await wrapper.get('[data-test="dept-tree"]').trigger('click')
    await flushPromises()
    return { wrapper, text: document.querySelector('[data-test="dept-tree-drawer"]')?.textContent ?? '' }
  }

  it('shows the departments of a Feishu-only deployment', async () => {
    const { wrapper, text } = await openTree({ feishu: [dept('d1', '销售部', 3, [dept('d2', '华东组', 2)])] })
    expect(text).toContain('销售部 (3)')
    expect(text).toContain('华东组 (2)')
    expect(text).toContain('飞书')
    // 没接的平台不占位置。
    expect(text).not.toContain('企业微信')
    wrapper.unmount()
  })

  it('lists both platforms when both are connected', async () => {
    const { wrapper, text } = await openTree({ feishu: [dept('d1', '销售部', 3)], wecom: [dept('d3', '仓储部', 5)] })
    for (const part of ['飞书', '销售部 (3)', '企业微信', '仓储部 (5)']) expect(text).toContain(part)
    wrapper.unmount()
  })

  it('says there are no departments when nothing has been synced', async () => {
    const { wrapper, text } = await openTree({})
    expect(text).toContain('No Data')
    wrapper.unmount()
  })

  it('reports why the departments could not be loaded', async () => {
    const error = vi.spyOn(ElMessage, 'error').mockReturnValue({ close: () => {} })
    const wrapper = mount(UsersView, { global: { plugins: [ElementPlus, i18n] }, attachTo: document.body })
    await flushPromises()
    vi.mocked(departments.tree).mockReset().mockRejectedValue(new Error('网络不通'))
    await wrapper.get('[data-test="dept-tree"]').trigger('click')
    await flushPromises()
    expect(error).toHaveBeenCalledWith('网络不通')
    expect(document.querySelector('[data-test="dept-tree-drawer"] .el-tree')).toBeNull()
    error.mockRestore()
    wrapper.unmount()
  })
})
