import { readdirSync, readFileSync, statSync } from 'node:fs'
import { dirname, join, posix, relative, resolve, sep } from 'node:path'
import { fileURLToPath } from 'node:url'
import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { describe, expect, it, vi } from 'vitest'
import HomeFilms from '@/components/HomeFilms.vue'
import LoginScan from '@/components/LoginScan.vue'
import ProviderBadge from '@/components/ProviderBadge.vue'
import { i18n } from '@/i18n'
import { BACKENDS } from '@/utils/models'

// 地址写错或文件没提交时，页面照样能渲染，用户点开才看到 404，所以逐个核对 web/public 下真有这个文件。
vi.mock('@/api/admin', () => ({ auth: { feishuQr: vi.fn().mockRejectedValue(new Error('x')), wecomQr: vi.fn().mockRejectedValue(new Error('x')) } }))

const WEB = resolve(dirname(fileURLToPath(import.meta.url)), '..')
const PUBLIC = join(WEB, 'public')
// 这两份由接口按文档站的源文件返回，不在 web/public 下。
const SERVED_BY_API = ['/integration/api-tasks-agent-guide.md', '/integration/business-system-openapi-contract.md']

function filesUnder(root: string): string[] {
  return readdirSync(root, { recursive: true, encoding: 'utf8' }).map(name => join(root, name)).filter(path => statSync(path).isFile())
}
function urlOf(path: string) {
  return '/' + relative(PUBLIC, path).split(sep).join('/')
}
// 按目录列出的名字比对，大小写不分的磁盘上也能看出大小写写错；空文件不算在。
const published = new Set(filesUnder(PUBLIC).filter(path => statSync(path).size > 0).map(urlOf))

function missing(urls: Iterable<string>) {
  return [...new Set(urls)].filter(url => !published.has(url) && !SERVED_BY_API.includes(url))
}

describe('页面用到的静态文件都在 web/public 下', () => {
  it('源码里写死的站内文件地址', () => {
    const sources = [join(WEB, 'index.html'), ...filesUnder(join(WEB, 'src')).filter(path => /\.(vue|ts)$/.test(path))]
    // /src 是开发入口，/api 是接口，都不是静态文件。
    const urls = sources.flatMap(path => [...readFileSync(path, 'utf8').matchAll(/["'`](\/(?!src\/|api\/)[\w./-]*\.[a-z][a-z0-9]{1,4})(?=["'`?#])/g)].map(match => match[1]!))
    expect(urls).toEqual(expect.arrayContaining(['/assistant-intro/index.html', '/integration/business-system-contract.spectral.yaml', '/coreman-mark.svg']))
    expect(missing(urls)).toEqual([])
  })

  it('介绍页自己引用的图片和图标', () => {
    const pages = filesUnder(PUBLIC).filter(path => path.endsWith('.html'))
    expect(pages.map(urlOf)).toContain('/assistant-intro/index.html')
    for (const page of pages) {
      const dom = new DOMParser().parseFromString(readFileSync(page, 'utf8'), 'text/html')
      const urls = [...dom.querySelectorAll('[src], link[href]')].map(el => el.getAttribute('src') ?? el.getAttribute('href')!)
        .filter(url => !/^(https?:|data:)/.test(url)).map(url => posix.resolve(posix.dirname(urlOf(page)), url))
      expect(urls.length, page).toBeGreaterThan(0)
      expect(missing(urls), page).toEqual([])
    }
  })

  it('首页影片的封面、视频、字幕和下载', async () => {
    const pause = vi.spyOn(HTMLMediaElement.prototype, 'pause').mockImplementation(() => {})
    const wrapper = mount(HomeFilms, { attachTo: document.body, global: { plugins: [ElementPlus, i18n], stubs: { transition: false } } })
    try {
      const urls = wrapper.findAll('img').map(img => img.attributes('src')!)
      const buttons = wrapper.findAll('button[aria-haspopup="dialog"]')
      expect(buttons.length).toBeGreaterThan(0)
      for (const button of buttons) {
        await button.trigger('click')
        await flushPromises()
        const video = document.querySelector('video')!
        urls.push(video.getAttribute('src')!, video.getAttribute('poster')!, video.querySelector('track')!.getAttribute('src')!, document.querySelector('a[download]')!.getAttribute('href')!)
        document.querySelector<HTMLButtonElement>('.el-dialog__headerbtn')!.click()
        await flushPromises()
      }
      expect(missing(urls)).toEqual([])
    } finally {
      wrapper.unmount()
      pause.mockRestore()
    }
  })

  it('登录平台和模型后端的图标', async () => {
    const wrappers = [
      ...(['feishu', 'wecom'] as const).map(platform => mount(LoginScan, { props: { platform, redirect: '/' }, global: { plugins: [ElementPlus, i18n] } })),
      // 没有登记图标的后端也要有一张兜底图。
      ...[...BACKENDS, 'unknown'].map(provider => mount(ProviderBadge, { props: { provider }, global: { plugins: [i18n] } })),
    ]
    await flushPromises()
    for (const wrapper of wrappers) {
      const urls = wrapper.findAll('img').map(img => img.attributes('src')!)
      expect(urls.length, wrapper.html()).toBeGreaterThan(0)
      expect(missing(urls)).toEqual([])
      wrapper.unmount()
    }
  })
})
