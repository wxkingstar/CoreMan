import { mount } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { describe, expect, it, vi } from 'vitest'
import { i18n } from '@/i18n'

vi.mock('@/api/workTasks', () => ({ workTasks: { answer: vi.fn() } }))

import WorkTaskAsk from '@/components/workTasks/WorkTaskAsk.vue'

const FULL = [
  'ERP 已取消履约：https://erp.example.com/oms/fulfillments/1001 ｜拒收：https://selling.example.com/recycle/DEMO0001',
  '这次变了什么：又合入一次最新代码，退回逻辑没改。',
  '只需复看：1）第一个链接：撤回的退回在 ERP 显示已取消；2）第二个链接：拒收的退回显示失败。',
  '评审报告：https://s.example.com/review-demo-01',
  '你确认后马上请张三确认合并。',
].join('\n')

function ask(extra: Record<string, unknown> = {}) {
  return {
    id: 'a1', kind: 'question', to: { type: 'human', id: 'u1', name: '李明' }, question: '确认仍通过？', why: '',
    context: 'ERP 已取消履约：https://erp.example.com/oms/fulfillments/1001 ｜拒收…', context_full: FULL,
    options: [{ key: 'o1', label: '验收通过' }], other: true, needs_text: [], mine: true, can_answer: true, ...extra,
  }
}

function mountIt(props: Record<string, unknown> = {}) {
  return mount(WorkTaskAsk, { props: { code: 'T-1-Q1', ask: ask(), ...props } as never, global: { plugins: [ElementPlus, i18n] } })
}

describe('WorkTaskAsk', () => {
  it('任务页上展示背景全文：一行一段，行首短标题加粗，网址可点', () => {
    const lines = mountIt().findAll('[data-test="ask-context-full"] p')
    expect(lines).toHaveLength(5)
    expect(lines.map(l => l.find('strong').exists() ? l.find('strong').text() : '')).toEqual(
      ['ERP 已取消履约：', '这次变了什么：', '只需复看：', '评审报告：', ''],
    )
    expect(lines[0].findAll('a').map(a => a.attributes('href'))).toEqual([
      'https://erp.example.com/oms/fulfillments/1001', 'https://selling.example.com/recycle/DEMO0001',
    ])
    expect(lines[3].find('a').attributes('href')).toBe('https://s.example.com/review-demo-01')
    expect(lines[4].text()).toBe('你确认后马上请张三确认合并。')
  })

  it('列表里的紧凑卡、没有全文的旧数据，仍显示截断的那一行', () => {
    for (const wrapper of [mountIt({ compact: true }), mountIt({ ask: ask({ context_full: '' }) })]) {
      expect(wrapper.find('[data-test="ask-context-full"]').exists()).toBe(false)
      expect(wrapper.text()).toContain('｜拒收…')
    }
  })
})
