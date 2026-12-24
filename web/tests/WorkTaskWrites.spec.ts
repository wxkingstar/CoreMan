import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { i18n } from '@/i18n'

const api = vi.hoisted(() => ({ writes: vi.fn() }))
vi.mock('@/api/workTasks', () => ({ workTasks: api }))

import WorkTaskWrites from '@/components/workTasks/WorkTaskWrites.vue'

function mountIt(stamp = '1') {
  return mount(WorkTaskWrites, { props: { code: 'T-1', stamp }, global: { plugins: [ElementPlus, i18n] } })
}

describe('WorkTaskWrites', () => {
  beforeEach(() => { api.writes.mockReset() })

  it('列出等本人确认的写操作全文：等确认的展开，处理过的收起', async () => {
    api.writes.mockResolvedValue([
      { id: 'a', systems: '库存', count: 2, status: 'open', text: '1. 建一张草稿单\nSKU-1' },
      { id: 'b', systems: '库存', count: 1, status: 'submitted', text: '1. 改价' },
    ])
    const wrapper = mountIt()
    await flushPromises()
    expect(api.writes).toHaveBeenCalledWith('T-1')
    const rows = wrapper.findAll('[data-test="work-task-write"]')
    expect(rows).toHaveLength(2)
    expect(rows[0].attributes('open')).toBeDefined()
    expect(rows[0].text()).toContain('库存 · 2 项')
    expect(rows[0].text()).toContain('等你确认')
    expect(rows[0].text()).toContain('SKU-1')
    expect(rows[1].attributes('open')).toBeUndefined()
    expect(rows[1].text()).toContain('已确认')
  })

  it('没有等他确认的（别人打开这一页）就什么都不显示；任务有更新时重新取', async () => {
    api.writes.mockResolvedValue([])
    const wrapper = mountIt()
    await flushPromises()
    expect(wrapper.find('[data-test="work-task-writes"]').exists()).toBe(false)
    expect(wrapper.find('[data-test="work-task-writes-failed"]').exists()).toBe(false)
    api.writes.mockResolvedValue([{ id: 'a', systems: '库存', count: 1, status: 'open', text: 'x' }])
    await wrapper.setProps({ stamp: '2' })
    await flushPromises()
    expect(wrapper.find('[data-test="work-task-write"]').exists()).toBe(true)
  })

  it('取不到时说清楚，不当成没有', async () => {
    api.writes.mockRejectedValue(new Error('网络断了'))
    const wrapper = mountIt()
    await flushPromises()
    expect(wrapper.find('[data-test="work-task-writes-failed"]').text()).toContain('网络断了')
  })
})
