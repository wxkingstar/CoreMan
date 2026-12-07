import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { afterEach, describe, expect, it } from 'vitest'
import { createMemoryHistory, createRouter } from 'vue-router'
import TaskJumpDialog from '@/components/TaskJumpDialog.vue'
import { i18n } from '@/i18n'
import { parseTaskCode, taskJumpOpen } from '@/utils/taskJump'

describe('parseTaskCode', () => {
  it('accepts a code, a bare number, or a full task link', () => {
    expect(parseTaskCode('T-1599')).toBe('T-1599')
    expect(parseTaskCode(' t-1599 ')).toBe('T-1599')
    expect(parseTaskCode('t1599')).toBe('T-1599')
    expect(parseTaskCode('1599')).toBe('T-1599')
    expect(parseTaskCode('#1599')).toBe('T-1599')
    expect(parseTaskCode('https://example.com/work-tasks/T-1599?format=md#x')).toBe('T-1599')
  })
  it('rejects text without a task number', () => {
    expect(parseTaskCode('')).toBeNull()
    expect(parseTaskCode('hello')).toBeNull()
    expect(parseTaskCode('https://example.com/bots/12')).toBeNull()
    expect(parseTaskCode('SKU-T-1')).toBeNull()
  })
})

describe('TaskJumpDialog', () => {
  let wrapper: ReturnType<typeof mount> | undefined
  afterEach(() => { wrapper?.unmount(); wrapper = undefined; taskJumpOpen.value = false })

  function setup() {
    const stub = { template: '<div />' }
    const router = createRouter({
      history: createMemoryHistory(),
      routes: [{ path: '/', component: stub }, { path: '/work-tasks/:code', name: 'work-task', component: stub }],
    })
    wrapper = mount(TaskJumpDialog, { global: { plugins: [ElementPlus, i18n, router] }, attachTo: document.body })
    return router
  }
  const mask = () => document.querySelector('[data-test="task-jump-mask"]')
  const field = () => document.querySelector<HTMLInputElement>('[data-test="task-jump-input"]')!
  const press = (init: KeyboardEventInit) => window.dispatchEvent(new KeyboardEvent('keydown', { ...init, cancelable: true }))

  it('opens on Cmd+K / Ctrl+K with the input focused and closes on Esc', async () => {
    setup()
    expect(mask()).toBeNull()
    press({ key: 'k', metaKey: true })
    await flushPromises()
    expect(mask()).not.toBeNull()
    expect(document.activeElement).toBe(field())
    press({ key: 'Escape' })
    await flushPromises()
    expect(mask()).toBeNull()
    press({ key: 'k', ctrlKey: true })
    await flushPromises()
    expect(mask()).not.toBeNull()
  })

  it('jumps to the task on Enter', async () => {
    const router = setup()
    taskJumpOpen.value = true
    await flushPromises()
    field().value = '1599'
    field().dispatchEvent(new Event('input'))
    field().dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter' }))
    await flushPromises()
    expect(router.currentRoute.value.path).toBe('/work-tasks/T-1599')
    expect(mask()).toBeNull()
  })

  it('stays open and says so when no task number is found', async () => {
    const router = setup()
    taskJumpOpen.value = true
    await flushPromises()
    field().value = 'hello'
    field().dispatchEvent(new Event('input'))
    field().dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter' }))
    await flushPromises()
    expect(router.currentRoute.value.path).toBe('/')
    expect(document.querySelector('[data-test="task-jump-hint"]')!.textContent).toContain(i18n.global.t('taskJump.invalid'))
  })
})
