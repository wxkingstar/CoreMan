import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import ElementPlus, { ElMessage } from 'element-plus'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { ApiError } from '@/api/client'
import type { BotMemberOut, BotPermissions } from '@/api/types'

vi.mock('@/api/admin', () => ({
  bots: { members: vi.fn(), addMember: vi.fn(), removeMember: vi.fn() },
  users: { list: vi.fn() },
}))
import { bots, users } from '@/api/admin'
import { i18n } from '@/i18n'
import BotMembersPanel from '@/components/bot/BotMembersPanel.vue'
import UserPicker from '@/components/UserPicker.vue'

const people: Record<string, string> = { me: '创建者', u1: '甲同事', u2: '乙同事', u3: '丙同事' }
const member = (id: string): BotMemberOut => ({ user_id: id, display_name: people[id]!, login_name: id, added_at: '2026-12-01T00:00:00Z' }) as BotMemberOut

let wrapper: VueWrapper
async function open(perms: Partial<BotPermissions> = { can_manage_members: true }) {
  wrapper = mount(BotMembersPanel, { props: { botId: 'b1', createdBy: 'me', perms: perms as BotPermissions }, global: { plugins: [ElementPlus, i18n] }, attachTo: document.body })
  await flushPromises()
}
const options = () => Array.from(document.querySelectorAll<HTMLElement>('.el-select-dropdown__item'))
async function search() {
  await (wrapper.findComponent(UserPicker).vm as unknown as { search: (keyword: string) => Promise<void> }).search('同事')
  await flushPromises()
}
async function pick(...names: string[]) {
  await search()
  for (const name of names) {
    options().find((o) => o.textContent!.includes(name))!.click()
    await flushPromises()
  }
}
const add = () => wrapper.get('[data-test="add-member"]')
const listed = () => wrapper.findAll('.members tbody tr').map((row) => row.get('td').text())
const messages = () => Array.from(document.querySelectorAll('.el-message')).map((m) => m.textContent)

describe('BotMembersPanel adding collaborators', () => {
  beforeEach(() => {
    vi.resetAllMocks()
    vi.mocked(users.list).mockResolvedValue({ items: Object.entries(people).map(([id, display_name]) => ({ id, display_name, login_name: id })), total: 4, page: 1, per_page: 20 } as never)
    vi.mocked(bots.members).mockResolvedValue([member('u1')])
  })
  afterEach(() => {
    wrapper.unmount()
    ElMessage.closeAll()
    document.body.innerHTML = ''
  })

  it('does not offer the creator or people who are already collaborators', async () => {
    await open()
    await search()
    expect(options().map((o) => o.textContent!.trim())).toEqual(['乙同事 (u2)', '丙同事 (u3)'])
    expect(add().attributes('disabled')).toBeDefined()
  })

  it('adds everyone who was picked, then shows them and clears the picker', async () => {
    vi.mocked(bots.addMember).mockResolvedValue(undefined as never)
    await open()
    await pick('乙同事', '丙同事')
    vi.mocked(bots.members).mockResolvedValue([member('u1'), member('u2'), member('u3')])
    await add().trigger('click')
    await flushPromises()
    expect(vi.mocked(bots.addMember).mock.calls).toEqual([['b1', 'u2'], ['b1', 'u3']])
    expect(listed().map((x) => x.split(' ')[0])).toEqual(['甲同事', '乙同事', '丙同事'])
    expect(wrapper.findComponent(UserPicker).props('modelValue')).toEqual([])
    expect(add().attributes('disabled')).toBeDefined()
    expect(wrapper.emitted('changed')).toHaveLength(1)
    expect(messages()).toEqual([])
  })

  it('still adds the others when one person is rejected, and says why', async () => {
    vi.mocked(bots.addMember).mockRejectedValueOnce(new ApiError(422, 422, '用户已停用')).mockResolvedValueOnce(undefined as never)
    await open()
    await pick('乙同事', '丙同事')
    vi.mocked(bots.members).mockResolvedValue([member('u1'), member('u3')])
    await add().trigger('click')
    await flushPromises()
    expect(vi.mocked(bots.addMember).mock.calls).toEqual([['b1', 'u2'], ['b1', 'u3']])
    expect(messages()).toEqual(['用户已停用'])
    expect(listed().map((x) => x.split(' ')[0])).toEqual(['甲同事', '丙同事'])
    expect(wrapper.findComponent(UserPicker).props('modelValue')).toEqual([])
    expect(add().classes()).not.toContain('is-loading')
    expect(wrapper.emitted('changed')).toHaveLength(1)
  })

  it('shows the list without the picker to people who cannot manage collaborators', async () => {
    await open({ can_manage_members: false })
    expect(listed().map((x) => x.split(' ')[0])).toEqual(['甲同事'])
    expect(wrapper.find('[data-test="add-member"]').exists()).toBe(false)
    expect(wrapper.findComponent(UserPicker).exists()).toBe(false)
  })
})
