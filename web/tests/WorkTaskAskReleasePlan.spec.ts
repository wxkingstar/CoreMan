import { mount } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { describe, expect, it, vi } from 'vitest'

vi.mock('@/api/workTasks', () => ({ workTasks: { answer: vi.fn() } }))

import { type WorkTaskAsk as Ask } from '@/api/workTasks'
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
