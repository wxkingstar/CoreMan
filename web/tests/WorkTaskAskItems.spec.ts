import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { describe, expect, it, vi } from 'vitest'

vi.mock('@/api/workTasks', () => ({
  workTasks: { answer: vi.fn().mockResolvedValue({ code: 'T-7-Q1', ask: null }) },
}))

import { workTasks, type WorkTaskAsk as Ask } from '@/api/workTasks'
import { i18n } from '@/i18n'
import WorkTaskAskCard from '@/components/workTasks/WorkTaskAsk.vue'

const ask: Ask = {
  id: 'a1', kind: 'question', to: null, question: '方案还剩 2 件事请一次定', why: '', context: '',
  options: [{ key: 'items', label: '提交逐条答复' }, { key: 'forward', label: '该问别人' }],
  items: [
    { key: 'q1', question: '提醒天数', options: [{ key: 'a', label: '2 天' }, { key: 'b', label: '3 天' }], recommended: 'a' },
    { key: 'q2', question: '放在哪个菜单', options: [{ key: 'a', label: 'Sales' }, { key: 'b', label: 'Buyouts' }], recommended: 'b' },
  ],
  other: true, needs_text: ['other'], mine: true, can_answer: true,
}

describe('WorkTaskAsk items', () => {
  it('answers each item with recommended defaults, changed picks and notes', async () => {
    const wrapper = mount(WorkTaskAskCard, { props: { code: 'T-7-Q1', ask }, global: { plugins: [ElementPlus, i18n] } })
    expect(wrapper.findAll('[data-test^="ask-item-q"][data-test$="-note"]')).toHaveLength(2)
    // 逐条作答的提交按钮单独放，选项按钮里不再出现。
    expect(wrapper.find('[data-test="ask-option-items"]').exists()).toBe(false)
    await wrapper.find('[data-test="ask-item-q1-b"] input').setValue(true)
    await wrapper.find('[data-test="ask-item-q2-note"]').setValue('先放 Buyouts')
    await wrapper.find('[data-test="ask-items-submit"]').trigger('click')
    await flushPromises()
    expect(workTasks.answer).toHaveBeenCalledWith('T-7-Q1', {
      ask_id: 'a1', option: 'items', text: '', picks: { q1: 'b', q2: 'b' }, notes: { q2: '先放 Buyouts' },
    })
  })

  // 调度员先定下、发给他看的：不用答，按钮写「提交修改」，没有别的选项可点。
  it('submits changes to what the dispatcher settled for now', () => {
    const notice: Ask = { ...ask, notice: true, other: false, options: [{ key: 'items', label: '提交逐条答复' }] }
    const wrapper = mount(WorkTaskAskCard, { props: { code: 'T-7-Q1', ask: notice }, global: { plugins: [ElementPlus, i18n] } })
    expect(wrapper.find('[data-test="ask-items-submit"]').text()).toBe(i18n.global.t('workTasks.itemsChange'))
    expect(wrapper.findAll('[data-test^="ask-option-"]')).toHaveLength(0)
  })

  it('shows only a hint in the compact list', () => {
    const wrapper = mount(WorkTaskAskCard, { props: { code: 'T-7-Q1', ask, compact: true }, global: { plugins: [ElementPlus, i18n] } })
    expect(wrapper.find('[data-test="ask-items"]').exists()).toBe(false)
    expect(wrapper.find('[data-test="ask-items-compact"]').exists()).toBe(true)
  })
})
