import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus, { ElMessage, ElMessageBox } from 'element-plus'
import type { Component } from 'vue'
import { createMemoryHistory, createRouter } from 'vue-router'
import { i18n } from '@/i18n'

// 对话框、下拉、提示和确认框都渲染在 body 下：按用户看得见的内容从 document 里找。
export const q = <T extends Element = HTMLElement>(selector: string) => document.querySelector<T>(selector)
export const all = <T extends Element = HTMLElement>(selector: string) => [...document.querySelectorAll<T>(selector)]

const router = createRouter({
  history: createMemoryHistory(),
  routes: [{ path: '/:rest(.*)*', component: { template: '<div />' } }, { path: '/bots/:id', name: 'bot-detail', component: { template: '<div />' } }],
})

export async function open(component: Component, props: Record<string, unknown> = {}) {
  const wrapper = mount(component, { props, global: { plugins: [ElementPlus, i18n, router] }, attachTo: document.body })
  await flushPromises()
  return wrapper
}

export async function click(target: Element | null | undefined) {
  if (!target) throw new Error('element not found')
  ;(target as HTMLElement).click()
  await flushPromises()
}

/** 按文字找按钮；同名的取第 index 个。 */
export function button(text: string, index = 0) {
  const found = all<HTMLButtonElement>('button').filter(b => b.textContent!.trim() === text)[index]
  if (!found) throw new Error(`button "${text}" not found`)
  return found
}

export async function type(input: HTMLInputElement | null, value: string) {
  if (!input) throw new Error('input not found')
  input.value = value
  input.dispatchEvent(new Event('input'))
  input.dispatchEvent(new Event('change'))
  await flushPromises()
}

/** 屏幕上的提示，形如 `error: 说明`。 */
export const notices = () => all('.el-message').map((el) => {
  const kind = ['success', 'warning', 'error', 'info'].find(k => el.classList.contains(`el-message--${k}`))
  return `${kind}: ${el.textContent!.trim()}`
})

/** 真的去点确认框上的按钮。 */
export async function answerBox(choice: 'confirm' | 'cancel') {
  const buttons = all<HTMLButtonElement>('.el-message-box__btns button')
  if (!buttons.length) throw new Error('no message box is open')
  await click(choice === 'confirm' ? buttons[buttons.length - 1] : buttons[0])
}

export function cleanPage() {
  ElMessage.closeAll()
  ElMessageBox.close()
  document.body.innerHTML = ''
}
