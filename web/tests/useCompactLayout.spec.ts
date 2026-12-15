import { flushPromises, mount } from '@vue/test-utils'
import { defineComponent } from 'vue'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { useCompactLayout } from '@/composables/useCompactLayout'

/** jsdom 没有 matchMedia：装一个假的，只认手机宽度这一条查询，set() 模拟屏幕宽度跨过断点。 */
function fakeMatchMedia(matches: boolean) {
  const listeners = new Set<() => void>()
  const phone = {
    matches,
    addEventListener: (_type: string, listener: () => void) => { listeners.add(listener) },
    removeEventListener: (_type: string, listener: () => void) => { listeners.delete(listener) },
  }
  const other = { matches: false, addEventListener: () => {}, removeEventListener: () => {} }
  vi.stubGlobal('matchMedia', vi.fn((query: string) => (query === '(max-width: 767px)' ? phone : other)))
  return { listeners, set(next: boolean) { phone.matches = next; listeners.forEach((listener) => listener()) } }
}

const Probe = defineComponent({ setup() { return { compact: useCompactLayout() } }, template: '<div />' })

describe('useCompactLayout', () => {
  afterEach(() => vi.unstubAllGlobals())

  it('follows the phone-width media query and stops listening once the component is gone', async () => {
    const screen = fakeMatchMedia(true)
    const wrapper = mount(Probe)
    expect(wrapper.vm.compact).toBe(true)
    screen.set(false); await flushPromises()
    expect(wrapper.vm.compact).toBe(false)
    screen.set(true); await flushPromises()
    expect(wrapper.vm.compact).toBe(true)
    wrapper.unmount()
    expect(screen.listeners.size).toBe(0)
  })

  it('is not compact where matchMedia does not exist', () => {
    const wrapper = mount(Probe)
    expect(wrapper.vm.compact).toBe(false)
    wrapper.unmount()
  })
})
