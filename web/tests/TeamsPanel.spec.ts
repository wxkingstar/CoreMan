import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus, { ElMessage, ElMessageBox } from 'element-plus'
import { createPinia, setActivePinia } from 'pinia'
import { beforeEach, describe, expect, it, vi } from 'vitest'

vi.mock('@/api/admin', () => ({
  teams: {
    list: vi.fn().mockResolvedValue([{ id: 't1', slug: 'a', name_zh: '甲', name_ja: null, name_en: null, sort_order: 0, enabled: true, is_default: false, member_count: 2, rules: [{ id: 'r1', platform: null, dept_path_contains: '技术', sort_order: 0 }] }]),
    create: vi.fn(), update: vi.fn(), remove: vi.fn(), replaceRules: vi.fn().mockResolvedValue({}),
  },
}))

import { teams } from '@/api/admin'
// @/api/client is NOT mocked above, so this pulls in the real ApiError class.
import { ApiError } from '@/api/client'
import { i18n } from '@/i18n'
import { useAuthStore } from '@/stores/auth'
import TeamsPanel from '@/views/TeamsPanel.vue'

describe('TeamsPanel', () => {
  beforeEach(() => setActivePinia(createPinia()))

  it('keeps rows in sync when the teams prop arrives after mount', async () => {
    useAuthStore().user = { id: 'me', login_name: 'c', display_name: 'C', role: 'ai_committee', locale: 'zh' } as never
    // Mirrors UsersView: it mounts TeamsPanel with `:teams="teamList"` where teamList
    // starts as [] and is only filled later in onMounted — the panel must react to that,
    // not just snapshot props.teams once at setup.
    const wrapper = mount(TeamsPanel, { props: { teams: [] }, global: { plugins: [ElementPlus, i18n] } })
    await flushPromises()
    expect(wrapper.text()).not.toContain('甲')
    expect(teams.list).not.toHaveBeenCalled()

    await wrapper.setProps({
      teams: [{ id: 't1', slug: 'a', name_zh: '甲', name_ja: null, name_en: null, sort_order: 0, enabled: true, is_default: false, member_count: 2, rules: [] }],
    })
    await flushPromises()
    expect(wrapper.text()).toContain('甲')
  })

  it('lists teams and saves rules', async () => {
    useAuthStore().user = { id: 'me', login_name: 'c', display_name: 'C', role: 'ai_committee', locale: 'zh' } as never
    const wrapper = mount(TeamsPanel, { global: { plugins: [ElementPlus, i18n] }, attachTo: document.body })
    await flushPromises()
    expect(wrapper.text()).toContain('甲')
    await wrapper.get('[data-test="rules-t1"]').trigger('click')
    await flushPromises()
    await document.querySelector<HTMLButtonElement>('[data-test="save-rules"]')!.click()
    await flushPromises()
    expect(teams.replaceRules).toHaveBeenCalledWith('t1', [{ platform: null, dept_path_contains: '技术', sort_order: 0 }])
    wrapper.unmount()
  })

  it('marks the default team and sends is_default when saving', async () => {
    useAuthStore().user = { id: 'me', login_name: 'c', display_name: 'C', role: 'ai_committee', locale: 'zh' } as never
    vi.mocked(teams.update).mockResolvedValueOnce({} as never)
    const wrapper = mount(TeamsPanel, {
      props: { teams: [{ id: 't2', slug: 'bb', name_zh: '乙', name_ja: null, name_en: null, sort_order: 0, enabled: true, is_default: true, member_count: 0, rules: [] }] },
      global: { plugins: [ElementPlus, i18n] },
      attachTo: document.body,
    })
    await flushPromises()
    expect(wrapper.find('[data-test="default-team-t2"]').exists()).toBe(true)
    await wrapper.get('[data-test="edit-team-t2"]').trigger('click')
    await flushPromises()
    document.querySelector<HTMLButtonElement>('[data-test="save-team"]')!.click()
    await vi.waitFor(() => expect(teams.update).toHaveBeenCalled())
    expect(teams.update).toHaveBeenCalledWith('t2', expect.objectContaining({ is_default: true }))
    wrapper.unmount()
  })

  it('hides write buttons for member', async () => {
    useAuthStore().user = { id: 'me', login_name: 'm', display_name: 'M', role: 'member', locale: 'zh' } as never
    const wrapper = mount(TeamsPanel, { global: { plugins: [ElementPlus, i18n] } })
    await flushPromises()
    expect(wrapper.find('[data-test="create-team"]').exists()).toBe(false)
  })

  it('always confirms then calls remove, surfacing the backend 409 message even when the team has members', async () => {
    useAuthStore().user = { id: 'me', login_name: 'c', display_name: 'C', role: 'ai_committee', locale: 'zh' } as never
    const confirmSpy = vi.spyOn(ElMessageBox, 'confirm').mockResolvedValue('confirm' as never)
    const errorSpy = vi.spyOn(ElMessage, 'error')
    vi.mocked(teams.remove).mockRejectedValueOnce(new ApiError(409, 409, '团队下仍有用户'))

    const wrapper = mount(TeamsPanel, { global: { plugins: [ElementPlus, i18n] } })
    await flushPromises()
    // Fixture team t1 has member_count: 2 — the client must no longer skip the
    // confirm+API call for teams that still have members.
    await wrapper.get('[data-test="delete-team-t1"]').trigger('click')
    await flushPromises()

    expect(confirmSpy).toHaveBeenCalled()
    expect(teams.remove).toHaveBeenCalledWith('t1')
    expect(errorSpy).toHaveBeenCalledWith(expect.stringContaining('团队下仍有用户'))

    confirmSpy.mockRestore()
    errorSpy.mockRestore()
  })

  // 能管理团队的人看到九列，合计超过常见笔记本的内容区，表格会横向滚动；操作列固定在右侧，才不用先滚到头再操作。
  // jsdom 不排版，只能守住列属性。
  it('pins the actions column to the right so it stays reachable when the table scrolls sideways', async () => {
    useAuthStore().user = { id: 'me', login_name: 'c', display_name: 'C', role: 'ai_committee', locale: 'zh' } as never
    const wrapper = mount(TeamsPanel, { global: { plugins: [ElementPlus, i18n] } })
    await flushPromises()
    const actions = wrapper.findAllComponents({ name: 'ElTableColumn' }).filter((c) => c.props('label') === i18n.global.t('common.actions'))
    expect(actions.map((c) => c.props('fixed'))).toEqual(['right'])
    wrapper.unmount()
  })

  it('names the team in the delete confirmation and deletes nothing when it is cancelled', async () => {
    useAuthStore().user = { id: 'me', login_name: 'c', display_name: 'C', role: 'ai_committee', locale: 'zh' } as never
    const confirmSpy = vi.spyOn(ElMessageBox, 'confirm').mockRejectedValueOnce('cancel')
    vi.mocked(teams.remove).mockClear()

    const wrapper = mount(TeamsPanel, { global: { plugins: [ElementPlus, i18n] } })
    await flushPromises()
    await wrapper.get('[data-test="delete-team-t1"]').trigger('click')
    await flushPromises()

    expect(String(confirmSpy.mock.calls[0][0])).toContain('「甲」')
    expect(teams.remove).not.toHaveBeenCalled()

    confirmSpy.mockRestore()
  })
})
