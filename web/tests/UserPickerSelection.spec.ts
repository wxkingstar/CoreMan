import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { defineComponent, ref } from 'vue'

vi.mock('@/api/admin', () => ({ users: { list: vi.fn() } }))

import { users } from '@/api/admin'
import UserPicker from '@/components/UserPicker.vue'
import { i18n } from '@/i18n'

const page = (...items: { id: string; display_name: string; login_name: string | null }[]) =>
  ({ items, total: items.length, page: 1, per_page: 20 }) as never
const LI = { id: 'u2', display_name: '李四', login_name: 'lisi' }

/** 像真实表单一样用 v-model 接住选中的人。 */
function mountForm(initial: typeof LI[]) {
  const form = ref(initial.map(o => o.id))
  const Form = defineComponent({
    components: { UserPicker },
    setup: () => ({ form, initial }),
    template: '<UserPicker v-model="form" :initial="initial" />',
  })
  return { form, wrapper: mount(Form, { global: { plugins: [ElementPlus, i18n] }, attachTo: document.body }) }
}

const dropdownItem = (text: string) =>
  [...document.querySelectorAll<HTMLElement>('.el-select-dropdown__item')].find(el => el.textContent?.includes(text))

describe('picking people in a form', () => {
  afterEach(() => { vi.useRealTimers() })

  it('hands the picked person to the form next to the ones already there, and takes them out again', async () => {
    // 下拉框输入有防抖，用假时钟推过去。
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'Date'] })
    vi.mocked(users.list).mockResolvedValue(page({ id: 'u1', display_name: '张三', login_name: 'zhangsan' }))
    const { form, wrapper } = mountForm([LI])
    await wrapper.get('.el-select__wrapper').trigger('click')
    await wrapper.get('input').setValue('张')
    await vi.advanceTimersByTimeAsync(1000)
    await flushPromises()
    expect(users.list).toHaveBeenCalledWith({ keyword: '张', per_page: 20, status: 'active' })
    dropdownItem('张三 (zhangsan)')!.click()
    await flushPromises()
    expect(form.value).toEqual(['u2', 'u1'])
    const tags = () => wrapper.findAll('.el-tag').map(tag => tag.text())
    expect(tags()).toEqual(['李四 (lisi)', '张三 (zhangsan)'])

    await wrapper.findAll('.el-tag .el-tag__close')[0].trigger('click')
    await flushPromises()
    expect(form.value).toEqual(['u1'])
    expect(tags()).toEqual(['张三 (zhangsan)'])
    wrapper.unmount()
  })
})
