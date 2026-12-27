import { flushPromises, type VueWrapper } from '@vue/test-utils'

/** getComponent 与 findAllComponents 给的包装都能传。 */
type SelectWrapper = Omit<VueWrapper, 'exists'>

/** 像用户一样点下拉里的一项；选项渲染在 body 里的浮层，所以从组件树上找。 */
export async function pickOption(select: SelectWrapper, value: unknown): Promise<void> {
  await select.get('.el-select__wrapper').trigger('click')
  // 远程下拉打开后才去取选项。
  await flushPromises()
  const option = select.findAllComponents({ name: 'ElOption' }).find((o) => o.props('value') === value)
  if (!option) throw new Error(`下拉里没有这一项：${String(value)}`)
  await option.trigger('click')
  await flushPromises()
}

export function optionValues(select: SelectWrapper): unknown[] {
  return select.findAllComponents({ name: 'ElOption' }).map((o) => o.props('value'))
}

/** 清空按钮只在鼠标移上去时出现。 */
export async function clearSelect(select: SelectWrapper): Promise<void> {
  await select.trigger('mouseenter')
  await select.get('.el-select__clear').trigger('click')
  await flushPromises()
}
