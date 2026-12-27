import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { mount } from '@vue/test-utils'
import { nextTick } from 'vue'
import { ElConfigProvider } from 'element-plus'
import { createPinia } from 'pinia'
import App from '@/App.vue'
import { getLocale, i18n, setLocale } from '@/i18n'

function flatten(value: object, prefix = ''): Record<string, string> {
  return Object.fromEntries(Object.entries(value).flatMap(([key, entry]) => {
    const path = prefix ? `${prefix}.${key}` : key
    return typeof entry === 'string' ? [[path, entry]] : Object.entries(flatten(entry, path))
  }))
}

beforeEach(() => {
  const values = new Map<string, string>()
  vi.stubGlobal('localStorage', {
    getItem: (key: string) => values.get(key) ?? null,
    setItem: (key: string, value: string) => values.set(key, value),
  })
})
afterEach(() => { vi.restoreAllMocks(); setLocale('zh'); vi.unstubAllGlobals() })

describe('default locale', () => {
  // 重新加载模块，取它在「浏览器语言是 languages、localStorage 里存着 saved」时选的初始语言。
  async function initialLocale(languages: string[], saved?: string) {
    if (saved) localStorage.setItem('coreman.locale', saved)
    vi.spyOn(navigator, 'languages', 'get').mockReturnValue(languages)
    vi.resetModules()
    return (await import('@/i18n')).getLocale()
  }

  it('keeps a saved choice ahead of the browser language', async () => {
    expect(await initialLocale(['en-US', 'en'], 'ja')).toBe('ja')
    expect(await initialLocale(['en-US', 'en'], 'zh')).toBe('zh')
    expect(await initialLocale(['zh-CN', 'zh'], 'en')).toBe('en')
  })

  it.each([
    ['a Chinese browser gets Chinese', ['zh-CN', 'zh'], 'zh'],
    ['a Traditional Chinese browser gets Chinese', ['zh-TW'], 'zh'],
    ['a Japanese browser gets Japanese', ['ja-JP', 'ja'], 'ja'],
    ['an English browser gets English', ['en-GB', 'en'], 'en'],
    ['any other language gets English', ['fr-FR', 'de'], 'en'],
    ['the first supported entry wins when the top preference is unsupported', ['ko-KR', 'ja', 'en-US'], 'ja'],
  ])('follows the browser when nothing is saved: %s', async (_case, languages, expected) => {
    expect(await initialLocale(languages)).toBe(expected)
  })
})

describe('all three locales', () => {
  const messages = i18n.global.messages.value as Record<'zh' | 'en' | 'ja', Record<string, object>>

  it('have exactly the same keys in every namespace', () => {
    const zh = flatten(messages.zh)
    for (const locale of ['en', 'ja'] as const) {
      const other = flatten(messages[locale])
      const missing = Object.keys(zh).filter((key) => !(key in other))
      const extra = Object.keys(other).filter((key) => !(key in zh))
      expect({ missing, extra }, locale).toEqual({ missing: [], extra: [] })
    }
  })

  it('keep the Chinese interpolation parameters in Japanese', () => {
    const ja = flatten(messages.ja)
    for (const [key, source] of Object.entries(flatten(messages.zh))) {
      expect(ja[key]?.match(/\{\w+\}/g)?.sort() ?? [], key).toEqual(source.match(/\{\w+\}/g)?.sort() ?? [])
    }
  })

  it('translate every namespace into Japanese instead of reusing the English text', () => {
    for (const [namespace, texts] of Object.entries(messages.ja)) {
      expect(texts, namespace).not.toEqual(messages.en[namespace])
    }
  })
})

describe('English locale', () => {
  it('covers every Chinese message and preserves interpolation parameters', () => {
    const zh = flatten(i18n.global.messages.value.zh)
    const en = flatten(i18n.global.messages.value.en)
    expect(Object.keys(en)).toEqual(expect.arrayContaining(Object.keys(zh)))
    for (const [key, source] of Object.entries(zh)) {
      expect(en[key], key).toBeTruthy()
      expect(en[key], key).not.toMatch(/[\p{Script=Han}\p{Script=Hiragana}\p{Script=Katakana}]/u)
      expect(en[key].match(/\{\w+\}/g)?.sort() ?? [], key).toEqual(source.match(/\{\w+\}/g)?.sort() ?? [])
    }
  })

  it('renders all English messages without falling back or parser errors', () => {
    setLocale('en')
    const error = vi.spyOn(console, 'error')
    const warn = vi.spyOn(console, 'warn')
    for (const key of Object.keys(flatten(i18n.global.messages.value.en))) {
      expect(i18n.global.t(key, { field: 'Username', name: 'Alex', value: 25, start: '2026-09-01', end: '2026-09-14', timezone: 'UTC', time: '12:00', n: 1, total: 2, count: 3, detail: 'OK', created: 1, updated: 2, unchanged: 3, line: 4 }), key).not.toBe(key)
    }
    expect(error).not.toHaveBeenCalled()
    expect(warn).not.toHaveBeenCalled()
  })

  it('persists English and restores it after reloading the module', async () => {
    setLocale('en')
    expect(getLocale()).toBe('en')
    expect(document.documentElement.lang).toBe('en')
    expect(localStorage.getItem('coreman.locale')).toBe('en')
    vi.resetModules()
    const reloaded = await import('@/i18n')
    expect(reloaded.getLocale()).toBe('en')
  })

  it('switches Element Plus components between all three languages', async () => {
    const wrapper = mount(App, { global: { plugins: [i18n, createPinia()], components: { ElConfigProvider }, stubs: { RouterView: true } } })
    for (const [locale, name, lang] of [['en', 'en', 'en'], ['ja', 'ja', 'ja'], ['zh', 'zh-cn', 'zh-CN']] as const) {
      setLocale(locale)
      await nextTick()
      expect(wrapper.findComponent(ElConfigProvider).props('locale')?.name).toBe(name)
      expect(document.documentElement.lang).toBe(lang)
    }
    wrapper.unmount()
  })

  it('keeps switching usable when storage is unavailable', () => {
    vi.spyOn(localStorage, 'setItem').mockImplementation(() => { throw new Error('Storage unavailable') })
    expect(() => setLocale('en')).not.toThrow()
    expect(i18n.global.t('common.save')).toBe('Save')
  })
})

// 写错的文案（例如直接写 @）在开发和测试环境只在控制台报一声、照样显示原文；
// 正式构建里 t() 直接抛错，用到它的那一块不渲染。
it('compiles every message in every language', () => {
  const log = vi.spyOn(console, 'error').mockImplementation(() => {})
  const broken: string[] = []
  for (const locale of ['zh', 'en', 'ja'] as const) {
    for (const path of Object.keys(flatten(i18n.global.getLocaleMessage(locale)))) {
      log.mockClear()
      i18n.global.t(path, {}, { locale })
      if (log.mock.calls.length) broken.push(`${locale} ${path}`)
    }
  }
  expect(broken).toEqual([])
  expect(i18n.global.t('runtimeNodes.nameAuto', {}, { locale: 'zh' })).toBe('自动使用 用户@主机')
  expect(i18n.global.t('runtimeNodes.nameAuto', {}, { locale: 'ja' })).toBe('ユーザー@ホストを自動設定')
  expect(i18n.global.t('groupObserve.outcomes.mentioned', {}, { locale: 'zh' })).toBe('有人 @ 调度员，不判断直接调度')
})
