import { describe, expect, it } from 'vitest'
import { RELEASE_NOTES, VERSIONED_FROM, combineNotes, versionsOf } from '../src/content/releaseNotes.ts'
import { beijingToday, generateDays, missingDates, pendingBuilds, plan, renderBody, tagFor, titleFor } from '../scripts/github-releases.mjs'

const day = {
  date: '2026-11-02',
  title: '示例',
  items: [
    { type: 'fixed', area: 'feishu', text: '修了一个问题。', prs: [3] },
    { type: 'new', area: 'runtime', text: '新功能一', prs: [1, 2] },
    { type: 'improved', area: 'console', text: '改进一。' },
  ],
}

describe('GitHub Release 每日更新记录', () => {
  it('按北京时间合并时间归档，只取 main 上已合并的 PR，重复页去重', () => {
    const pr = { number: 800, base: 'main', merged_at: '2026-12-19T16:00:00Z', title: 'fix(feishu): 修复提醒' }
    const days = generateDays(['2026-12-19', '2026-12-20'], [
      pr, pr, { ...pr, number: 801, base: 'dev' }, { ...pr, number: 802, merged_at: null },
      { ...pr, number: 803, merged_at: '2026-12-19T15:59:59Z', title: 'feat(web): 新增列表' },
      { ...pr, number: 804, merged_at: '2026-12-20T16:00:00Z' },
    ])
    expect(days[0].items).toEqual([{ type: 'new', area: 'console', text: '新增列表', prs: [803] }])
    expect(days[1].items).toEqual([{ type: 'fixed', area: 'feishu', text: '修复提醒', prs: [800] }])
  })

  it('已有说明保留原文，只补上未覆盖的 PR', () => {
    const pr = { base: 'main', merged_at: '2026-12-19T05:00:00Z', title: '补充说明' }
    const days = combineNotes(generateDays(['2026-12-19'], [{ ...pr, number: 774 }, { ...pr, number: 777 }]))
    const items = days.find(day => day.date === '2026-12-19').items
    expect(items.filter(item => item.prs?.includes(774))).toHaveLength(1)
    expect(items.find(item => item.prs?.includes(774)).text).toContain('Token')
    expect(items.at(-1).prs).toEqual([777])
  })

  it('漏跑和无 PR 都按自然日补齐，重跑不再生成，当天不发', () => {
    const dates = missingDates([{ date: '2026-12-19' }], '2026-12-23')
    expect(dates).toEqual(['2026-12-20', '2026-12-21', '2026-12-22'])
    const generated = generateDays(dates, [])
    expect(generated.every(entry => entry.items[0].text.includes('没有 PR'))).toBe(true)
    expect(missingDates([...generated, { date: '2026-12-19' }], '2026-12-23')).toEqual([])
    const versions = versionsOf(combineNotes(generated))
    expect(dates.map(date => versions.get(date))).toEqual(['v1.0.4', 'v1.0.5', 'v1.0.6'])
  })

  it('建好 Release 后中断会续建，按版本顺序构建，已完成的不重复发', () => {
    const days = combineNotes(generateDays(['2026-12-20', '2026-12-21'], []))
    const existing = new Map([['v1.0.2', { complete: true }], ['v1.0.3', { complete: false }]])
    expect(pendingBuilds(days, existing, '2026-12-21')).toEqual(['v1.0.3', 'v1.0.4'])
    existing.set('v1.0.4', { complete: true })
    expect(pendingBuilds(days, existing, '2026-12-21')).toEqual([])
  })

  it('按新功能、改进、修复分组，模块用中文名，PR 编号放在句号前', () => {
    const body = renderBody(day)
    expect(body.indexOf('### 新功能')).toBeLessThan(body.indexOf('### 改进'))
    expect(body.indexOf('### 改进')).toBeLessThan(body.indexOf('### 修复'))
    expect(body).toContain('- **运行时**：新功能一（#1、#2）')
    expect(body).toContain('- **管理台**：改进一。')
    expect(body).toContain('- **飞书**：修了一个问题（#3）。')
  })

  it('只发已经过完的日期，打过版本标签的那天跳过，且不标为 Latest', () => {
    const days = [
      { ...day, date: '2026-11-03' },
      { ...day, date: '2026-11-01', version: 'v0.3.0' },
      day,
      { ...day, date: '2026-11-04' },
    ]
    const actions = plan(days, new Map(), '2026-11-04')
    expect(actions.map(action => [action.kind, action.tag])).toEqual([
      ['create', 'daily-2026-11-02'],
      ['create', 'daily-2026-11-03'],
    ])
    for (const action of actions) {
      expect(action).not.toHaveProperty('latest')
    }
  })

  it('已发布且内容一致时不动，标题或内容变了就更新', () => {
    const same = new Map([[tagFor(day), { name: titleFor(day), body: `${renderBody(day).replace(/\n/g, '\r\n')}\n` }]])
    expect(plan([day], same, '2026-11-03')).toEqual([])
    const stale = new Map([[tagFor(day), { name: titleFor(day), body: '旧内容' }]])
    expect(plan([day], stale, '2026-11-03').map(action => action.kind)).toEqual(['update'])
  })

  it('从 VERSIONED_FROM 起每天一个补丁版本，没写 version 的接着前一天加第三位，只新建过完的日子', () => {
    const days = [
      { ...day, date: '2026-12-15' },
      { ...day, date: VERSIONED_FROM, version: 'v1.0.0' },
      { ...day, date: '2026-12-17' },
      { ...day, date: '2026-12-19' },
      { ...day, date: '2026-12-20' },
    ]
    expect([...versionsOf(days)]).toEqual([[VERSIONED_FROM, 'v1.0.0'], ['2026-12-17', 'v1.0.1'], ['2026-12-19', 'v1.0.2'], ['2026-12-20', 'v1.0.3']])
    const existing = new Map([['daily-2026-12-15', { name: titleFor(days[0]), body: renderBody(days[0]) }]])
    const actions = plan(days, existing, '2026-12-20')
    expect(actions.map(action => [action.kind, action.tag, action.versioned])).toEqual([
      ['create', 'v1.0.0', true],
      ['create', 'v1.0.1', true],
      ['create', 'v1.0.2', true],
    ])
    expect(actions[1].title).toBe('v1.0.1 · 2026-12-17 · 示例')
    expect(actions[1].body).toContain('upgrade all')
  })

  it('当天还没过完但已手动打了版本标签时，只更新说明', () => {
    const days = [{ ...day, date: VERSIONED_FROM, version: 'v1.0.0' }]
    const generated = new Map([['v1.0.0', { name: 'v1.0.0', body: '自动生成的说明' }]])
    expect(plan(days, generated, VERSIONED_FROM).map(action => [action.kind, action.tag])).toEqual([['update', 'v1.0.0']])
    expect(plan(days, new Map(), VERSIONED_FROM)).toEqual([])
  })

  it('跳版本要比前一天大，第一天要写明版本', () => {
    expect([...versionsOf([{ ...day, date: VERSIONED_FROM, version: 'v1.0.0' }, { ...day, date: '2026-12-18', version: 'v1.1.0' }, { ...day, date: '2026-12-19' }]).values()])
      .toEqual(['v1.0.0', 'v1.1.0', 'v1.1.1'])
    expect(() => versionsOf([{ ...day, date: VERSIONED_FROM, version: 'v1.0.0' }, { ...day, date: '2026-12-18', version: 'v0.9.0' }])).toThrow('没有比前一天')
    expect(() => versionsOf([{ ...day, date: VERSIONED_FROM }])).toThrow('写明 version')
  })

  it('现有记录能推出版本号', () => {
    expect(versionsOf(RELEASE_NOTES).get(VERSIONED_FROM)).toBe('v1.0.0')
  })

  it('北京时间换日按东八区算', () => {
    expect(beijingToday(new Date('2026-11-30T15:59:59Z'))).toBe('2026-11-30')
    expect(beijingToday(new Date('2026-11-30T16:00:00Z'))).toBe('2026-12-01')
  })

  it('现有每一天都能生成完整的说明', () => {
    for (const entry of RELEASE_NOTES) {
      const body = renderBody(entry)
      expect(body, entry.date).not.toContain('undefined')
      expect(body, entry.date).toContain('### ')
    }
  })
})
