import { mount } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { describe, expect, it, vi } from 'vitest'
import { i18n } from '@/i18n'

vi.mock('@/api/admin', () => ({ bots: { list: vi.fn(async () => ({ items: [] })) }, users: { list: vi.fn(async () => ({ items: [] })) } }))
vi.mock('@/api/workTasks', () => ({ workTasks: { answer: vi.fn() } }))

import { workTasks } from '@/api/workTasks'
import AssigneePicker from '@/components/workTasks/AssigneePicker.vue'
import WorkTaskAsk from '@/components/workTasks/WorkTaskAsk.vue'

const FULL = [
  'ERP 已取消履约：https://erp.example.com/oms/fulfillments/251 ｜拒收：https://selling.example.com/recycle/SLYYQ5BH',
  '这次变了什么：又合入一次最新代码，退回逻辑没改。',
  '只需复看：1）第一个链接：撤回的退回在 ERP 显示已取消；2）第二个链接：拒收的退回显示失败。',
  '评审报告：https://s.example.com/sdxaeoSGH2e0',
  '你确认后马上请王鑫确认合并。',
].join('\n')

function ask(extra: Record<string, unknown> = {}) {
  return {
    id: 'a1', kind: 'question', to: { type: 'human', id: 'u1', name: '李瑞凌' }, question: '确认仍通过？', why: '',
    context: 'ERP 已取消履约：https://erp.example.com/oms/fulfillments/251 ｜拒收…', context_full: FULL,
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
      'https://erp.example.com/oms/fulfillments/251', 'https://selling.example.com/recycle/SLYYQ5BH',
    ])
    expect(lines[3].find('a').attributes('href')).toBe('https://s.example.com/sdxaeoSGH2e0')
    expect(lines[4].text()).toBe('你确认后马上请王鑫确认合并。')
  })

  it('列表里的紧凑卡、没有全文的旧数据，仍显示截断的那一行', () => {
    for (const wrapper of [mountIt({ compact: true }), mountIt({ ask: ask({ context_full: '' }) })]) {
      expect(wrapper.find('[data-test="ask-context-full"]').exists()).toBe(false)
      expect(wrapper.text()).toContain('｜拒收…')
    }
  })

  const accept = {
    kind: 'accept', context: '', context_full: '', other_label: '有话要问', said: 'alice：就你有权限',
    options: [{ key: 'accept', label: '接受' }, { key: 'transfer', label: '转给别人' }, { key: 'decline', label: '拒绝' }],
    needs_text: ['decline', 'other'], needs_assignee: ['reassign', 'transfer'],
  }

  it('转给别人：先选人才能提交，提交时带上交给谁', async () => {
    const wrapper = mountIt({ ask: ask(accept) })
    expect(wrapper.find('[data-test="ask-said"]').text()).toBe('alice：就你有权限')
    expect(wrapper.find('[data-test="ask-option-other"]').text()).toBe('有话要问')
    await wrapper.find('[data-test="ask-option-transfer"]').trigger('click')
    expect(workTasks.answer).not.toHaveBeenCalled()
    expect(wrapper.find('[data-test="ask-submit"]').attributes('disabled')).toBeDefined()
    wrapper.findComponent(AssigneePicker).vm.$emit('update:modelValue', { type: 'human', id: 'u9' })
    await wrapper.vm.$nextTick()
    await wrapper.find('[data-test="ask-submit"]').trigger('click')
    expect(workTasks.answer).toHaveBeenCalledWith('T-1-Q1', {
      ask_id: 'a1', option: 'transfer', text: '', assignee: { type: 'human', id: 'u9' },
    })
  })

  it('从飞书卡片带着选项打开时直接展开那一项', () => {
    window.history.replaceState(null, '', '/work-tasks/T-1?answer=transfer')
    expect(mountIt({ ask: ask(accept) }).findComponent(AssigneePicker).exists()).toBe(true)
    expect(mountIt({ ask: ask(accept), compact: true }).findComponent(AssigneePicker).exists()).toBe(false)
    window.history.replaceState(null, '', '/')
  })
})
