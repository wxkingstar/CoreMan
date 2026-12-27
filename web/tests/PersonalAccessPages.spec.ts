import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import ElementPlus, { ElMessage, ElMessageBox } from 'element-plus'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type { Component } from 'vue'
import { createMemoryHistory, createRouter } from 'vue-router'
vi.mock('@/api/apiAccess', () => ({
  apiTokens: { list: vi.fn(), bots: vi.fn(), create: vi.fn(), revoke: vi.fn() },
  oauthGrants: { list: vi.fn(), revoke: vi.fn() },
}))
vi.mock('@/api/advice', () => ({ adviceApi: { get: vi.fn(), request: vi.fn() } }))
import { adviceApi, type AdviceState } from '@/api/advice'
import { apiTokens, oauthGrants, type ApiToken, type OAuthGrant } from '@/api/apiAccess'
import { ApiError } from '@/api/client'
import { i18n } from '@/i18n'
import ApiTasksGuideView from '@/views/ApiTasksGuideView.vue'
import MyAdviceView from '@/views/MyAdviceView.vue'
import MyApiTokensView from '@/views/MyApiTokensView.vue'

const t = i18n.global.t
let wrapper: VueWrapper
let router: ReturnType<typeof createRouter>
async function render(component: Component, stubs = {}) {
  router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/:p(.*)*', component: { template: '<div />' } }] })
  wrapper = mount(component, { global: { plugins: [ElementPlus, i18n, router], stubs }, attachTo: document.body })
  await flushPromises()
}
const inPage = (selector: string) => document.body.querySelector<HTMLElement>(selector)
const button = (text: string) => [...document.body.querySelectorAll<HTMLButtonElement>('button')].find(el => el.textContent?.trim() === text)!
async function press(target: HTMLElement | null) { target!.click(); await flushPromises() }
const byTest = (name: string) => inPage(`[data-test="${name}"]`)
const writeText = vi.fn()

beforeEach(() => {
  writeText.mockReset().mockResolvedValue(undefined)
  vi.stubGlobal('navigator', { ...navigator, clipboard: { writeText } })
  for (const kind of ['success', 'warning', 'error', 'info'] as const) vi.spyOn(ElMessage, kind).mockReturnValue({ close: () => {} })
})
afterEach(() => { wrapper.unmount(); document.body.innerHTML = ''; vi.useRealTimers(); vi.unstubAllGlobals(); vi.restoreAllMocks() })

describe('API guide', () => {
  const reply = (status: number, body: string) => ({ ok: status < 400, status, text: () => Promise.resolve(body) })

  it('says the agent version could not be loaded instead of showing the error page as the guide', async () => {
    const fetch = vi.fn().mockResolvedValueOnce(reply(404, '<h1>Not Found</h1>')).mockResolvedValue(reply(200, '# Guide'))
    vi.stubGlobal('fetch', fetch)
    await render(ApiTasksGuideView)
    await press(byTest('agent-version'))
    expect(ElMessage.error).toHaveBeenCalledWith('HTTP 404')
    expect(byTest('agent-guide')).toBeNull()
    expect(document.body.textContent).not.toContain('Not Found')
    expect((byTest('copy-agent-guide') as HTMLButtonElement).disabled).toBe(true)
    // 再点一次重新取；取到之后再打开就不重复请求。
    await press(byTest('agent-version'))
    expect(byTest('agent-guide')?.textContent).toContain('Guide')
    expect((byTest('copy-agent-guide') as HTMLButtonElement).disabled).toBe(false)
    await press(byTest('agent-version'))
    expect(fetch).toHaveBeenCalledTimes(2)
  })

  // 链接是交给别处的 AI 去读的：没有域名它打不开。
  it('copies the full address of the agent version', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(reply(200, '# Guide')))
    await render(ApiTasksGuideView)
    await press(byTest('agent-version'))
    await press(button(t('apiTasksGuide.agentDrawer.copyLink')))
    expect(writeText.mock.calls).toEqual([[`${window.location.origin}/integration/api-tasks-agent-guide.md`]])
    expect(ElMessage.success).toHaveBeenCalledWith(t('apiTasksGuide.agentDrawer.copied'))
  })

  it('says the address was not copied when the clipboard is not available', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(reply(200, '# Guide')))
    writeText.mockRejectedValue(new Error('denied'))
    await render(ApiTasksGuideView)
    await press(byTest('agent-version'))
    await press(button(t('apiTasksGuide.agentDrawer.copyLink')))
    expect(ElMessage.error).toHaveBeenCalledWith('denied')
    expect(ElMessage.success).not.toHaveBeenCalled()
  })

  it('leads to the token page', async () => {
    await render(ApiTasksGuideView)
    await press(button(t('apiTasksGuide.goTokens')))
    expect(router.currentRoute.value.path).toBe('/my-api-tokens')
  })
})

describe('usage advice', () => {
  const base: AdviceState = { days: 14, min_messages: 10, enough: true, notify: false, status: 'running', error: null, next_at: null, advice: null }
  const done: AdviceState = {
    ...base, status: 'done',
    advice: {
      report: {
        headline: '目标一次说清', summary: '目标说得清楚', strengths: [], opportunities: [],
        improvements: [
          { title: '合并成一次说', detail: '分了五次', said: [], try_this: '把这批表格一次整理完' },
          { title: '给出期限', detail: '没说什么时候要', said: [], try_this: '周五前给我初稿' },
        ],
      },
      stats: { days: 14, messages: 42, active_days: 9, bots: [], median_seconds: 95, long_runs: 1, long_segment_share: 0, longest_segment: 12, tasks: 2, schedules: 1, daily: [] },
      finished_at: '2026-12-23T04:00:00Z', since: '2026-12-09T04:00:00Z', until: '2026-12-23T04:00:00Z',
    },
  }
  beforeEach(() => { vi.mocked(adviceApi.get).mockReset().mockResolvedValue(done) })

  it('copies the suggested wording it stands next to', async () => {
    await render(MyAdviceView)
    await wrapper.findAll('[data-test="copy"]')[1].trigger('click'); await flushPromises()
    expect(writeText.mock.calls).toEqual([['周五前给我初稿']])
    expect(ElMessage.success).toHaveBeenCalledWith('已复制')
  })

  it('asks to copy by hand when the clipboard is not available', async () => {
    writeText.mockRejectedValue(new Error('denied'))
    await render(MyAdviceView)
    await wrapper.get('[data-test="copy"]').trigger('click'); await flushPromises()
    expect(ElMessage.info).toHaveBeenCalledWith('没能复制，请选中文字手动复制')
    expect(ElMessage.success).not.toHaveBeenCalled()
  })

  it.each([[95, '2 分钟'], [59, '59 秒']])('shows the numbers it is based on, with a usual reply time of %i seconds', async (median_seconds, median) => {
    vi.mocked(adviceApi.get).mockResolvedValue({ ...done, advice: { ...done.advice!, stats: { ...done.advice!.stats, median_seconds } } })
    await render(MyAdviceView)
    expect(wrapper.findAll('.evidence dl > div').map(el => [el.get('dt').text(), el.get('dd').text()])).toEqual([
      ['发出的消息', '42 条'], ['使用天数', '9 天'], ['一次回复通常用时', median],
      ['最长一段连续对话', '12 条'], ['发起的任务', '2 件'], ['启用中的定时任务', '1 个'],
    ])
  })

  it('keeps waiting for the report when one check along the way fails', async () => {
    vi.useFakeTimers()
    vi.mocked(adviceApi.get).mockReset()
      .mockResolvedValueOnce(base).mockRejectedValueOnce(new ApiError(502, 502, '网关超时')).mockResolvedValue(done)
    await render(MyAdviceView)
    await vi.advanceTimersByTimeAsync(5000); await flushPromises()
    expect(wrapper.get('.el-alert').text()).toContain('网关超时')
    expect(wrapper.find('[data-test="working"]').exists()).toBe(true)
    await vi.advanceTimersByTimeAsync(5000); await flushPromises()
    expect(wrapper.get('[data-test="report"]').text()).toContain('目标说得清楚')
    expect(wrapper.find('.el-alert').exists()).toBe(false)
    expect(wrapper.find('[data-test="working"]').exists()).toBe(false)
  })
})

describe('API tokens', () => {
  const token: ApiToken = {
    id: 't1', name: '工单系统', prefix: 'cmt_abcdefgh', status: 'active',
    bots: [{ id: 'b1', name: 'Demo 助手', bot_key: 'demo', api_access: false }, { id: 'b2', name: 'Demo 客服', bot_key: 'desk', api_access: true }],
    expires_at: '2027-01-01T00:00:00Z', last_used_at: null, revoked_at: null, created_at: '2026-11-06T00:00:00Z',
  }
  const grant: OAuthGrant = { id: 'g1', client_name: 'Demo CLI', scope: ['mcp'], created_at: '2026-11-25T00:00:00Z', last_used_at: null, expires_at: '2026-12-25T00:00:00Z' }
  const SECRET = 'cmt_secret-plaintext'

  beforeEach(() => {
    vi.mocked(apiTokens.list).mockReset().mockResolvedValue([token])
    vi.mocked(apiTokens.bots).mockReset().mockResolvedValue(token.bots)
    vi.mocked(apiTokens.create).mockReset().mockResolvedValue({ ...token, token: SECRET })
    vi.mocked(apiTokens.revoke).mockReset().mockResolvedValue({ ...token, status: 'revoked' })
    vi.mocked(oauthGrants.list).mockReset().mockResolvedValue([grant])
    vi.mocked(oauthGrants.revoke).mockReset().mockResolvedValue(null)
  })

  const revoking = [
    { what: 'token', button: 'revoke-t1', name: '工单系统', call: () => vi.mocked(apiTokens.revoke), id: 't1' },
    { what: 'app authorization', button: 'revoke-grant-g1', name: 'Demo CLI', call: () => vi.mocked(oauthGrants.revoke), id: 'g1' },
  ]
  // 吊销不能撤回，正在用它的对接当场就断：点了取消或关掉确认框，必须什么都没发生。
  it.each(revoking)('revokes a $what only once it is confirmed', async ({ button: name, name: shown, call, id }) => {
    const confirm = vi.spyOn(ElMessageBox, 'confirm').mockRejectedValueOnce('cancel').mockRejectedValueOnce('close').mockResolvedValue('confirm' as never)
    await render(MyApiTokensView)
    await press(byTest(name)); await press(byTest(name))
    expect(confirm).toHaveBeenCalledTimes(2)
    expect(confirm.mock.calls[0][0]).toContain(shown)
    expect(call()).not.toHaveBeenCalled()
    expect(apiTokens.list).toHaveBeenCalledTimes(1)
    await press(byTest(name))
    expect(call().mock.calls).toEqual([[id]])
    expect(apiTokens.list).toHaveBeenCalledTimes(2)
  })

  it.each(revoking)('says why a $what could not be revoked and keeps it listed', async ({ button: name, name: shown, call }) => {
    vi.spyOn(ElMessageBox, 'confirm').mockResolvedValue('confirm' as never)
    call().mockRejectedValue(new ApiError(503, 503, '服务暂时不可用'))
    await render(MyApiTokensView)
    await press(byTest(name))
    expect(ElMessage.error).toHaveBeenCalledWith('服务暂时不可用')
    expect(ElMessage.success).not.toHaveBeenCalled()
    expect(wrapper.text()).toContain(shown)
    expect(byTest(name)).not.toBeNull()
  })

  it('offers no revoking for a token that no longer works', async () => {
    vi.mocked(apiTokens.list).mockResolvedValue([token, { ...token, id: 't2', status: 'revoked' }, { ...token, id: 't3', status: 'expired' }])
    await render(MyApiTokensView)
    expect(wrapper.findAll('[data-test^="revoke-t"]').map(el => el.attributes('data-test'))).toEqual(['revoke-t1'])
  })

  async function fill(name: string, bot?: string) {
    await press(byTest('create-token'))
    const input = inPage('input[data-test="token-name"]') as HTMLInputElement
    input.value = name; input.dispatchEvent(new Event('input')); await flushPromises()
    if (!bot) return
    await press(inPage('[data-test="token-bots"] .el-select__wrapper'))
    await press([...document.body.querySelectorAll<HTMLElement>('.el-select-dropdown__item')].find(el => el.textContent?.trim().startsWith(bot))!)
  }

  it('asks to pick an AI employee before creating a token', async () => {
    await render(MyApiTokensView)
    await fill('工单系统')
    await press(byTest('submit-token'))
    expect(ElMessage.warning).toHaveBeenCalledWith('请至少选择一个 AI 员工')
    expect(apiTokens.create).not.toHaveBeenCalled()
    expect(byTest('submit-token')!.closest('.el-overlay')!.getAttribute('style') ?? '').not.toContain('display: none')
  })

  it.each([
    ['tokens', () => vi.mocked(apiTokens.list)], ['app authorizations', () => vi.mocked(oauthGrants.list)],
  ])('shows why the %s could not be loaded instead of claiming there are none', async (_name, failing) => {
    vi.mocked(apiTokens.list).mockResolvedValue([]); vi.mocked(oauthGrants.list).mockResolvedValue([])
    failing().mockRejectedValueOnce(new ApiError(503, 503, '服务暂时不可用'))
    await render(MyApiTokensView)
    expect(wrapper.get('.el-alert').text()).toContain('服务暂时不可用')
    expect(wrapper.text()).not.toContain('还没有 API 令牌')
    expect(wrapper.text()).not.toContain('还没有授权过本机应用')
    // 真的一个都没有时才这么说。
    await press(button('刷新'))
    expect(wrapper.find('.el-alert').exists()).toBe(false)
    expect(wrapper.text()).toContain('还没有 API 令牌')
    expect(wrapper.text()).toContain('还没有授权过本机应用')
  })

  it('does not open the form when the employees cannot be loaded', async () => {
    vi.mocked(apiTokens.bots).mockRejectedValue(new ApiError(503, 503, '服务暂时不可用'))
    await render(MyApiTokensView)
    await press(byTest('create-token'))
    expect(ElMessage.error).toHaveBeenCalledWith('服务暂时不可用')
    expect(byTest('token-name')).toBeNull()
  })

  it('keeps the form and what was filled in when creating fails', async () => {
    vi.mocked(apiTokens.create).mockRejectedValueOnce(new ApiError(409, 409, '令牌数量已到上限'))
    await render(MyApiTokensView)
    // 名字两头的空格不存。
    await fill(' 工单系统 ', 'Demo 客服')
    await press(byTest('submit-token'))
    expect(ElMessage.error).toHaveBeenCalledWith('令牌数量已到上限')
    expect(document.body.textContent).not.toContain('令牌已创建')
    const overlay = byTest('submit-token')!.closest<HTMLElement>('.el-overlay')!
    expect(overlay.style.display).not.toBe('none')
    expect((inPage('input[data-test="token-name"]') as HTMLInputElement).value).toBe(' 工单系统 ')
    // 原样再点一次就能建成。
    await press(byTest('submit-token'))
    expect(vi.mocked(apiTokens.create).mock.calls).toEqual([['工单系统', ['b2'], 90], ['工单系统', ['b2'], 90]])
    expect(byTest('token-plaintext')?.textContent).toBe(SECRET)
  })

  it('opens an empty form after one was given up', async () => {
    await render(MyApiTokensView)
    await fill('工单系统', 'Demo 客服')
    await press(button('取消'))
    await press(byTest('create-token'))
    expect((inPage('input[data-test="token-name"]') as HTMLInputElement).value).toBe('')
    expect(document.body.querySelectorAll('[data-test="token-bots"] .el-tag')).toHaveLength(0)
  })

  async function created() {
    // 对话框的 close 事件由真实的过渡触发，默认的 transition 替身不会发。
    await render(MyApiTokensView, { transition: false })
    await fill('工单系统', 'Demo 客服')
    await press(byTest('submit-token'))
    expect(byTest('token-plaintext')?.textContent).toBe(SECRET)
  }

  it('copies the new token as it is', async () => {
    await created()
    await press(button('复制'))
    expect(writeText.mock.calls).toEqual([[SECRET]])
    expect(ElMessage.success).toHaveBeenCalledWith('已复制')
  })

  // 没复制成却说复制了，关掉窗口原文就找不回来了。
  it('does not claim the token was copied when the clipboard is not available', async () => {
    writeText.mockRejectedValue(new Error('denied'))
    await created()
    await press(button('复制'))
    expect(ElMessage.success).not.toHaveBeenCalled()
    expect(byTest('token-plaintext')?.textContent).toBe(SECRET)
  })

  // 原文只给看一次：两种关法都要把它从页面上清掉。
  it.each([
    ['the close button', () => button('关闭')],
    ['the cross', () => byTest('token-plaintext')!.closest('.el-dialog')!.querySelector<HTMLElement>('.el-dialog__headerbtn')],
  ])('wipes the new token from the page when closed with %s', async (_name, closer) => {
    await created()
    await press(closer())
    expect(document.body.textContent).not.toContain(SECRET)
  })

  it('marks the employees that would refuse the token, in the list and when picking', async () => {
    await render(MyApiTokensView, { transition: false })
    const tags = wrapper.findAll('.bot-tag').slice(0, 2)
    expect(tags.map(tag => [tag.text(), tag.attributes('title'), tag.classes().includes('el-tag--warning')])).toEqual([
      ['Demo 助手', '未开启 API 驱动', true], ['Demo 客服', '', false],
    ])
    await press(byTest('create-token'))
    await press(inPage('[data-test="token-bots"] .el-select__wrapper'))
    expect([...document.body.querySelectorAll('.el-select-dropdown__item')].map(el => el.textContent?.trim())).toEqual(['Demo 助手（未开启 API 驱动）', 'Demo 客服'])
  })
})
