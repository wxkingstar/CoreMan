import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { describe, expect, it, vi } from 'vitest'

// 真实记录每天都在加，条数和编号会变；筛选规则用一份固定的小数据来核对。
vi.mock('@/content/releaseNotes', async (original) => ({
  ...await original<object>(),
  RELEASE_NOTES: [
    { date: '2026-10-04', version: 'v9.0.1', title: '同一天改了几处', items: [
      { type: 'new', area: 'runtime', text: '新增一种运行时', prs: [454, 459] },
      { type: 'fixed', area: 'console', text: '列表不再闪动', prs: [460] },
    ] },
    { date: '2026-10-03', version: 'v9.0.0', title: 'Webhook 通知上线', items: [{ type: 'new', area: 'platform', text: '可以订阅事件', prs: [45] }] },
    { date: '2026-10-02', title: '小修', items: [{ type: 'improved', area: 'runtime', text: '支持 MCP 工具' }] },
    { date: '2026-10-01', title: '开始', items: [{ type: 'fixed', area: 'platform', text: '第一次修复', prs: [4] }] },
  ],
}))

import { i18n } from '@/i18n'
import ReleaseNotesView from '@/views/ReleaseNotesView.vue'

const open = () => mount(ReleaseNotesView, { global: { plugins: [i18n, ElementPlus] }, attachTo: document.body })
/** 页面上列出的每条说明：日期 + 正文。 */
const shown = (w: VueWrapper) => w.findAll('.day').flatMap(day => day.findAll('.text').map(text => `${day.get('time').attributes('datetime')} ${text.text()}`))
const search = (w: VueWrapper, word: string) => w.get('.search input').setValue(word)
async function pickArea(name: string) {
  Array.from(document.querySelectorAll<HTMLElement>('.el-select-dropdown__item')).find(o => o.textContent?.trim() === name)!.click()
  await flushPromises()
}
const everything = ['2026-10-04 新增一种运行时', '2026-10-04 列表不再闪动', '2026-10-03 可以订阅事件', '2026-10-02 支持 MCP 工具', '2026-10-01 第一次修复']

describe('release note filters', () => {
  it('finds exactly the entry with the searched number, with or without the hash', async () => {
    const wrapper = open()
    expect(shown(wrapper)).toEqual(everything)
    for (const word of ['#454', '454', ' 459 ']) {
      await search(wrapper, word)
      expect(shown(wrapper)).toEqual(['2026-10-04 新增一种运行时'])
    }
    // 编号要整个对上：搜 45 不带出 454、459。
    await search(wrapper, '45')
    expect(shown(wrapper)).toEqual(['2026-10-03 可以订阅事件'])
    wrapper.unmount()
  })

  it('matches words in an entry or in the title of its day, ignoring case', async () => {
    const wrapper = open()
    await search(wrapper, 'mcp')
    expect(shown(wrapper)).toEqual(['2026-10-02 支持 MCP 工具'])
    await search(wrapper, 'WEBHOOK')
    expect(shown(wrapper)).toEqual(['2026-10-03 可以订阅事件'])
    wrapper.unmount()
  })

  it('narrows to one module and combines it with the other filters', async () => {
    const wrapper = open()
    await wrapper.get('.area-select .el-select__wrapper').trigger('click'); await flushPromises()
    await pickArea('运行时')
    expect(shown(wrapper)).toEqual(['2026-10-04 新增一种运行时', '2026-10-02 支持 MCP 工具'])
    await search(wrapper, '#454')
    expect(shown(wrapper)).toEqual(['2026-10-04 新增一种运行时'])
    wrapper.unmount()
  })

  it('brings everything back from an empty result with one click', async () => {
    const wrapper = open()
    await wrapper.findAll<HTMLInputElement>('.el-radio-button__original-radio').find(input => input.element.value === 'fixed')!.setValue(true)
    await wrapper.get('.area-select .el-select__wrapper').trigger('click'); await flushPromises()
    await pickArea('平台')
    expect(shown(wrapper)).toEqual(['2026-10-01 第一次修复'])
    await search(wrapper, '#454')
    expect(shown(wrapper)).toEqual([])
    await wrapper.get('.empty button').trigger('click')
    expect(shown(wrapper)).toEqual(everything)
    expect(wrapper.get<HTMLInputElement>('.search input').element.value).toBe('')
    wrapper.unmount()
  })
})
