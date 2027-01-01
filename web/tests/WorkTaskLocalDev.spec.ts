import { afterEach, describe, expect, it } from 'vitest'

import { button, closePage, me, openPage, press, t, taskDetail, taskServer } from './workTaskPages'

const held = (state: 'working' | 'ready', can_act = true) => taskDetail(7, {
  local_dev: { user_id: me.id, name: me.name, at: '2026-11-02T00:00:00Z', state, can_act },
})

describe('任务页：有人在本地开发', () => {
  afterEach(() => closePage())

  it('说改好了：带上说明发出去，页面跟着变', async () => {
    const server = taskServer({ 'GET /T-7': held('working'), 'POST /T-7/ready': held('ready') })
    const { wrapper } = await openPage('/work-tasks/T-7')
    expect(wrapper.get('[data-test="local-dev"]').text()).toContain(me.name)
    await press(wrapper, 'local-ready')
    const note = wrapper.get('[data-test="note-box"] textarea')
    expect(note.attributes('aria-label')).toBe(t('workTasks.localDev.readyPrompt'))
    await note.setValue('返回改好了')
    await press(wrapper, 'note-submit')
    expect(server.writes().map(r => [r.url, r.body])).toEqual([['/T-7/ready', { text: '返回改好了' }]])
    expect(button(wrapper, 'local-ready').exists()).toBe(false)
  })

  it('改好了一轮之后只剩交回；别人只看得到是谁在做', async () => {
    const server = taskServer({ 'GET /T-7': held('ready') })
    const { wrapper } = await openPage('/work-tasks/T-7')
    expect(wrapper.find('[data-test="local-ready"]').exists()).toBe(false)
    expect(wrapper.find('[data-test="local-return"]').exists()).toBe(true)
    server.on('GET /T-7', held('working', false))
    closePage()
    const again = await openPage('/work-tasks/T-7')
    expect(again.wrapper.find('[data-test="local-dev"]').exists()).toBe(true)
    expect(again.wrapper.find('[data-test="local-return"]').exists()).toBe(false)
  })
})
