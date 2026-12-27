import { mount } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { describe, expect, it } from 'vitest'
import { DAILY_NOTES, RELEASE_NOTES, type ReleaseDay } from '@/content/releaseNotes'
import { i18n } from '@/i18n'
import zh from '@/i18n/zh'
import ReleaseNotesView from '@/views/ReleaseNotesView.vue'
// @ts-expect-error 发布脚本是纯 JS，没有类型声明
import { generateDays, renderBody } from '../scripts/github-releases.mjs'

// 每日记录由工作流生成后直接写进 main，读入时强制转换类型，写错了类型检查也不会报。
const TYPES: string[] = Object.values(zh.releaseNotes.types)
const AREAS: string[] = Object.values(zh.releaseNotes.areas)

/** 发布说明里的条目：所在分组、模块名和正文 */
function bullets(body: string) {
  let heading = ''
  const found: { heading: string; area: string; text: string }[] = []
  for (const line of body.split('\n')) {
    if (line.startsWith('### ')) heading = line.slice(4)
    const match = /^- \*\*(.*?)\*\*：(.*)$/.exec(line)
    if (match) found.push({ heading, area: match[1]!, text: match[2]! })
  }
  return found
}

/** 按给定标题各造一个当天合并的 PR，走一遍生成脚本 */
function generate(titles: string[]): ReleaseDay {
  const pulls = titles.map((title, index) => ({ number: index + 1, title, base: 'main', merged_at: '2026-12-20T04:00:00Z' }))
  return generateDays(['2026-12-20'], pulls)[0]
}

describe('版本更新的每条记录', () => {
  it('页面上的类型和模块都显示中文名，正文不空，PR 链接指向具体编号', () => {
    const wrapper = mount(ReleaseNotesView, { global: { plugins: [i18n, ElementPlus] } })
    const items = RELEASE_NOTES.flatMap(day => day.items)
    const badges = wrapper.findAll('.day-card .badge').map(el => el.text())
    const areas = wrapper.findAll('.day-card .area').map(el => el.text())
    const texts = wrapper.findAll('.day-card li .text').map(el => el.text())
    const links = wrapper.findAll('.day-card .prs a').map(el => el.attributes('href')!)
    expect([badges.length, areas.length]).toEqual([items.length, items.length])
    expect(badges.filter(label => !TYPES.includes(label))).toEqual([])
    expect(areas.filter(label => !AREAS.includes(label))).toEqual([])
    expect(texts).toHaveLength(items.length)
    expect(texts.filter(text => !text)).toEqual([])
    expect(links.length).toBeGreaterThan(0)
    expect(links.filter(href => !/\/pull\/[1-9]\d*$/.test(href))).toEqual([])
    wrapper.unmount()
  })

  it('发布说明不漏条目：自动生成的每一条都在', () => {
    expect(DAILY_NOTES.length).toBeGreaterThan(0)
    for (const day of DAILY_NOTES) {
      const listed = bullets(renderBody(day)).map(item => item.text)
      expect(listed, day.date).toHaveLength(day.items.length)
      for (const item of day.items) {
        expect(listed.some(text => text.startsWith(item.text.replace(/。$/, ''))), `${day.date} ${item.text}`).toBe(true)
      }
    }
  })
})

describe('按 PR 标题生成的记录', () => {
  it('每种标题前缀都归进发布说明里有的分组', () => {
    const expected: [string, string][] = [
      ['feat: 甲', '新功能'], ['feat(api)!: 甲', '新功能'], ['新增甲', '新功能'],
      ['fix: 甲', '修复'], ['Fix(api)： 甲', '修复'], ['修复甲', '修复'],
      ['chore: 甲', '改进'], ['docs: 甲', '改进'], ['test: 甲', '改进'], ['ci: 甲', '改进'], ['perf: 甲', '改进'],
      ['refactor: 甲', '改进'], ['build: 甲', '改进'], ['style: 甲', '改进'], ['revert: 甲', '改进'], ['调整甲', '改进'],
    ]
    for (const [title, heading] of expected) {
      const [item, ...rest] = bullets(renderBody(generate([title])))
      expect(rest, title).toEqual([])
      expect(item?.heading, title).toBe(heading)
    }
  })

  it('按标题里的关键词归到模块，认不出的归平台', () => {
    const expected: [string, string][] = [
      ['feat(feishu): 甲', '飞书'], ['feat: 企微甲', '企业微信'], ['feat(assistant): 甲', '个人助理'], ['feat: 任务甲', '任务与调度'],
      ['feat(runtime): 甲', '运行时'], ['feat: 技能甲', '技能'], ['feat(systems): 甲', '业务系统'], ['feat(web): 甲', '管理台'], ['feat: 甲', '平台'],
    ]
    expect(new Set(expected.map(([, area]) => area))).toEqual(new Set(AREAS))
    for (const [title, area] of expected) {
      expect(bullets(renderBody(generate([title])))[0]?.area, title).toBe(area)
    }
  })

  it('当天没有合并 PR 时也写出一条说明', () => {
    expect(bullets(renderBody(generate([])))).toEqual([
      { heading: '改进', area: '平台', text: expect.stringContaining('没有 PR 合入') },
    ])
  })
})
