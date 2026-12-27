import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus, { ElMessage } from 'element-plus'
import { describe, expect, it, vi } from 'vitest'

vi.mock('@/api/admin', () => ({
  users: {
    list: vi.fn().mockResolvedValue({
      items: [
        { id: 'u1', display_name: '张三', login_name: 'zhangsan' },
        { id: 'u2', display_name: '李四', login_name: 'lisi' },
      ],
      total: 2,
      page: 1,
      per_page: 20,
    }),
  },
}))

import { users } from '@/api/admin'
import UserPicker from '@/components/UserPicker.vue'
import { i18n } from '@/i18n'

describe('UserPicker', () => {
  it('searches users remotely and excludes ids', async () => {
    const wrapper = mount(UserPicker, {
      props: { modelValue: [], exclude: ['u2'] },
      global: { plugins: [ElementPlus, i18n] },
    })
    await (wrapper.vm as unknown as { search: (kw: string) => Promise<void> }).search('张')
    await flushPromises()
    expect(users.list).toHaveBeenCalledWith(expect.objectContaining({ keyword: '张', status: 'active' }))
    const options = (wrapper.vm as unknown as { options: { id: string }[] }).options
    expect(options.map((o) => o.id)).toEqual(['u1'])
  })

  it('labels pre-selected users when initial arrives after mount', async () => {
    // 白名单对话框是先开、后加载的：initial 晚到时不认，已选项的 tag 就退化成一串裸 id。
    const wrapper = mount(UserPicker, {
      props: { modelValue: ['u9'], initial: [] },
      global: { plugins: [ElementPlus, i18n] },
    })
    await wrapper.setProps({ initial: [{ id: 'u9', display_name: '王九', login_name: 'wang' }] })
    await flushPromises()
    expect(wrapper.text()).toContain('王九 (wang)')
  })

  it('clears the typed keyword after picking a user', () => {
    // 多选默认保留关键字：输拼音选中人后，拼音还留在输入框里要手动删。
    const wrapper = mount(UserPicker, {
      props: { modelValue: [] },
      global: { plugins: [ElementPlus, i18n] },
    })
    expect(wrapper.findComponent({ name: 'ElSelect' }).props('reserveKeyword')).toBe(false)
  })

  it('stops offering people as soon as they are excluded, without another search', async () => {
    const wrapper = mount(UserPicker, { props: { modelValue: [], exclude: [] as string[] }, global: { plugins: [ElementPlus, i18n] } })
    await (wrapper.vm as unknown as { search: (kw: string) => Promise<void> }).search('同事')
    const labels = () => wrapper.findAllComponents({ name: 'ElOption' }).map((o) => o.props('label'))
    expect(labels()).toEqual(['张三 (zhangsan)', '李四 (lisi)'])
    await wrapper.setProps({ exclude: ['u1'] })
    expect(labels()).toEqual(['李四 (lisi)'])
  })

  it('reports a failed search instead of looking like nobody matched', async () => {
    const error = vi.spyOn(ElMessage, 'error').mockReturnValue({ close: () => {} })
    const wrapper = mount(UserPicker, { props: { modelValue: [] }, global: { plugins: [ElementPlus, i18n] } })
    vi.mocked(users.list).mockRejectedValueOnce(new Error('网络不通'))
    await (wrapper.vm as unknown as { search: (kw: string) => Promise<void> }).search('张').catch(() => {})
    await flushPromises()
    expect(error).toHaveBeenCalledWith('网络不通')
    error.mockRestore()
  })
})
