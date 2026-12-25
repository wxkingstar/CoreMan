import { mount } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { describe, expect, it, vi } from 'vitest'

vi.mock('@/api/workTasks', () => ({ workTasks: { answer: vi.fn() } }))

import { type WorkTaskAsk as Ask, type WorkTaskAskMerge } from '@/api/workTasks'
import { i18n } from '@/i18n'
import WorkTaskAskCard from '@/components/workTasks/WorkTaskAsk.vue'

function ask(plan: NonNullable<Ask['release']>['plan']): Ask {
  return {
    id: 'a1', kind: 'question', to: null, question: '发吗？', why: '', context: '',
    options: [{ key: 'release_ok', label: '同意发布' }],
    release: { repo_url: 'https://github.com/o/r', owner: 'o', repo: 'r', env: 'prod', plan },
    other: true, needs_text: ['other'], mine: true, can_answer: true,
  }
}

const mountAsk = (a: Ask, compact = false) =>
  mount(WorkTaskAskCard, { props: { code: 'T-7-Q1', ask: a, compact }, global: { plugins: [ElementPlus, i18n] } })

describe('WorkTaskAsk release plan', () => {
  it('lists the PRs going live with the release', () => {
    const wrapper = mountAsk(ask({
      count: 2, online: '0123456789ab', target: 'abc123def456',
      prs: [
        { number: 7, title: '改退货页面', url: 'https://github.com/o/r/pull/7', by: 'alice' },
        { number: 9, title: '修价格', url: '', by: '' },
      ],
    }))
    const plan = wrapper.find('[data-test="ask-release-plan"]')
    expect(plan.text()).toContain('这次会一起上线 2 个 PR')
    expect(plan.text()).toContain('0123456789ab → abc123def456')
    expect(plan.findAll('li')).toHaveLength(2)
    expect(plan.find('a').attributes('href')).toBe('https://github.com/o/r/pull/7')
  })

  it('marks the PRs that have not passed the retest yet', () => {
    const items = mountAsk(ask({
      count: 2,
      prs: [
        { number: 7, title: '改退货页面', url: '', by: '' },
        { number: 9, title: '修价格', url: '', by: '', untested: true },
      ],
    })).findAll('[data-test="ask-release-plan"] li')
    expect(items[0].text()).not.toContain('复测')
    expect(items[1].text()).toContain('还没在测试环境复测通过')
  })

  it('warns about live commits that would go away even when no PR matches them', () => {
    const shown = (plan: NonNullable<Ask['release']>['plan']) => mountAsk(ask(plan)).find('[data-test="ask-release-plan"]').text()
    const only = shown({ prs: [], count: 0, rolled_back_commits: 2 })
    expect(only).toContain('会撤下线上已有的 2 个提交')
    expect(only).not.toContain('和线上一样')
    const both = shown({ prs: [{ number: 7, title: '改退货页面', url: '', by: '' }], count: 1, rolled_back_commits: 2 })
    expect(both).toContain('会撤下线上已有的 2 个提交')
    expect(both).toContain('#7 改退货页面')
  })

  it('says why the PRs could not be listed, and hides it in the compact list', () => {
    const a = ask({ error: '无权限' })
    expect(mountAsk(a).find('[data-test="ask-release-plan"]').text()).toContain('列不出这次会一起上线哪些 PR：无权限')
    expect(mountAsk(a, true).find('[data-test="ask-release-plan"]').exists()).toBe(false)
  })
})

describe('WorkTaskAsk what happens after approving', () => {
  const note = (a: Ask) => {
    const found = mountAsk(a).find('[data-test="ask-ship-note"]')
    return found.exists() ? found.text() : ''
  }

  it('says the merge goes on to the first environment when the repo registered its release', () => {
    const rest: Ask = { ...ask(undefined), release: null }
    const merge = { pr_url: 'https://github.com/o/r/pull/7', title: '改退货页面', head: 'abc1234' }
    expect(note({ ...rest, merge: { ...merge, release: { env: 'sand' } } })).toContain('发布到 sand')
    expect(note({ ...rest, merge })).toBe('')
    expect(note({ ...rest, merge: { ...merge, into: 'feature-x' } })).toContain('合进 feature-x，不是主干')
  })

  it('says the platform follows a registered release to the end', () => {
    const a = ask(undefined)
    expect(note({ ...a, release: { ...a.release!, workflow: 'deploy.yml' } })).toContain('跟到发布完成')
    expect(note(a)).toBe('')
  })
})

describe('WorkTaskAsk warnings before approving', () => {
  const warned = (a: Ask, compact = false) => {
    const found = mountAsk(a, compact).find('[data-test="ask-warnings"]')
    return found.exists() ? found.text() : ''
  }
  const base = ask(undefined)
  const schema = { prs: [{ number: 9, title: '加价格表', url: 'https://github.com/o/r/pull/9' }] }

  it('names the production environment, the failed build and the schema changes of a release', () => {
    const a: Ask = { ...base, release: { ...base.release!, last: true, broken: { sha: 'c', note: '主干构建没过：image' }, schema } }
    expect(mountAsk(a).find('[data-test="ask-release"]').text()).toContain('prod（正式环境）')
    const text = warned(a, true)
    expect(text).toContain('主干构建没过：image。点同意就带着它发')
    expect(text).toContain('含表结构改动，影响 prod 环境')
    expect(text).toContain('#9')
    expect(text).toContain('平台发布时不会执行表结构改动，要先由人执行')
    const run = warned({ ...a, release: { ...a.release!, migrate: { migrate: 'true' }, schema: { ...schema, unknown: true } } })
    expect(run).toContain('点同意后，发布时一起执行')
    expect(run).toContain('没能核对还有没有别的表结构改动')
    expect(warned(base)).toBe('')
  })

  it('says what is only merged this time and what changed since the last approval', () => {
    const merge: WorkTaskAskMerge = {
      pr_url: 'https://github.com/o/r/pull/7', title: '改退货页面', head: 'abc1234', migrations: ['db/migrations/8.sql'],
      changed: '改了 app/x.py', held: { repo: 'r', env: 'sand', why: 'with', after: ['web'] },
    }
    const text = warned({ ...base, release: null, merge })
    expect(text).toContain('上次同意之后：改了 app/x.py')
    expect(text).toContain('含表结构改动：db/migrations/8.sql。这次只合并，发布另外问')
    expect(text).toContain('r 先只合并，等 web 发正式时一起发')
    expect(warned({ ...base, release: null, merge: { ...merge, migrations: undefined, changed: undefined, held: undefined, migrations_unknown: true } }))
      .toBe('没能核对有没有表结构改动')
  })
})

describe('WorkTaskAsk with a retest or money involved', () => {
  const base: Ask = { ...ask(undefined), release: null }
  const merge: WorkTaskAskMerge = { pr_url: 'https://github.com/o/r/pull/7', title: '改报价', head: 'abc1234' }
  const text = (a: Ask) => mountAsk(a).find('[data-test="ask-merge"]').text()

  it('says the retest comes before going live', () => {
    const release = { env: 'prod', last: true, verify: true }
    expect(text({ ...base, merge: { ...merge, release } })).toContain('先由 AI 员工在测试环境复测，通过了就上线到 prod（正式环境）')
    const more = [{ ...merge, pr_url: 'https://github.com/o/web/pull/7', release }]
    expect(text({ ...base, merge: { ...merge, release, more } })).toContain('都通过了依次发布')
    const failed = mountAsk({ ...ask(undefined), release: { ...ask(undefined).release!, retest: '复测没通过：金额是空的' } })
    expect(failed.text()).toContain('复测没通过：金额是空的。点同意就直接上线')
  })

  it('says what money it touches, and that going live is asked about separately', () => {
    const held = { repo: 'r', env: 'prod', why: 'money' as const }
    expect(text({ ...base, merge: { ...merge, money: '改了报价', held } })).toContain('涉及钱、价格：改了报价。这次只合并，上线另外问')
    expect(text({ ...base, merge: { ...merge, money: '改了报价' } })).toMatch(/涉及钱、价格：改了报价$/)
    for (const money of ['', undefined]) expect(text({ ...base, merge: { ...merge, money } })).not.toContain('涉及钱')
  })
})

describe('WorkTaskAsk with several repositories on one card', () => {
  const pull = (repo: string, extra: Partial<WorkTaskAskMerge> = {}): WorkTaskAskMerge => ({
    pr_url: `https://github.com/o/${repo}/pull/7`, title: `改 ${repo}`, head: 'abc1234567', preview_url: 'https://preview.example.com', ...extra,
  })
  const merging = (more: WorkTaskAskMerge[], extra: Partial<WorkTaskAskMerge> = {}): Ask =>
    ({ ...ask(undefined), release: null, merge: { ...pull('api', extra), more } })
  const other = { number: 9, title: '修价格', url: 'https://github.com/o/api/pull/9', by: 'alice' }

  it('gives every repository its own section, in order, saying what happens to each', () => {
    const wrapper = mountAsk(merging(
      [
        pull('web', { merged: true, release: { env: 'prod' } }),
        pull('sdk'),
        pull('docs', { into: 'next' }),
      ],
      { release: { env: 'prod', plan: { count: 1, prs: [other], others: ['abc1234'], others_count: 1, incomplete: true } } },
    ))
    expect(wrapper.find('[data-test="ask-merge"]').text()).toContain('4 个 PR，按这个顺序')
    const repos = wrapper.findAll('[data-test="ask-merge-repo"]')
    expect(repos.map(r => r.find('strong').text())).toEqual(['1. api', '2. web', '3. sdk', '4. docs'])
    expect(repos.map(r => r.find('[data-test="ask-merge-then"]').text())).toEqual([
      '合并后发布到 prod', '已经合并，只差发布到 prod', '只合并', '合进 next，不是主干：合并后不会上线',
    ])
    expect(repos[1].find('a').attributes('href')).toBe('https://github.com/o/web/pull/7')
    // 一起上线的改动写在各自的仓库下面。
    const plan = repos[0].get('[data-test="ask-release-plan"]').text()
    for (const text of ['除了这次的改动，还会一起上线 1 个 PR', '#9', '修价格', '另有 1 个提交看不出是哪个 PR 的：abc1234', '没有列全']) expect(plan).toContain(text)
    expect(repos[1].find('[data-test="ask-release-plan"]').exists()).toBe(false)
    expect(wrapper.get('[data-test="ask-ship-note"]').text()).toContain('都合并、构建好后依次发布')
  })

  it('tells several PRs of one repository apart by their numbers', () => {
    const wrapper = mountAsk(merging([pull('api', { pr_url: 'https://github.com/o/api/pull/12' }), pull('web')]))
    const repos = wrapper.findAll('[data-test="ask-merge-repo"]')
    expect(repos.map(r => r.find('strong').text())).toEqual(['1. api#7', '2. api#12', '3. web'])
  })

  it('does not promise a release when none of them has one', () => {
    const note = mountAsk(merging([pull('web')])).get('[data-test="ask-ship-note"]').text()
    expect(note).toContain('等每个都能合并了才开始')
    expect(note).not.toContain('发布')
  })

  it('lists what ships with each release, and what it would take down', () => {
    const one = { repo_url: 'https://github.com/o/api', owner: 'o', repo: 'api', env: 'prod', workflow: 'prod.yml', plan: { count: 1, prs: [other] } }
    const web = { ...one, repo_url: 'https://github.com/o/web', repo: 'web', plan: { count: 1, prs: [other], rolled_back_count: 1, rolled_back: [{ ...other, number: 5 }] } }
    const wrapper = mountAsk({ ...ask(undefined), release: { ...one, more: [web] } })
    const repos = wrapper.findAll('[data-test="ask-release-repo"]')
    expect(repos.map(r => r.find('a').text())).toEqual(['o/api', 'o/web'])
    expect(repos[0].text()).toContain('这次会一起上线 1 个 PR')
    expect(repos[1].text()).toContain('线上有的、要发的版本里没有，会撤下 1 个 PR')
    expect(repos[1].findAll('li').map(li => li.find('a').text())).toEqual(['#5', '#9'])
    expect(wrapper.get('[data-test="ask-ship-note"]').text()).toContain('依次发布，跟到都发布完成')
  })

  it('keeps a single repository as it was: no numbering, and what else goes live is listed', () => {
    const wrapper = mountAsk(merging([], { release: { env: 'prod', plan: { count: 0, prs: [] } } }))
    expect(wrapper.find('[data-test="ask-merge-then"]').exists()).toBe(false)
    expect(wrapper.get('[data-test="ask-merge"]').text()).toMatch(/^合并前请先看：/)
    expect(wrapper.get('[data-test="ask-release-plan"]').text()).toBe('除了这次的改动，没有别的一起上线')
    expect(mountAsk(merging([], { release: { env: 'prod', plan: { count: 0 } } }), true).find('[data-test="ask-release-plan"]').exists()).toBe(false)
  })
})
