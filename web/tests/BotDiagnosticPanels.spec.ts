import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus, { ElMessage } from 'element-plus'
import { afterEach, describe, expect, it, vi } from 'vitest'
import type { ObserveDecision } from '@/api/groupObserve'
import BotGroupObserve from '@/components/BotGroupObserve.vue'
import BotHealthReport from '@/components/BotHealthReport.vue'
import { i18n } from '@/i18n'
import { button, fakeApi, Refused } from './panelHarness'

const plugins = [ElementPlus, i18n]
afterEach(() => { vi.restoreAllMocks(); vi.unstubAllGlobals() })

describe('group listening records', () => {
  const url = '/api/admin/bots/b1/group-observe/decisions'
  const decision = (id: number, over: Partial<ObserveDecision> = {}): ObserveDecision => ({
    id, chat_id: 'oc_1', mode: 'shadow', outcome: 'interject', would_speak: true, probability: 0.876, model: null, latency_ms: null, input_tokens: null,
    messages: [{ sender: '小王', sender_kind: 'human', text: `第 ${id} 条` }], task_id: null, review: null, created_at: '2026-01-02T00:00:00Z', ...over,
  })
  const chats = [{ chat_id: 'oc_1', total: 9, would_speak: 2, last_at: '2026-01-02T00:00:00Z' }]
  const open = async (mode = 'shadow') => {
    const w = mount(BotGroupObserve, { props: { botId: 'b1', mode }, global: { plugins } })
    await flushPromises()
    return { w, rows: () => w.findAll('.el-table__body tr.el-table__row').map(node => node.text()) }
  }

  it('starts with the ones that would speak and refetches when the filters change', async () => {
    const api = fakeApi({ [`GET ${url}`]: { items: [decision(7)], chats } })
    const { w } = await open()
    expect(api.sent.map(request => request.params)).toEqual([{ would_speak: true, limit: 50 }])
    await w.get('.observe-toolbar input[type="checkbox"]').setValue(false); await flushPromises()
    expect(api.sent[1]!.params).toEqual({ limit: 50 })
    expect(w.findComponent({ name: 'ElOption' }).props('label')).toBe('oc_1（会插话 2 / 共 9）')
    w.findComponent({ name: 'ElSelect' }).vm.$emit('update:modelValue', 'oc_1'); await flushPromises()
    expect(api.sent[2]!.params).toEqual({ chat_id: 'oc_1', limit: 50 })
    w.unmount()
  })

  it('continues after the last record already shown and stops offering more at the end', async () => {
    // 后端按 id 从新到旧给，before_id 是已显示的最后一条。
    const firstPage = Array.from({ length: 50 }, (_, index) => decision(100 - index))
    const api = fakeApi({ [`GET ${url}`]: ({ params }) => ({ items: params.before_id === undefined ? firstPage : [decision(50)], chats }) })
    const { w, rows } = await open()
    expect(rows()).toHaveLength(50)
    await button(w, '加载更多').trigger('click'); await flushPromises()
    expect(api.sent[1]!.params).toEqual({ would_speak: true, before_id: 51, limit: 50 })
    expect(rows()).toHaveLength(51)
    expect(rows()[0]).toContain('第 100 条')
    expect(rows()[50]).toContain('第 50 条')
    expect(w.findAll('button').map(node => node.text())).not.toContain('加载更多')
    w.unmount()
  })

  it('records the verdict that was clicked and clears it on a second click', async () => {
    const api = fakeApi({
      [`GET ${url}`]: { items: [decision(7), decision(6)], chats },
      [`PATCH ${url}/6`]: ({ body }) => decision(6, body as Partial<ObserveDecision>),
    })
    const { w } = await open()
    const verdict = (label: string) => w.findAll('.el-table__body tr.el-table__row')[1]!.findAll('button').find(node => node.text() === label)!
    await verdict('该说').trigger('click'); await flushPromises()
    expect(verdict('该说').classes()).toContain('el-button--success')
    await verdict('不该说').trigger('click'); await flushPromises()
    expect(verdict('该说').classes()).not.toContain('el-button--success')
    expect(verdict('不该说').classes()).toContain('el-button--danger')
    await verdict('不该说').trigger('click'); await flushPromises()
    expect(verdict('不该说').classes()).not.toContain('el-button--danger')
    expect(api.writes().map(request => request.body)).toEqual([{ review: 'should' }, { review: 'should_not' }, { review: null }])
    w.unmount()
  })

  it('keeps the old verdict when saving fails', async () => {
    fakeApi({ [`GET ${url}`]: { items: [decision(7, { review: 'should' })], chats }, [`PATCH ${url}/7`]: new Refused(403, '没有权限复核') })
    const toast = vi.spyOn(ElMessage, 'error')
    const { w } = await open()
    await button(w, '不该说').trigger('click'); await flushPromises()
    expect(toast).toHaveBeenCalledExactlyOnceWith('没有权限复核')
    expect(button(w, '该说').classes()).toContain('el-button--success')
    expect(button(w, '不该说').classes()).not.toContain('el-button--danger')
    w.unmount()
  })

  it('says loading failed instead of showing an empty list, and can retry', async () => {
    const api = fakeApi({ [`GET ${url}`]: new Refused(500, '记录读取失败') })
    const { w, rows } = await open()
    expect(w.get('.cm-state').text()).toContain('记录读取失败')
    api.on(`GET ${url}`, { items: [decision(7)], chats })
    await button(w, '重新加载').trigger('click'); await flushPromises()
    expect(w.get('.cm-state').text()).toBe('')
    expect(rows()).toHaveLength(1)
    w.unmount()
  })

  it('tells apart an employee that only records from one that really speaks', async () => {
    fakeApi({ [`GET ${url}`]: { items: [], chats: [] } })
    for (const [mode, hint] of [['shadow', 'groupObserve.shadowHint'], ['on', 'groupObserve.panelHint']] as const) {
      const { w } = await open(mode)
      expect(w.get('.panel-hint').text()).toBe(i18n.global.t(hint))
      w.unmount()
    }
  })

  it('shows the judgement and who said what in each record', async () => {
    fakeApi({ [`GET ${url}`]: { chats, items: [
      decision(7, { messages: [{ sender: '小王', sender_kind: 'human', text: '库存对不上' }, { sender: '报表助手', sender_kind: 'bot', text: '差 3 件' }] }),
      decision(6, { outcome: 'brand_new_outcome', would_speak: false, probability: null, messages: [] }),
    ] } })
    const { w, rows } = await open()
    expect(rows()[0]).toContain('会插话')
    expect(rows()[0]).toContain('0.88')
    expect(rows()[0]).toContain('差 3 件')
    // 后端先加了新结果、前端还没翻译时，原样显示比显示翻译键好认。
    expect(rows()[1]).toContain('brand_new_outcome')
    expect(rows()[1]).not.toContain('groupObserve.')
    expect(rows()[1]).toContain('—')
    expect(w.findAll('.el-table__body .el-tag').map(tag => tag.classes().includes('el-tag--warning'))).toEqual([true, false])
    for (const icon of w.findAll('.el-table__expand-icon')) await icon.trigger('click')
    expect(w.findAll('.observe-messages li').map(node => node.text())).toEqual(['小王：库存对不上', '报表助手 · 机器人：差 3 件'])
    expect(w.text()).toContain('没有记录群消息')
    w.unmount()
  })
})

describe('runtime environment check', () => {
  /** 一次还没结束的检查：由用例逐段推送事件，页面中断请求时流随之断开。 */
  function startServer() {
    const state = {} as { url: string; signal: AbortSignal; push: (event: string, data: object) => void; end: () => void }
    vi.stubGlobal('fetch', vi.fn(async (url: string, init: RequestInit) => {
      state.url = url; state.signal = init.signal!
      return new Response(new ReadableStream({
        start(controller) {
          state.push = (event, data) => controller.enqueue(new TextEncoder().encode(`event: ${event}\ndata: ${JSON.stringify(data)}\n\n`))
          state.end = () => controller.close()
          init.signal!.addEventListener('abort', () => controller.error(new DOMException('Aborted', 'AbortError')))
        },
      }))
    }))
    return state
  }
  // 弹窗的关闭事件由过渡动画钩子发出，这里不能用默认的过渡占位。
  const open = async () => {
    const w = mount(BotHealthReport, { props: { botId: 'b1' }, global: { plugins, stubs: { teleport: true, transition: false } } })
    await button(w, '运行环境检查').trigger('click'); await flushPromises()
    return { w, report: () => w.get('pre.report').text(), labels: () => w.findAll('button').map(node => node.text()) }
  }

  it('joins the text as it arrives, names the running tool, and marks the report finished', async () => {
    const server = startServer()
    const { w, report, labels } = await open()
    expect(report()).toContain('开始检查后')
    await button(w, '检查运行环境').trigger('click'); await flushPromises()
    expect(server.url).toBe('/api/admin/bots/b1/health-report')
    server.push('text', { text: '工作目录正常；' }); server.push('tool', { name: 'Bash' })
    await vi.waitFor(() => expect(w.text()).toContain('正在检查：Bash'))
    server.push('text', { text: '技能 3 个。' })
    await vi.waitFor(() => expect(report()).toBe('工作目录正常；技能 3 个。'))
    expect(w.text()).not.toContain('环境报告已生成')
    server.push('done', {}); server.end()
    await vi.waitFor(() => expect(labels()).not.toContain('停止'))
    expect(w.text()).toContain('环境报告已生成')
    expect(w.text()).not.toContain('正在检查')
    expect(report()).toBe('工作目录正常；技能 3 个。')

    // 再查一次从空白开始，不接在上一份后面。
    await button(w, '检查运行环境').trigger('click'); await flushPromises()
    await vi.waitFor(() => expect(w.text()).not.toContain('环境报告已生成'))
    server.push('text', { text: '第二份' })
    await vi.waitFor(() => expect(report()).toBe('第二份'))
    w.unmount()
  })

  it('stops the running check when asked, keeping what was already written', async () => {
    const server = startServer()
    const { w, report, labels } = await open()
    await button(w, '检查运行环境').trigger('click'); await flushPromises()
    server.push('text', { text: '查到一半' })
    await vi.waitFor(() => expect(report()).toBe('查到一半'))
    await button(w, '停止').trigger('click')
    expect(server.signal.aborted).toBe(true)
    await vi.waitFor(() => expect(w.text()).toContain('检查已停止，上方内容为部分结果。'))
    expect(report()).toBe('查到一半')
    expect(labels()).not.toContain('停止')
    w.unmount()
  })

  it.each(['closing the dialog', 'leaving the page'])('does not leave a check running after %s', async (way) => {
    const server = startServer()
    const { w } = await open()
    await button(w, '检查运行环境').trigger('click'); await flushPromises()
    expect(server.signal.aborted).toBe(false)
    if (way === 'leaving the page') w.unmount()
    else await w.get('.el-dialog__headerbtn').trigger('click')
    await vi.waitFor(() => expect(server.signal.aborted).toBe(true))
    if (way !== 'leaving the page') w.unmount()
  })

  it('tells why the check could not start and lets the user try again', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify({ message: '已有一次检查在进行' }), { status: 409 })))
    const { w } = await open()
    await button(w, '检查运行环境').trigger('click')
    await vi.waitFor(() => expect(w.text()).toContain('已有一次检查在进行'))
    expect(w.text()).not.toContain('环境报告已生成')
    const server = startServer()
    await button(w, '检查运行环境').trigger('click'); await flushPromises()
    expect(w.text()).not.toContain('已有一次检查在进行')
    server.push('text', { text: '正常' })
    await vi.waitFor(() => expect(w.get('pre.report').text()).toBe('正常'))
    w.unmount()
  })
})
