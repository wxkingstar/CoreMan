import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import ElementPlus, { ElMessage, ElMessageBox } from 'element-plus'
import { createPinia, setActivePinia } from 'pinia'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

vi.mock('@/api/runtimeNodes', () => ({
  runtimeSeats: { startLogin: vi.fn(), completeLogin: vi.fn(), pause: vi.fn(), probeQuota: vi.fn() },
}))
import { runtimeSeats } from '@/api/runtimeNodes'
import { i18n } from '@/i18n'
import RuntimeSeatsDialog from '@/components/RuntimeSeatsDialog.vue'

const seat = (id: string, label: string, active: boolean, login = 'ready') => ({ id, label, account: `${id}@example.com`, login, active })
const SEATS = [seat('default', '', true), seat('spare', '备用', false)]
const CLAUDE_LOGIN = { session_id: 's1', authorization_url: 'https://example.com/authorize', user_code: '', needs_code: true, expires_in: 900 }

// el-dialog 渲染到 body 下，元素都从 document 里找。
const q = <T extends Element = HTMLElement>(selector: string) => document.querySelector(selector) as T | null
async function click(selector: string) {
  q<HTMLButtonElement>(selector)!.click()
  await flushPromises()
}
async function type(selector: string, value: string) {
  const input = q<HTMLInputElement>(`input${selector}`)!
  input.value = value
  input.dispatchEvent(new Event('input'))
  await flushPromises()
}
/** 登录弹框是否还开着（关闭后元素仍在，只是隐藏）。 */
const loginOpen = () => {
  const overlay = q('[data-test="seat-login-finish"]')?.closest<HTMLElement>('.el-overlay')
  return !!overlay && overlay.style.display !== 'none'
}

let wrapper: VueWrapper
async function mountDialog(provider: string, seats: unknown[] = SEATS) {
  const capabilities = { [provider]: { installed: true, login: 'ready', seat_switch_v1: true, seat_quota_probe_v1: true, seats } }
  wrapper = mount(RuntimeSeatsDialog, {
    props: { node: { id: 'n1', name: 'demo-node', capabilities, backends: [] } as never, visible: true },
    global: { plugins: [ElementPlus, i18n] },
    attachTo: document.body,
  })
  await flushPromises()
}

const toast = () => ({
  success: vi.spyOn(ElMessage, 'success').mockReturnValue({ close: () => {} }),
  warning: vi.spyOn(ElMessage, 'warning').mockReturnValue({ close: () => {} }),
  error: vi.spyOn(ElMessage, 'error').mockReturnValue({ close: () => {} }),
})
let messages: ReturnType<typeof toast>

beforeEach(() => {
  setActivePinia(createPinia())
  vi.resetAllMocks()
  messages = toast()
})
afterEach(() => {
  wrapper.unmount()
  vi.restoreAllMocks()
})

describe('signing in to a runtime seat', () => {
  // Codex 的授权码是反过来的：页面显示代码，用户到浏览器里输入，回来只点「我已完成」。
  it('shows the one-time code for Codex and finishes without asking for a code back', async () => {
    vi.mocked(runtimeSeats.startLogin).mockResolvedValueOnce({ session_id: 's9', authorization_url: 'https://example.com/device', user_code: 'AB-CD', needs_code: false, expires_in: 600 } as never)
    vi.mocked(runtimeSeats.completeLogin).mockResolvedValueOnce({ seats: SEATS } as never)
    await mountDialog('codex', [SEATS[0], seat('spare', '备用', false, 'required')])
    await click('[data-test="login-spare"]')
    expect(runtimeSeats.startLogin).toHaveBeenCalledWith('n1', 'codex', 'spare', 'oauth')
    expect(q('[data-test="seat-user-code"]')?.textContent).toContain('AB-CD')
    expect(document.body.textContent).toContain('输入下面的一次性代码')
    expect(q('[data-test="seat-login-link"]')!.getAttribute('href')).toBe('https://example.com/device')
    expect(q('[data-test="seat-login-code"]')).toBeNull()
    const finish = q<HTMLButtonElement>('[data-test="seat-login-finish"]')!
    expect(finish.textContent).toContain('我已完成')
    expect(finish.disabled).toBe(false)
    await click('[data-test="seat-login-finish"]')
    expect(runtimeSeats.completeLogin).toHaveBeenCalledWith('n1', 'codex', 'spare', { session_id: 's9' })
    expect(messages.success).toHaveBeenCalledWith('「备用」已完成授权')
    expect(loginOpen()).toBe(false)
  })

  it('keeps the sign-in dialog open for another try when the code is rejected', async () => {
    vi.mocked(runtimeSeats.startLogin).mockResolvedValueOnce(CLAUDE_LOGIN as never)
    vi.mocked(runtimeSeats.completeLogin).mockRejectedValueOnce(new Error('认证码已过期'))
    await mountDialog('claude')
    await click('[data-test="login-spare"]')
    await type('[data-test="seat-login-code"]', 'old-code')
    await click('[data-test="seat-login-finish"]')
    expect(messages.error).toHaveBeenCalledWith('认证码已过期')
    expect(messages.success).not.toHaveBeenCalled()
    expect(loginOpen()).toBe(true)
    expect(q('[data-test="seats-claude"]')!.textContent).not.toContain('已授权')
    // 按钮恢复可点，换一个码能接着提交。
    vi.mocked(runtimeSeats.completeLogin).mockResolvedValueOnce({ seats: SEATS } as never)
    await type('[data-test="seat-login-code"]', 'new-code')
    expect(q<HTMLButtonElement>('[data-test="seat-login-finish"]')!.disabled).toBe(false)
    await click('[data-test="seat-login-finish"]')
    expect(runtimeSeats.completeLogin).toHaveBeenLastCalledWith('n1', 'claude', 'spare', { session_id: 's1', code: 'new-code' })
    expect(loginOpen()).toBe(false)
  })

  it('reports why a sign-in could not be started and does not open the dialog', async () => {
    vi.mocked(runtimeSeats.startLogin).mockRejectedValueOnce(new Error('节点离线'))
    await mountDialog('claude')
    await click('[data-test="login-spare"]')
    expect(messages.error).toHaveBeenCalledWith('节点离线')
    expect(loginOpen()).toBe(false)
    expect(q('[data-test="login-spare"]')!.classList).not.toContain('is-loading')
  })
})

describe('pausing a runtime seat', () => {
  beforeEach(() => { vi.spyOn(ElMessageBox, 'confirm').mockResolvedValue('confirm' as never) })
  const paused = (id: string) => ({ seats: SEATS.map(s => ({ ...s, paused: s.id === id })), moving: false })

  // 自动切换没开时员工留在原席位，要靠这句提醒管理员手动迁走。
  it('warns that bots stay put when the current seat is paused without auto switching', async () => {
    vi.mocked(runtimeSeats.pause).mockResolvedValueOnce({ ...paused('default'), auto_switch_mode: 'observe' } as never)
    await mountDialog('claude')
    await click('[data-test="pause-default"]')
    expect(messages.warning).toHaveBeenCalledWith(expect.stringContaining('员工不会被换走'))
    expect(messages.success).not.toHaveBeenCalled()
    expect(q('[data-test="paused-default"]')).not.toBeNull()
  })

  it.each([
    ['a spare seat', 'spare', 'observe'],
    ['the current seat with nobody to move', 'default', 'on'],
  ])('only confirms when pausing %s', async (_name, id, mode) => {
    vi.mocked(runtimeSeats.pause).mockResolvedValueOnce({ ...paused(id), auto_switch_mode: mode } as never)
    await mountDialog('claude')
    await click(`[data-test="pause-${id}"]`)
    expect(runtimeSeats.pause).toHaveBeenCalledWith('n1', 'claude', id)
    expect(q(`[data-test="paused-${id}"]`)).not.toBeNull()
    expect(messages.success).toHaveBeenCalledWith('已暂停服务')
    expect(messages.warning).not.toHaveBeenCalled()
  })

  it('reports a failed pause and leaves the seat in service', async () => {
    vi.mocked(runtimeSeats.pause).mockRejectedValueOnce(new Error('席位已被移除'))
    await mountDialog('claude')
    await click('[data-test="pause-default"]')
    expect(messages.error).toHaveBeenCalledWith('席位已被移除')
    expect(q('[data-test="paused-default"]')).toBeNull()
    expect(q('[data-test="pause-default"]')!.classList).not.toContain('is-loading')
  })
})

describe('refreshing a seat quota', () => {
  it('says so when no usage could be read', async () => {
    vi.mocked(runtimeSeats.probeQuota).mockResolvedValueOnce({ observed: false, seats: SEATS } as never)
    await mountDialog('claude')
    await click('[data-test="probe-spare"]')
    expect(messages.warning).toHaveBeenCalledWith('这个席位没有读到额度数据')
    expect(messages.success).not.toHaveBeenCalled()
  })

  it('confirms once usage was read', async () => {
    vi.mocked(runtimeSeats.probeQuota).mockResolvedValueOnce({ observed: true, seats: SEATS } as never)
    await mountDialog('claude')
    await click('[data-test="probe-spare"]')
    expect(runtimeSeats.probeQuota).toHaveBeenCalledWith('n1', 'claude', 'spare')
    expect(messages.success).toHaveBeenCalledWith('额度已刷新')
    expect(messages.warning).not.toHaveBeenCalled()
  })

  it('reports a failed refresh and lets the user retry', async () => {
    vi.mocked(runtimeSeats.probeQuota).mockRejectedValueOnce(new Error('读取超时'))
    await mountDialog('claude')
    await click('[data-test="probe-spare"]')
    expect(messages.error).toHaveBeenCalledWith('读取超时')
    expect(q('[data-test="probe-spare"]')!.classList).not.toContain('is-loading')
  })
})

describe('signing in to two seats in a row', () => {
  it('does not start a second sign-in before the first one opened its dialog', async () => {
    let open!: (session: object) => void
    vi.mocked(runtimeSeats.startLogin).mockClear()
    vi.mocked(runtimeSeats.startLogin).mockImplementationOnce(() => new Promise((resolve) => { open = resolve as never }))
    vi.mocked(runtimeSeats.probeQuota).mockResolvedValueOnce({ observed: true, seats: SEATS } as never)
    await mountDialog('claude')
    await click('[data-test="login-spare"]')
    // 等待期间做别的操作（刷新额度）也不能把登录放开。
    await click('[data-test="probe-spare"]')
    await click('[data-test="login-default"]')
    expect(runtimeSeats.startLogin).toHaveBeenCalledTimes(1)
    open(CLAUDE_LOGIN)
    await flushPromises()
    expect(q('[data-test="seat-login-link"]')!.getAttribute('href')).toBe(CLAUDE_LOGIN.authorization_url)
  })
})
