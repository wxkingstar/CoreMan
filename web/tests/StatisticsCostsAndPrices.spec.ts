import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import { AxiosError, type AxiosResponse, type InternalAxiosRequestConfig } from 'axios'
import ElementPlus, { ElMessage } from 'element-plus'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const { me } = vi.hoisted(() => ({ me: { role: 'platform_admin' } }))
vi.mock('@/stores/auth', () => ({ useAuthStore: () => ({ user: me }) }))

import { http } from '@/api/client'
import { i18n } from '@/i18n'
import { setDisplayZone } from '@/utils/displayZone'
import StatisticsView from '@/views/StatisticsView.vue'

const row = { messages: 3, users: 1, bots: 1, cost_usd: null as number | null, cost_usd_measured: 2, tokens: 10 }
const usage = {
  start: '2026-09-01', end: '2026-09-02', timezone: 'Asia/Shanghai',
  total: { ...row, cost_usd: 1234.6 },
  daily: [{ ...row, day: '2026-09-01', cost_usd: 56.4 }],
  by_user: [{ ...row, id: 'u1', name: '甲', avatar_url: null, cost_usd: 12.3 }, { ...row, id: 'u2', name: '乙', avatar_url: null, cost_usd: 0 }],
  by_bot: [{ ...row, id: 'b1', name: 'demo-bot', cost_usd: 78.9 }],
}
const builtin = { provider: 'codex', model: 'demo-model-a', effective_from: '2026-01-01', input_usd: '1', output_usd: '2', cache_read_usd: '3', cache_write_usd: '4', version: 7, source: 'builtin' }
const custom = { ...builtin, provider: 'claude', model: 'demo-model-b', effective_from: '2026-05-01', version: 2, source: 'custom' }

type Reply = { status?: number; body: unknown }
const reply = vi.fn<(method: string, url: string) => Reply>()
let requests: InternalAxiosRequestConfig[] = []
let wrapper: VueWrapper
const originalAdapter = http.defaults.adapter
const error = vi.spyOn(ElMessage, 'error')

const puts = () => requests.filter((r) => r.method === 'put').map((r) => ({ url: r.url, version: r.headers.get('If-Match'), body: JSON.parse(String(r.data)) }))
const priceLoads = () => requests.filter((r) => r.method === 'get' && r.url === '/api/admin/model-prices').length

async function open() {
  wrapper = mount(StatisticsView, { global: { plugins: [ElementPlus, i18n] }, attachTo: document.body })
  await flushPromises()
}

async function clickText(label: string, index = 0) {
  await wrapper.findAll('.el-collapse button').filter((b) => b.text() === label)[index]!.trigger('click')
  await flushPromises()
}

const dialog = () => wrapper.getComponent({ name: 'ElDialog' })
const field = (key: string) => dialog().findAll('.el-form-item').find((i) => i.get('.el-form-item__label').text() === i18n.global.t(key))!.get('input')

async function save() {
  await dialog().get('.el-dialog__footer .el-button--primary').trigger('click')
  await flushPromises()
}

beforeEach(() => {
  me.role = 'platform_admin'
  setDisplayZone('Asia/Shanghai')
  vi.stubGlobal('ResizeObserver', class { observe() {} disconnect() {} })
  vi.useFakeTimers({ toFake: ['Date'], now: new Date('2026-09-20T12:00:00Z') })
  requests = []
  error.mockReset().mockReturnValue({ close: () => {} })
  reply.mockReset().mockImplementation((method, url) => ({ body: { code: 0, data: url.endsWith('/statistics') ? usage : method === 'get' ? [builtin, custom] : {} } }))
  http.defaults.adapter = async (config) => {
    requests.push(config)
    const { status = 200, body } = reply(config.method!, config.url!)
    const response = { status, data: body, statusText: '', headers: {}, config } as AxiosResponse
    if (status >= 400) throw new AxiosError('failed', undefined, config, null, response)
    return response
  }
})
afterEach(() => {
  wrapper.unmount()
  http.defaults.adapter = originalAdapter
  vi.useRealTimers()
  vi.unstubAllGlobals()
})

describe('StatisticsView costs', () => {
  it('shows measured costs as whole dollars in the total, the daily table and both rankings', async () => {
    await open()
    expect(wrapper.findAll('.cards .el-card').find((c) => c.text().includes(i18n.global.t('statistics.cost')))!.get('strong').text()).toBe('$1,235')
    // 费用都在最后一列，后面跟着「已计量 n / m 条」。
    const costs = (table: number) => wrapper.findAll('.el-table')[table]!.findAll('tbody tr').map((r) => r.findAll('td').pop()!.text().replace(/已计量.*/, ''))
    expect(costs(0)).toEqual(['$56'])
    expect(costs(1)).toEqual(['$12', '$0'])
    expect(costs(2)).toEqual(['$79'])
  })
})

describe('StatisticsView loading failure', () => {
  it('shows the reason and draws the page after a successful retry', async () => {
    let failing = true
    const normal = reply.getMockImplementation()!
    reply.mockImplementation((method, url) => failing && url.endsWith('/statistics') ? { status: 503, body: { code: 503, message: '统计暂不可用' } } : normal(method, url))
    await open()
    expect(wrapper.get('.cm-state').text()).toContain('统计暂不可用')
    expect(wrapper.find('.trend-panel').exists()).toBe(false)
    failing = false
    await wrapper.get('.cm-state button').trigger('click')
    await flushPromises()
    expect(wrapper.get('.cm-state').text()).toBe('')
    expect(wrapper.find('.trend-panel svg').exists()).toBe(true)
    // 之后再刷新失败：不能留着旧数字让人以为是最新的。
    failing = true
    await wrapper.findAll('.statistics-filters button').find((b) => b.text() === i18n.global.t('common.refresh'))!.trigger('click')
    await flushPromises()
    expect(wrapper.get('.cm-state').text()).toContain('统计暂不可用')
    expect(wrapper.find('.trend-panel').exists()).toBe(false)
  })
})

describe('StatisticsView model prices', () => {
  it.each(['platform_admin', 'ai_committee'])('lists each price under its own column for %s', async (role) => {
    me.role = role
    await open()
    const rows = wrapper.findAll('.el-table').pop()!.findAll('tbody tr').map((r) => r.findAll('td').map((c) => c.text()))
    expect(rows).toEqual([
      ['demo-model-a', '2026-01-01', i18n.global.t('statistics.source_builtin'), '1', '2', '3', '4', i18n.global.t('statistics.override')],
      ['demo-model-b', '2026-05-01', i18n.global.t('statistics.source_custom'), '1', '2', '3', '4', i18n.global.t('common.edit')],
    ])
  })

  // 内置价不能原地改：调整 = 给同一模型新增一条今天起生效的自定义价，所以版本从 0 开始。
  it('overrides a builtin price as a new custom price effective today', async () => {
    await open()
    await clickText(i18n.global.t('statistics.override'))
    expect((field('statistics.model').element as HTMLInputElement).disabled).toBe(true)
    expect(dialog().findAll<HTMLInputElement>('input[type=radio]').every((r) => r.element.disabled)).toBe(true)
    expect((field('statistics.effective').element as HTMLInputElement).disabled).toBe(false)
    await field('statistics.input_usd').setValue('1.5')
    await save()
    expect(puts()).toEqual([{
      url: '/api/admin/model-prices', version: '0',
      body: { provider: 'codex', model: 'demo-model-a', effective_from: '2026-09-20', input_usd: '1.5', output_usd: '2', cache_read_usd: '3', cache_write_usd: '4' },
    }])
    expect(dialog().get('.el-overlay').isVisible()).toBe(false)
    expect(priceLoads()).toBe(2)
  })

  it('edits a custom price in place with its version and a fixed model and date', async () => {
    await open()
    await clickText(i18n.global.t('common.edit'))
    expect((field('statistics.model').element as HTMLInputElement).disabled).toBe(true)
    expect((field('statistics.effective').element as HTMLInputElement).disabled).toBe(true)
    await field('statistics.output_usd').setValue('20')
    await field('statistics.cache_read_usd').setValue('30')
    await field('statistics.cache_write_usd').setValue('40')
    await save()
    expect(puts()).toEqual([{
      url: '/api/admin/model-prices', version: '2',
      body: { provider: 'claude', model: 'demo-model-b', effective_from: '2026-05-01', input_usd: '1', output_usd: '20', cache_read_usd: '30', cache_write_usd: '40' },
    }])
  })

  it('starts a new price from a blank form even after another one was opened', async () => {
    await open()
    await clickText(i18n.global.t('common.edit'))
    await clickText(i18n.global.t('common.create'))
    const model = field('statistics.model')
    expect((model.element as HTMLInputElement).disabled).toBe(false)
    expect((model.element as HTMLInputElement).value).toBe('')
    await model.setValue('demo-model-c')
    await dialog().get('input[type=radio][value=opencode]').setValue()
    for (const key of ['input_usd', 'output_usd', 'cache_read_usd', 'cache_write_usd']) await field(`statistics.${key}`).setValue('9')
    await save()
    expect(puts()).toEqual([{
      url: '/api/admin/model-prices', version: '0',
      body: { provider: 'opencode', model: 'demo-model-c', effective_from: '2026-09-20', input_usd: '9', output_usd: '9', cache_read_usd: '9', cache_write_usd: '9' },
    }])
  })

  it('keeps the dialog open with what was typed when saving fails', async () => {
    const normal = reply.getMockImplementation()!
    reply.mockImplementation((method, url) => method === 'put' ? { status: 409, body: { code: 409, message: '价格已被别人改过' } } : normal(method, url))
    await open()
    await clickText(i18n.global.t('common.edit'))
    await field('statistics.input_usd').setValue('8')
    await save()
    expect(error).toHaveBeenCalledWith('价格已被别人改过')
    expect(dialog().get('.el-overlay').isVisible()).toBe(true)
    expect((field('statistics.input_usd').element as HTMLInputElement).value).toBe('8')
  })
})
