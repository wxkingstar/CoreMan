import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

vi.mock('qrcode', () => ({ default: { toDataURL: vi.fn().mockResolvedValue('data:image/png;base64,qr') } }))
vi.mock('@/api/feishuApps', () => ({
  feishuApps: { startRegistration: vi.fn(), registration: vi.fn(), cancelRegistration: vi.fn() },
}))
vi.mock('@/api/wecomBots', () => ({
  wecomBots: { startProvision: vi.fn(), provision: vi.fn(), cancelProvision: vi.fn() },
}))

import { feishuApps, type FeishuRegistration } from '@/api/feishuApps'
import { wecomBots, type WecomProvision } from '@/api/wecomBots'
import FeishuRegistrationDialog from '@/components/feishuApp/FeishuRegistrationDialog.vue'
import WecomProvisionDialog from '@/components/wecomBot/WecomProvisionDialog.vue'
import { i18n } from '@/i18n'

function reg(over: Partial<FeishuRegistration> = {}): FeishuRegistration {
  return { id: 's1', purpose: 'create', status: 'pending', bot_id: null, app_id: null, url: 'https://example.com/scan', expires_at: '', retry_after: 2, error: null, created_at: null, reused: false, ...over }
}
function prov(over: Partial<WecomProvision> = {}): WecomProvision {
  return {
    id: 's1', status: 'pending', bot_id: null, wecom_bot_id: null, url: 'https://example.com/scan', upstream_status: null, verified: false,
    expires_at: '2026-09-19T08:05:00Z', retry_after: 2, error: null, created_at: null, reused: false, ...over,
  }
}

/** 两个平台的扫码弹窗各写了一份轮询，规则相同，同一组用例都要过。 */
const PLATFORMS = [
  {
    name: 'Feishu', component: FeishuRegistrationDialog, qr: '[data-test="registration-qr"]',
    start: vi.mocked(feishuApps.startRegistration) as ReturnType<typeof vi.fn>,
    query: vi.mocked(feishuApps.registration) as ReturnType<typeof vi.fn>,
    cancel: vi.mocked(feishuApps.cancelRegistration) as ReturnType<typeof vi.fn>,
    pending: (id = 's1') => reg({ id }), done: reg({ status: 'succeeded', url: null, app_id: 'cli_1' }),
  },
  {
    name: 'WeCom', component: WecomProvisionDialog, qr: '[data-test="provision-qr"]',
    start: vi.mocked(wecomBots.startProvision) as ReturnType<typeof vi.fn>,
    query: vi.mocked(wecomBots.provision) as ReturnType<typeof vi.fn>,
    cancel: vi.mocked(wecomBots.cancelProvision) as ReturnType<typeof vi.fn>,
    pending: (id = 's1') => prov({ id }), done: prov({ status: 'succeeded', url: null, wecom_bot_id: 'aib-1', verified: true }),
  },
]

let wrapper: VueWrapper
const text = () => document.body.textContent ?? ''
async function advance(ms: number) {
  await vi.advanceTimersByTimeAsync(ms)
  await flushPromises()
}

beforeEach(() => {
  vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
  for (const platform of PLATFORMS) for (const fn of [platform.start, platform.query, platform.cancel]) fn.mockReset()
})
afterEach(() => {
  if (wrapper.exists()) wrapper.unmount()
  vi.useRealTimers()
  document.body.innerHTML = ''
})

describe.each(PLATFORMS)('$name scan dialog on a flaky network', ({ component, qr, start, query, cancel, pending, done }) => {
  async function open() {
    wrapper = mount(component as typeof FeishuRegistrationDialog, {
      props: { purpose: 'create', visible: true },
      global: { plugins: [ElementPlus, i18n] },
      attachTo: document.body,
    })
    await flushPromises()
  }

  it('keeps the QR code and goes on asking until the scan is done', async () => {
    start.mockResolvedValue(pending())
    query.mockRejectedValueOnce(new Error('网络连接中断')).mockRejectedValueOnce(new Error('网络连接中断')).mockResolvedValueOnce(done)
    await open()
    await advance(2000)
    expect(query).toHaveBeenCalledTimes(1)
    expect(text()).toContain('网络连接中断')
    expect(document.querySelector(qr)).not.toBeNull()

    await advance(4999)
    expect(query).toHaveBeenCalledTimes(1)
    await advance(1)
    expect(query).toHaveBeenCalledTimes(2)
    await advance(5000)
    expect(query.mock.calls).toEqual([['s1'], ['s1'], ['s1']])
    expect(wrapper.emitted('succeeded')).toHaveLength(1)
    // 有结果就停，不再继续查。
    await advance(60000)
    expect(query).toHaveBeenCalledTimes(3)
  })

  it('stops asking once the dialog is closed after a failed query', async () => {
    start.mockResolvedValue(pending())
    query.mockRejectedValue(new Error('网络连接中断'))
    await open()
    await advance(2000)
    wrapper.findComponent({ name: 'ElDialog' }).vm.$emit('close')
    await flushPromises()
    expect(cancel).toHaveBeenCalledWith('s1')
    await advance(60000)
    expect(query).toHaveBeenCalledTimes(1)
  })

  it.each([
    { how: 'the page hides the dialog', leave: () => wrapper.setProps({ visible: false }) },
    { how: 'the page itself is left', leave: () => wrapper.unmount() },
  ])('stops asking when $how after a failed query', async ({ leave }) => {
    start.mockResolvedValue(pending())
    query.mockRejectedValue(new Error('网络连接中断'))
    await open()
    await advance(2000)
    await leave()
    await advance(60000)
    expect(query).toHaveBeenCalledTimes(1)
  })

  it('ignores a query of the previous scan that fails after a new one was opened', async () => {
    let failOld: (reason: Error) => void = () => {}
    start.mockResolvedValueOnce(pending('old')).mockResolvedValueOnce(pending('new'))
    query.mockImplementationOnce(() => new Promise((_resolve, reject) => { failOld = reject }))
    await open()
    await advance(2000)
    expect(query).toHaveBeenLastCalledWith('old')
    await wrapper.setProps({ visible: false })
    await wrapper.setProps({ visible: true })
    await flushPromises()
    failOld(new Error('上一次的请求超时'))
    await flushPromises()
    expect(text()).not.toContain('上一次的请求超时')
    query.mockResolvedValue(pending('new'))
    await advance(2000)
    expect(query.mock.calls).toEqual([['old'], ['new']])
  })
})

it.each([
  { props: { visibility: true }, extra: { visibility: true } },
  { props: { observe: true }, extra: { observe: true } },
  { props: {}, extra: {} },
])('asks Feishu only for the extra permissions the caller needs: $extra', async ({ props, extra }) => {
  vi.mocked(feishuApps.startRegistration).mockResolvedValue(reg({ purpose: 'update' }))
  wrapper = mount(FeishuRegistrationDialog, {
    props: { purpose: 'update', botId: 'b1', visible: true, ...props },
    global: { plugins: [ElementPlus, i18n] },
    attachTo: document.body,
  })
  await flushPromises()
  expect(vi.mocked(feishuApps.startRegistration).mock.calls).toEqual([[{ purpose: 'update', bot_id: 'b1', ...extra }]])
})
