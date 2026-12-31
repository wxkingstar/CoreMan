import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import ElementPlus, { ElMessage } from 'element-plus'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

vi.mock('@/api/admin', () => ({ bots: { list: vi.fn(async () => ({ items: [] })) }, users: { list: vi.fn(async () => ({ items: [] })) } }))
vi.mock('@/api/workTasks', () => ({ workTasks: { answer: vi.fn() } }))

import { ApiError } from '@/api/client'
import { workTasks, type WorkTaskAsk as Ask, type WorkTaskAskMerge } from '@/api/workTasks'
import { i18n } from '@/i18n'
import AssigneePicker from '@/components/workTasks/AssigneePicker.vue'
import WorkTaskAskCard from '@/components/workTasks/WorkTaskAsk.vue'

const t = i18n.global.t
const STALE = new ApiError(409, 409, '问题已经变了，请刷新')

function ask(extra: Partial<Ask> = {}): Ask {
  return {
    id: 'a1', kind: 'question', to: { type: 'human', id: 'u1', name: '李雷' }, question: '同意吗？', why: '', context: '',
    options: [{ key: 'ok', label: '同意' }, { key: 'reject', label: '退回' }], other: true,
    needs_text: ['reject', 'other'], mine: true, can_answer: true, ...extra,
  }
}
const merge = (extra: Partial<WorkTaskAskMerge> = {}): WorkTaskAskMerge => (
  { pr_url: 'https://github.com/example-org/web/pull/7', title: '改文案', head: '0123456789ab', ...extra }
)

let wrapper: VueWrapper | undefined
function open(extra: Partial<Ask> = {}, props: Record<string, unknown> = {}): VueWrapper {
  wrapper?.unmount()
  wrapper = mount(WorkTaskAskCard, {
    props: { code: 'T-1-Q1', ask: ask(extra), ...props }, global: { plugins: [ElementPlus, i18n] }, attachTo: document.body,
  })
  return wrapper
}
const toasts = () => [...document.querySelectorAll('.el-message')].map(m => m.textContent)
const value = (card: VueWrapper, name: string) => (card.get(`[data-test="${name}"]`).element as HTMLTextAreaElement).value
async function click(card: VueWrapper, name: string) {
  await card.get(`[data-test="${name}"]`).trigger('click')
  await flushPromises()
}

beforeEach(() => { vi.mocked(workTasks.answer).mockReset() })
afterEach(() => {
  wrapper?.unmount()
  wrapper = undefined
  ElMessage.closeAll()
  document.body.innerHTML = ''
})

describe('answering fails', () => {
  it('says why, keeps the reason and lets the person send it again', async () => {
    const answered = { code: 'T-1-Q1' }
    vi.mocked(workTasks.answer).mockRejectedValueOnce(STALE).mockResolvedValueOnce(answered as never)
    const card = open()
    await click(card, 'ask-option-reject')
    await card.get('[data-test="ask-text"]').setValue('首页文案和设计稿不一致，请改完再给我看')
    await click(card, 'ask-submit')
    expect(toasts()).toEqual(['问题已经变了，请刷新'])
    expect(value(card, 'ask-text')).toBe('首页文案和设计稿不一致，请改完再给我看')
    expect(card.emitted('answered')).toBeUndefined()
    // 还停在「退回」上，直接再点一次就能提交。
    await click(card, 'ask-submit')
    expect(workTasks.answer).toHaveBeenLastCalledWith('T-1-Q1', {
      ask_id: 'a1', option: 'reject', text: '首页文案和设计稿不一致，请改完再给我看',
    })
    expect(card.emitted('answered')).toEqual([[answered]])
    expect(card.find('[data-test="ask-text"]').exists()).toBe(false)
  })

  it('says why a one-click approval did not go through', async () => {
    vi.mocked(workTasks.answer).mockRejectedValueOnce(new ApiError(403, 403, '你不在放行名单里'))
    const card = open({ merge: merge() })
    await click(card, 'ask-option-ok')
    expect(toasts()).toEqual(['你不在放行名单里'])
    expect(card.emitted('answered')).toBeUndefined()
    expect(card.get('[data-test="ask-option-ok"]').classes()).not.toContain('is-loading')
  })

  it('keeps who it was being handed to', async () => {
    vi.mocked(workTasks.answer).mockRejectedValue(STALE)
    const card = open({ options: [{ key: 'transfer', label: '转给别人' }], needs_assignee: ['transfer'] })
    await click(card, 'ask-option-transfer')
    card.getComponent(AssigneePicker).vm.$emit('update:modelValue', { type: 'human', id: 'u9' })
    await flushPromises()
    await click(card, 'ask-submit')
    await click(card, 'ask-submit')
    expect(vi.mocked(workTasks.answer).mock.calls.map(c => c[1].assignee)).toEqual([{ type: 'human', id: 'u9' }, { type: 'human', id: 'u9' }])
  })

  it('keeps every pick and note when answering item by item', async () => {
    vi.mocked(workTasks.answer).mockRejectedValueOnce(STALE).mockResolvedValueOnce({ code: 'T-1-Q1' } as never)
    const card = open({
      options: [{ key: 'items', label: '提交逐条答复' }],
      items: [
        { key: 'q1', question: '提醒天数', options: [{ key: 'a', label: '2 天' }, { key: 'b', label: '3 天' }], recommended: 'a' },
        { key: 'q2', question: '放在哪', options: [{ key: 'a', label: '首页' }, { key: 'b', label: '设置' }], recommended: 'b' },
      ],
    })
    await card.get('[data-test="ask-item-q1-b"] input').setValue(true)
    await card.get('[data-test="ask-item-q2-note"]').setValue('先放设置')
    await card.get('[data-test="ask-items-extra"]').setValue('周五前要')
    await click(card, 'ask-items-submit')
    expect(toasts()).toEqual(['问题已经变了，请刷新'])
    expect(card.emitted('answered')).toBeUndefined()
    expect(value(card, 'ask-items-extra')).toBe('周五前要')
    expect(value(card, 'ask-item-q2-note')).toBe('先放设置')
    await click(card, 'ask-items-submit')
    expect(workTasks.answer).toHaveBeenLastCalledWith('T-1-Q1', {
      ask_id: 'a1', option: 'items', text: '周五前要', picks: { q1: 'b', q2: 'b' }, notes: { q2: '先放设置' },
    })
    expect(card.emitted('answered')).toHaveLength(1)
  })
})

describe('what a card shows before deciding', () => {
  it('puts the whole diff of a small change on the card, as text', () => {
    const patch = '--- a/web/a.vue\n+++ b/web/a.vue\n-  <b>旧文案</b>\n+  <i id="injected">新文案</i>\n'
    const card = open({ merge: merge({ light: true, lines: 12, files: ['web/a.vue', 'web/b.vue'], patch }) })
    expect(card.get('[data-test="ask-merge-light"]').text()).toBe(t('workTasks.mergeLight', { lines: 12, files: 2 }))
    expect(card.get('pre').element.textContent).toBe(patch)
    expect(card.find('#injected').exists()).toBe(false)
    // 列表里的紧凑卡也能直接点同意，同样要看得到差异。
    expect(open({ merge: merge({ light: true, patch }) }, { compact: true }).get('pre').element.textContent).toBe(patch)
  })

  it('puts each diff under its own pull request when several merge together', () => {
    const second = merge({ pr_url: 'https://github.com/example-org/api/pull/8', light: true, lines: 1, files: ['b.py'], patch: '+second' })
    const card = open({ merge: merge({ light: true, lines: 1, files: ['a.vue'], patch: '+first', more: [second] }) })
    expect(card.findAll('[data-test="ask-merge-repo"]').map(repo => [repo.get('a').attributes('href'), repo.get('pre').text()])).toEqual([
      ['https://github.com/example-org/web/pull/7', '+first'], ['https://github.com/example-org/api/pull/8', '+second'],
    ])
  })

  it('leaves the diff out of an ordinary merge card', () => {
    const card = open({ merge: merge() })
    expect(card.find('[data-test="ask-merge"]').exists()).toBe(true)
    expect(card.find('[data-test="ask-merge-light"]').exists()).toBe(false)
    expect(card.find('pre').exists()).toBe(false)
  })

  it('links the review report and says which commit it was based on', () => {
    const card = open({ merge: merge({ report_url: 'https://reports.example.com/r/7', report_note: '报告基于 abc1234，之后只改了测试' }) })
    const link = card.get('[data-test="ask-merge-report"]')
    expect(link.attributes('href')).toBe('https://reports.example.com/r/7')
    expect(link.text()).toBe(t('workTasks.mergeReport'))
    expect(card.get('[data-test="ask-merge-note"]').text()).toBe('报告基于 abc1234，之后只改了测试')
    const without = open({ merge: merge() })
    expect(without.find('[data-test="ask-merge-report"]').exists()).toBe(false)
    expect(without.find('[data-test="ask-merge-note"]').exists()).toBe(false)
  })

  it('tells the person their last words were not understood', () => {
    expect(open({ noted: '先这样吧' }).get('[data-test="ask-noted"]').text()).toBe(t('workTasks.askNoted', { text: '先这样吧' }))
    expect(open().find('[data-test="ask-noted"]').exists()).toBe(false)
  })

  it('says which card this one replaces and what changed', () => {
    const swap = { codes: ['T-1-Q1', 'T-1-Q2'], note: '多了一个选项', same: [1, 3] }
    const text = open({ replaces: swap }).get('[data-test="ask-replaces"]').text()
    expect(text).toContain(t('workTasks.askReplaces', { codes: 'T-1-Q1、T-1-Q2', note: '多了一个选项' }))
    expect(text).toContain(t('workTasks.askSame', { items: '1、3' }))
    expect(open({ replaces: { ...swap, same: [] } }).get('[data-test="ask-replaces"]').text()).not.toContain('1、3')
    expect(open().find('[data-test="ask-replaces"]').exists()).toBe(false)
  })

  it('names the person being answered for', () => {
    const text = t('workTasks.onBehalf', { name: '李雷' })
    expect(open({}, { onBehalf: true }).text()).toContain(text)
    expect(open().text()).not.toContain(text)
  })

  it('says when the live version was never recorded', () => {
    const release = (unrecorded: boolean) => ({
      release: { repo_url: 'https://github.com/example-org/web', owner: 'example-org', repo: 'web', env: 'prod', plan: { count: 0, prs: [], unrecorded } },
    })
    expect(open(release(true)).get('[data-test="ask-release-plan"]').text()).toContain(t('workTasks.releasePlanUnrecorded'))
    expect(open(release(false)).get('[data-test="ask-release-plan"]').text()).not.toContain(t('workTasks.releasePlanUnrecorded'))
  })
})

describe('work handed to a person', () => {
  const work: Partial<Ask> = {
    kind: 'accept', other: false, needs_text: ['decline', 'unneeded'],
    options: [
      { key: 'done', label: '已完成' }, { key: 'received', label: '收到' },
      { key: 'decline', label: '不该我做' }, { key: 'unneeded', label: '不用做' },
    ],
  }

  it('acknowledges in one click and asks for a reason before refusing', async () => {
    vi.mocked(workTasks.answer).mockResolvedValue({ code: 'T-1-Q1' } as never)
    const card = open(work)
    await click(card, 'ask-option-received')
    expect(workTasks.answer).toHaveBeenLastCalledWith('T-1-Q1', { ask_id: 'a1', option: 'received', text: '' })
    await click(card, 'ask-option-unneeded')
    expect(workTasks.answer).toHaveBeenCalledTimes(1)
    await card.get('[data-test="ask-text"]').setValue('上周已经修好')
    await click(card, 'ask-submit')
    expect(workTasks.answer).toHaveBeenLastCalledWith('T-1-Q1', { ask_id: 'a1', option: 'unneeded', text: '上周已经修好' })
  })

  it('shows when it was acknowledged and when it closes by itself', () => {
    const card = open({ ...work, received_at: '2026-12-31T06:05:00+00:00', auto_close_at: '2027-01-05T06:05:00+00:00' })
    expect(card.get('[data-test="ask-received"]').text()).toContain('已收到')
    expect(card.get('[data-test="ask-auto-close"]').text()).toContain('自动关闭')
  })
})
