import { describe, expect, it } from 'vitest'
import { mount } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { i18n } from '@/i18n'
import { MENU } from '@/layouts/AdminLayout.vue'
import ReleaseNotesView from '@/views/ReleaseNotesView.vue'
import { RELEASE_NOTES } from '@/content/releaseNotes'

describe('release notes data', () => {
  it('lists each day once, newest first, back to the first public version', () => {
    const dates = RELEASE_NOTES.map(day => day.date)
    expect(dates.every(date => /^\d{4}-\d{2}-\d{2}$/.test(date))).toBe(true)
    expect([...dates].sort().reverse()).toEqual(dates)
    expect(new Set(dates).size).toBe(dates.length)
    expect(dates[dates.length - 1]).toBe('2026-09-14')
    for (const day of RELEASE_NOTES) {
      expect(day.title.trim(), day.date).not.toBe('')
      expect(day.items.length, day.date).toBeGreaterThan(0)
      for (const item of day.items) expect(item.text.trim(), day.date).not.toBe('')
    }
  })
})

describe('ReleaseNotesView', () => {
  it('is open to every signed-in user', () => {
    expect(MENU.find(item => item.key === 'releaseNotes')).toEqual({ key: 'releaseNotes', path: '/release-notes' })
  })

  it('filters by type and by keyword', async () => {
    const wrapper = mount(ReleaseNotesView, { global: { plugins: [i18n, ElementPlus] } })
    expect(wrapper.findAll('.day')).toHaveLength(RELEASE_NOTES.length)
    expect(wrapper.find('[data-test="day-2026-09-16"]').text()).toContain('v0.1.0')

    await wrapper.findAll('.el-radio-button__original-radio').find(input => (input.element as HTMLInputElement).value === 'fixed')!.setValue(true)
    const fixedItems = RELEASE_NOTES.flatMap(day => day.items).filter(item => item.type === 'fixed').length
    expect(wrapper.findAll('.badge.fixed')).toHaveLength(fixedItems)
    expect(wrapper.findAll('.badge.new')).toHaveLength(0)

    await wrapper.find('.search input').setValue('#454')
    expect(wrapper.findAll('.day')).toHaveLength(0)
    expect(wrapper.find('.empty').exists()).toBe(true)
  })
})
