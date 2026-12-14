import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { createMemoryHistory, createRouter } from 'vue-router'

vi.mock('@/api/workTasks', () => ({ workTasks: { get: vi.fn() } }))

import { ApiError } from '@/api/client'
import { workTasks } from '@/api/workTasks'
import TaskJumpDialog, { TASK_JUMP_HOLD_MS } from '@/components/TaskJumpDialog.vue'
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

  const get = vi.mocked(workTasks.get)
  const hint = () => document.querySelector('[data-test="task-jump-hint"]')!.textContent
  async function enter(value: string) {
    taskJumpOpen.value = true
    await flushPromises()
    field().value = value
    field().dispatchEvent(new Event('input'))
    field().dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter' }))
    await flushPromises()
  }
  const hold = () => new Promise((resolve) => setTimeout(resolve, TASK_JUMP_HOLD_MS + 50))

  it('turns the input into the task code and title, then jumps', async () => {
    const router = setup()
    get.mockResolvedValue({ code: 'T-1599', title: 'Fix the login page' } as never)
    await enter('1599')
    expect(get).toHaveBeenCalledWith('T-1599', undefined, 1)
    const found = document.querySelector('[data-test="task-jump-found"]')!
    expect(found.textContent).toContain('T-1599')
    expect(found.textContent).toContain('Fix the login page')
    expect(document.querySelector('[data-test="task-jump-input"]')).toBeNull()
    expect(router.currentRoute.value.path).toBe('/')
    await hold()
    await flushPromises()
    expect(router.currentRoute.value.path).toBe('/work-tasks/T-1599')
    expect(mask()).toBeNull()
  })

  it('does not jump when closed before the title has been shown long enough', async () => {
    const router = setup()
    get.mockResolvedValue({ code: 'T-7', title: 'x' } as never)
    await enter('T-7')
    press({ key: 'Escape' })
    await hold()
    await flushPromises()
    expect(router.currentRoute.value.path).toBe('/')
  })

  it('stays open and says so when the task does not exist', async () => {
    const router = setup()
    get.mockRejectedValue(new ApiError(404, 404, 'not found'))
    await enter('99999')
    expect(hint()).toContain(i18n.global.t('taskJump.notFound', { code: 'T-99999' }))
    expect(document.querySelector('[data-test="task-jump-found"]')).toBeNull()
    await hold()
    expect(router.currentRoute.value.path).toBe('/')
    expect(mask()).not.toBeNull()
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
