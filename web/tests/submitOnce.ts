import { flushPromises } from '@vue/test-utils'
import { ElMessage, ElMessageBox } from 'element-plus'
import { expect, vi, type Mock } from 'vitest'

/** 遮罩的收起动画在测试环境里走不完，换成把「是否在加载」写到元素上；挂载时放进 directives。 */
export const loading = (element: HTMLElement, { value }: { value: boolean }) => { element.dataset.loading = String(!!value) }

export type Find = () => Element | null | undefined
export const at = (selector: string): Find => () => document.querySelector(selector)
/** 按按钮文字找，within 是外层容器。 */
export const labelled = (text: string, within = 'body'): Find => () =>
  [...document.querySelectorAll(`${within} button`)].find((button) => button.textContent?.trim() === text)

/** 正显示着的确认框；收起后组件库把它藏起来，不一定立刻删掉。 */
const confirmBoxes = () => [...document.querySelectorAll<HTMLElement>('.is-message-box')].filter((box) => box.style.display !== 'none')
const confirmBox = () => confirmBoxes()[0] ?? null

/** 像人一样点：置灰、转圈、盖着遮罩或确认框的按钮点不到。返回有没有点到。 */
export async function click(find: Find): Promise<boolean> {
  const target = find()
  if (!(target instanceof HTMLElement)) return false
  if (target.closest(':disabled, .is-disabled, .is-loading, [data-loading="true"]')) return false
  if (confirmBox() && !confirmBox().contains(target)) return false
  target.click()
  await flushPromises()
  return true
}

/** 在确认框上连点两下「确定」或「取消」，等它收起。 */
async function answerTwice(agree: boolean) {
  const button = [...confirmBox().querySelectorAll<HTMLElement>('.el-message-box__btns button')]
    .find((item) => item.classList.contains('el-button--primary') === agree)!
  button.click()
  button.click()
  await flushPromises()
  await vi.waitFor(() => expect(confirmBox()).toBeNull(), { timeout: 5000 })
}

export interface Submission {
  name: string
  open: () => Promise<unknown>
  press: Find
  send: unknown
  /** 先弹确认框，点了确定才发。 */
  confirms?: boolean
  /** 请求回来之前点不动的按钮；不写就只看 press 自己。 */
  locks?: Find[]
  /** 失败后怎么回到原来的按钮；不写就是按钮还在原处，false 是这个按钮不再出现。 */
  retry?: false | (() => Promise<unknown>)
}

/** 连点两下只发一次请求；失败后按钮恢复，能把同样的内容再发一次。 */
export async function expectSentOnce({ open, press, send, confirms = false, locks = [press], retry }: Submission) {
  const request = send as Mock
  await open()
  const fails: ((reason: Error) => void)[] = []
  request.mockReset().mockImplementation(() => new Promise((_resolve, reject) => { fails.push(reject) }))

  expect(await click(press)).toBe(true)
  if (confirms) {
    await click(press)
    expect(request).not.toHaveBeenCalled()
    expect(confirmBoxes()).toHaveLength(1)
    // 反悔了就什么都不发、也不报错，之后还能再点。
    await answerTwice(false)
    expect(request).not.toHaveBeenCalled()
    expect(ElMessage.error).not.toHaveBeenCalled()
    expect(await click(press)).toBe(true)
    await answerTwice(true)
  }
  expect(request).toHaveBeenCalledTimes(1)
  for (const lock of locks) await click(lock)
  expect(confirmBox()).toBeNull()
  expect(request).toHaveBeenCalledTimes(1)

  fails[0](new Error('网络连接中断'))
  await flushPromises()
  if (retry === false) return
  await retry?.()
  expect(await click(press)).toBe(true)
  if (confirms) await answerTwice(true)
  expect(request).toHaveBeenCalledTimes(2)
  expect(request.mock.calls[1]).toEqual(request.mock.calls[0])
}

export async function closeConfirmBox() {
  ElMessageBox.close()
  await flushPromises()
  document.body.innerHTML = ''
}
