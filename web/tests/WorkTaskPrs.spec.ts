import { afterEach, describe, expect, it } from 'vitest'

import type { WorkTaskPr } from '@/api/workTasks'
import { closePage, openPage, press, t, taskDetail, taskRow, taskServer } from './workTaskPages'

const pr = (n: number, state: WorkTaskPr['state'], branch = `feat/p${n}`): WorkTaskPr => ({
  name: `shop#${n}`, url: `https://github.com/acme/shop/pull/${n}`, branch, state, at: '2026-11-02T00:00:00Z',
})

describe('任务页：PR 和分支', () => {
  afterEach(closePage)

  it('开着的分支能点开，合并了的只写名字，没看到分支的不写', async () => {
    taskServer({ 'GET /T-7': taskDetail(7, { prs: [pr(1, 'open', 'feat/a#b'), pr(2, 'merged'), pr(3, 'closed', '')] }) })
    const { wrapper } = await openPage('/work-tasks/T-7')
    const rows = wrapper.findAll('[data-test="work-task-prs"] li')
    expect(rows.map(row => row.findAll('a').map(a => a.attributes('href')))).toEqual([
      ['https://github.com/acme/shop/pull/1', 'https://github.com/acme/shop/tree/feat/a%23b'],
      ['https://github.com/acme/shop/pull/2'], ['https://github.com/acme/shop/pull/3'],
    ])
    expect(rows[1].text()).toContain('feat/p2')
    expect(rows[1].text()).toContain(t('workTasks.prStates.merged'))
    expect(rows.map(row => row.find('[data-test="copy-branch"]').exists())).toEqual([true, true, false])
    expect(rows.map(row => row.attributes('data-state'))).toEqual(['open', 'merged', 'closed'])
    expect(wrapper.findAll('.count').map(one => one.text())).toEqual(
      (['open', 'merged', 'closed'] as const).map(state => `1 ${t(`workTasks.prStates.${state}`)}`),
    )
  })

  it('多的先收起来；没有 PR 就不占地方', async () => {
    const server = taskServer({ 'GET /T-7': taskDetail(7, { prs: [1, 2, 3, 4, 5].map(n => pr(n, 'open')) }) })
    const { wrapper } = await openPage('/work-tasks/T-7')
    expect(wrapper.text()).toContain(t('workTasks.prsMore', { n: 1 }))
    expect(wrapper.text()).not.toContain('shop#5')
    await press(wrapper, 'all-prs')
    expect(wrapper.text()).toContain('shop#5')
    closePage()
    server.on('GET /T-7', taskDetail(7, { prs: [] }))
    expect((await openPage('/work-tasks/T-7')).wrapper.find('[data-test="work-task-prs"]').exists()).toBe(false)
  })
})

describe('优先级图标', () => {
  afterEach(closePage)

  it('列表里每件都有，三档各不相同', async () => {
    const items = (['urgent', 'high', 'normal'] as const).map((priority, i) => taskRow(i + 1, { priority }))
    taskServer({ 'GET ': { items, counts: {}, needs_me: 0 } })
    const { wrapper } = await openPage('/work-tasks')
    const icons = wrapper.findAll('[data-priority]')
    expect(icons.map(icon => icon.attributes('data-priority'))).toEqual(['urgent', 'high', 'normal'])
    expect(icons[0].attributes('aria-label')).toContain(t('workTasks.priorities.urgent'))
  })
})
