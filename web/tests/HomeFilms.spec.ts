import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { expect, it, vi } from 'vitest'
import HomeFilms from '@/components/HomeFilms.vue'
import { i18n } from '@/i18n'

it('loads only the selected film, offers captions and stops audio on close', async () => {
  const pause = vi.spyOn(HTMLMediaElement.prototype, 'pause').mockImplementation(() => {})
  const wrapper = mount(HomeFilms, { attachTo: document.body, global: { plugins: [ElementPlus, i18n], stubs: { transition: false } } })
  try {
    const buttons = wrapper.findAll('button[aria-haspopup="dialog"]')
    expect(buttons.map(b => b.get('img').attributes('src'))).toEqual(['/films/platform.jpg', '/films/checkout.jpg'])
    expect(document.querySelector('video')).toBeNull()
    for (const [index, id] of ['platform', 'checkout'].entries()) {
      await buttons[index].trigger('click')
      await flushPromises()
      const video = document.querySelector('video')!
      expect(video.getAttribute('src')).toBe('/films/' + id + '.mp4')
      expect(video.hasAttribute('controls')).toBe(true)
      expect(video.hasAttribute('playsinline')).toBe(true)
      expect(video.querySelector('track[srclang="zh"]')?.getAttribute('src')).toBe('/films/' + id + '.vtt')
      expect(document.querySelector('[role="alert"]')).toBeNull()
      video.dispatchEvent(new Event('error'))
      await flushPromises()
      expect(document.querySelector('[role="alert"]')?.textContent).toContain(i18n.global.t('films.failed'))
      expect(document.querySelector('a[download]')?.getAttribute('href')).toBe(video.getAttribute('src'))
      document.querySelector<HTMLButtonElement>('.el-dialog__headerbtn')!.click()
      await flushPromises()
      expect(pause).toHaveBeenCalledTimes(index + 1)
      expect(document.querySelector('video')).toBeNull()
    }
  } finally {
    wrapper.unmount()
    pause.mockRestore()
  }
})
