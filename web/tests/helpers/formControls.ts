import { flushPromises, type VueWrapper } from '@vue/test-utils'
import { expect } from 'vitest'

/** 按标签找表单项，再操作里面真实的控件：控件绑错字段时，请求内容跟着错位。 */
export function item(root: VueWrapper, label: string): VueWrapper {
  const found = root.findAllComponents({ name: 'ElFormItem' }).filter((i) => i.props('label') === label)
  expect(found.length, `form item ${label}`).toBeGreaterThan(0)
  return found[0]! as VueWrapper
}

export async function type(field: VueWrapper, value: string) {
  await field.get('input, textarea').setValue(value)
  await flushPromises()
}

/** 数字框和日期框在失焦（change）时才把输入的内容交出去。 */
export async function typeAndLeave(field: VueWrapper, value: string) {
  const input = field.get('input')
  await input.setValue(value)
  await input.trigger('change')
  await flushPromises()
}

export async function flip(field: VueWrapper) {
  await field.get('.el-switch').trigger('click')
  await flushPromises()
}

export async function pickRadio(field: VueWrapper, text: string) {
  const radio = field.findAll('.el-radio, .el-radio-button').find((r) => r.text() === text)
  expect(radio, `radio ${text}`).toBeDefined()
  await radio!.get('input').setValue(true)
  await flushPromises()
}

/** 点开下拉框再点选项；选项渲染在 body 里，靠 aria-controls 对上。 */
export async function choose(field: VueWrapper, ...options: string[]) {
  const select = field.getComponent({ name: 'ElSelect' })
  await select.get('.el-select__wrapper').trigger('click')
  await flushPromises()
  const list = document.getElementById(select.get('[role="combobox"]').attributes('aria-controls')!)!
  for (const text of options) {
    const option = Array.from(list.querySelectorAll<HTMLElement>('.el-select-dropdown__item')).find((o) => o.textContent!.trim() === text)
    expect(option, `option ${text}`).toBeDefined()
    option!.click()
    await flushPromises()
  }
}

/** 用户列表里搜一个人再选中。 */
export async function chooseUser(field: VueWrapper, name: string) {
  const picker = field.getComponent({ name: 'UserPicker' })
  await (picker.vm as unknown as { search: (keyword: string) => Promise<void> }).search(name)
  await choose(field, name)
}

export async function press(root: VueWrapper, target: string) {
  const button = root.findAll('button').find((b) => b.attributes('data-test') === target || b.text() === target)
  expect(button, `button ${target}`).toBeDefined()
  await button!.trigger('click')
  await flushPromises()
}

/** 双击：两下之间页面来得及重绘，第三下落在请求还没回来的时候。 */
export async function pressRepeatedly(root: VueWrapper, target: string) {
  const button = root.get<HTMLButtonElement>(`[data-test="${target}"]`).element
  for (let i = 0; i < 3; i++) {
    button.click()
    await flushPromises()
  }
}
