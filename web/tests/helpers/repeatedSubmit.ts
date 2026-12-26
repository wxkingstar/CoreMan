import { flushPromises } from '@vue/test-utils'
import { expect, vi } from 'vitest'

export const button = (name: string, root: ParentNode = document.body) => root.querySelector<HTMLButtonElement>(`[data-test="${name}"]`)!

export async function press(target: HTMLElement) {
  target.click()
  await flushPromises()
}

/** 让接口先不返回；调用 release 或 fail 才给出结果。 */
export function hold(api: unknown) {
  let release!: (value: unknown) => void
  let fail!: (reason: unknown) => void
  const call = vi.mocked(api as (...args: unknown[]) => Promise<unknown>)
  call.mockImplementationOnce(() => new Promise((resolve, reject) => { release = resolve; fail = reject }))
  return {
    call,
    release: async (value: unknown = {}) => { release(value); await flushPromises() },
    fail: async () => { fail(new Error('Request failed')); await flushPromises() },
  }
}

/** 请求没回来前再点一次：只发一次，按钮转圈；失败后能再点一次重发，成功后不再转圈（按钮还在的话）。 */
export async function expectSentOnce(find: () => HTMLButtonElement | null, api: unknown, result: unknown = {}) {
  const { fail } = await sendTwice(find, api)
  await fail()
  expect(find()!.classList).not.toContain('is-loading')
  const { release } = await sendTwice(find, api)
  await release(result)
  expect(find()?.classList.contains('is-loading') ?? false).toBe(false)
}

async function sendTwice(find: () => HTMLButtonElement | null, api: unknown) {
  const held = hold(api)
  const { call } = held
  const before = call.mock.calls.length
  await press(find()!)
  expect(call).toHaveBeenCalledTimes(before + 1)
  await press(find()!)
  expect(call).toHaveBeenCalledTimes(before + 1)
  expect(find()!.classList).toContain('is-loading')
  return held
}
