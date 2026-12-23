import { mount } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { afterEach, expect, it, vi } from 'vitest'
import FilterPanel from '@/components/FilterPanel.vue'
import { i18n } from '@/i18n'

afterEach(() => vi.unstubAllGlobals())

function mountPanel(phone: boolean, active = 0) {
  vi.stubGlobal('matchMedia', () => ({ matches: phone, addEventListener: () => {}, removeEventListener: () => {} }))
  const wrapper = mount(FilterPanel, { props: { active, open: false, 'onUpdate:open': (open: boolean) => wrapper.setProps({ open }) }, slots: { default: '<p class="fields">fields</p>' }, global: { plugins: [ElementPlus, i18n] }, attachTo: document.body })
  return wrapper
}

it('folds the filters behind one button on phones and says how many are in use', async () => {
  const wrapper = mountPanel(true, 2)
  const toggle = wrapper.get('[data-test="filter-toggle"]')
  expect(toggle.text()).toBe('筛选（已用 2 项）')
  expect(wrapper.get('.fields').isVisible()).toBe(false)
  await toggle.trigger('click')
  expect(wrapper.get('.fields').isVisible()).toBe(true)
  expect(toggle.attributes('aria-expanded')).toBe('true')
  // 页面搜索后收起。
  await wrapper.setProps({ open: false })
  expect(wrapper.get('.fields').isVisible()).toBe(false)
  wrapper.unmount()
})

it('always shows the filters on wide screens', () => {
  const wrapper = mountPanel(false)
  expect(wrapper.find('[data-test="filter-toggle"]').exists()).toBe(false)
  expect(wrapper.get('.fields').isVisible()).toBe(true)
  wrapper.unmount()
})
