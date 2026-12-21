import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus, { ElMessageBox } from 'element-plus'
import { createPinia, setActivePinia } from 'pinia'
import { beforeEach, describe, expect, it, vi } from 'vitest'

const { seat } = vi.hoisted(() => ({
  seat: (id: string, label: string, active: boolean, login = 'ready') => ({ id, label, account: `${id}@example.com`, login, active }),
}))

vi.mock('@/api/runtimeNodes', () => ({
  runtimeSeats: {
    create: vi.fn().mockResolvedValue({ seat_id: 'aaaaaaaaaaaa', seats: [seat('default', '', true), seat('aaaaaaaaaaaa', '张三', false, 'required')] }),
    startLogin: vi.fn().mockResolvedValue({ session_id: 's1', authorization_url: 'https://claude.com/cai/oauth/authorize?code=true', user_code: '', needs_code: true, expires_in: 900 }),
    completeLogin: vi.fn().mockResolvedValue({ seats: [seat('default', '', true), seat('aaaaaaaaaaaa', '张三', false)] }),
    activate: vi.fn().mockResolvedValue({ seats: [seat('default', '', false), seat('aaaaaaaaaaaa', '张三', true)] }),
    remove: vi.fn().mockResolvedValue({ seats: [seat('default', '', true)] }),
    probeQuota: vi.fn().mockResolvedValue({ observed: true, seats: [] }),
    pause: vi.fn().mockResolvedValue({ seats: [{ ...seat('default', '', true), paused: true }], moving: true, auto_switch_mode: 'on' }),
    resume: vi.fn().mockResolvedValue({ seats: [seat('default', '', true)] }),
  },
}))
import { runtimeSeats } from '@/api/runtimeNodes'
import { i18n } from '@/i18n'
import RuntimeSeatsDialog from '@/components/RuntimeSeatsDialog.vue'

const node = (claude: Record<string, unknown>) => ({
  id: 'n1', name: 'runtime-02',
  capabilities: { claude: { installed: true, login: 'ready', ...claude }, codex: { installed: false } },
  backends: [{ id: 'r1', model_provider: 'claude', rate_limit_5h_used_pct: 100, rate_limit_5h_resets_at: null, rate_limit_7d_used_pct: 40, rate_limit_7d_resets_at: null, seat_quotas: { aaaaaaaaaaaa: { rate_limit_5h_used_pct: 5, rate_limit_5h_resets_at: null, rate_limit_7d_used_pct: null, rate_limit_7d_resets_at: null } } }],
})

// el-dialog 渲染到 body 下，元素都从 document 里找。
const q = <T extends Element = HTMLElement>(selector: string) => document.querySelector(selector) as T | null
async function type(selector: string, value: string) {
  // el-input 把 data-test 交给内部的 input 元素。
  const input = (q<HTMLInputElement>(`input${selector}`) ?? q<HTMLInputElement>(`${selector} input`))!
  input.value = value
  input.dispatchEvent(new Event('input'))
  await flushPromises()
}
async function click(selector: string) {
  q<HTMLButtonElement>(selector)!.click()
  await flushPromises()
}

function mountDialog(claude: Record<string, unknown>) {
  return mount(RuntimeSeatsDialog, { props: { node: node(claude) as never, visible: true }, global: { plugins: [ElementPlus, i18n] }, attachTo: document.body })
}

describe('RuntimeSeatsDialog', () => {
  beforeEach(() => { setActivePinia(createPinia()) })

  it('keeps a newly added Antigravity seat visible through a stale refresh, then shows its email', async () => {
    const spare = { ...seat('bbbbbbbbbbbb', '备份', false, 'required'), account: '' }
    const provider = { installed: true, seat_switch_v1: true, seats: [seat('default', '', true)] }
    const runtime = { ...node({}), capabilities: { antigravity: provider } }
    vi.mocked(runtimeSeats.create).mockResolvedValueOnce({ seat_id: spare.id, seats: [...provider.seats, spare] } as never)
    vi.mocked(runtimeSeats.completeLogin).mockResolvedValueOnce({ seats: [...provider.seats, { ...spare, login: 'unknown' }] } as never)
    const wrapper = mount(RuntimeSeatsDialog, {
      props: { node: runtime as never, visible: true },
      global: { plugins: [ElementPlus, i18n] }, attachTo: document.body,
    })
    await flushPromises()
    await type('[data-test="seat-label-antigravity"]', '备份')
    await click('[data-test="seat-add-antigravity"]')
    await wrapper.setProps({ node: { ...runtime } as never })
    const section = () => q('[data-test="seats-antigravity"]')!.textContent
    expect(section()).toContain('刚添加')
    expect(section()).toContain('待登录')
    await click('[data-test="login-bbbbbbbbbbbb"]')
    await type('[data-test="seat-login-code"]', 'code')
    await click('[data-test="seat-login-finish"]')
    expect(section()).toContain('已授权，等待运行时上报')
    expect(q('[data-test="activate-bbbbbbbbbbbb"]')!.hasAttribute('disabled')).toBe(true)
    const ready = { ...spare, login: 'ready', account: 'new@example.com' }
    await wrapper.setProps({ node: { ...runtime, capabilities: { antigravity: { ...provider, seats: [...provider.seats, ready] } } } as never })
    expect(section()).toContain('new@example.com')
    expect(section()).not.toContain('等待运行时上报')
    wrapper.unmount()
  })

  it('asks old runtimes to upgrade', async () => {
    const wrapper = mountDialog({})
    await flushPromises()
    expect(document.body.textContent).toContain('请先升级 Runtime')
    wrapper.unmount()
  })

  it('prevents repeat submissions and keeps the name for retry when creation fails', async () => {
    const wrapper = mountDialog({ seat_switch_v1: true, seats: [seat('default', '', true)] })
    await flushPromises()
    const create = vi.mocked(runtimeSeats.create).mockClear().mockRejectedValueOnce(new Error('添加失败'))
    await type('[data-test="seat-label-claude"]', '保留名称')
    const input = q<HTMLInputElement>('input[data-test="seat-label-claude"], [data-test="seat-label-claude"] input')!
    input.dispatchEvent(new KeyboardEvent('keyup', { key: 'Enter' }))
    input.dispatchEvent(new KeyboardEvent('keyup', { key: 'Enter' }))
    await flushPromises()
    expect(create).toHaveBeenCalledTimes(1)
    expect(input.value).toBe('保留名称')
    expect(q('[data-test="seats-claude"]')!.textContent).not.toContain('刚添加')
    expect(wrapper.emitted('changed')).toBeUndefined()
    wrapper.unmount()
  })

  it('adds a seat, signs it in with the code and switches to it', async () => {
    const wrapper = mountDialog({ seat_switch_v1: true, seats: [seat('default', '', true)] })
    await flushPromises()
    expect(document.body.textContent).toContain('默认席位')
    await type('[data-test="seat-label-claude"]', '张三')
    await click('[data-test="seat-add-claude"]')
    expect(runtimeSeats.create).toHaveBeenCalledWith('n1', 'claude', '张三')
    expect(q('[data-test="activate-aaaaaaaaaaaa"]')!.hasAttribute('disabled')).toBe(true)
    // 没在用的席位未登录时不显示额度；登录后显示切走时存下的额度。
    expect(document.querySelectorAll('[data-test="quota-bar"]').length).toBe(2)

    await click('[data-test="login-aaaaaaaaaaaa"]')
    expect(q('[data-test="seat-login-link"]')!.getAttribute('href')).toContain('https://claude.com/')
    await type('[data-test="seat-login-code"]', ' abc#state ')
    await click('[data-test="seat-login-finish"]')
    expect(runtimeSeats.completeLogin).toHaveBeenCalledWith('n1', 'claude', 'aaaaaaaaaaaa', { session_id: 's1', code: 'abc#state' })
    expect(document.querySelectorAll('[data-test="quota-bar"]').length).toBe(4)

    vi.spyOn(ElMessageBox, 'confirm').mockResolvedValueOnce('confirm' as never)
    await click('[data-test="activate-aaaaaaaaaaaa"]')
    expect(runtimeSeats.activate).toHaveBeenCalledWith('n1', 'claude', 'aaaaaaaaaaaa')
    expect(wrapper.emitted('changed')?.length).toBe(3)
    // 当前席位不能移除，默认席位没有移除按钮。
    expect(q('[data-test="remove-aaaaaaaaaaaa"]')!.hasAttribute('disabled')).toBe(true)
    expect(q('[data-test="remove-default"]')).toBeNull()
    wrapper.unmount()
  })

  it('signs OpenCode seats in with an API key', async () => {
    vi.mocked(runtimeSeats.startLogin).mockResolvedValueOnce({ session_id: 's2', authorization_url: 'https://opencode.ai/auth', user_code: '', needs_code: true, expires_in: 900 } as never)
    const wrapper = mount(RuntimeSeatsDialog, {
      props: { node: { id: 'n1', name: 'runtime-02', capabilities: { opencode: { installed: true, login: 'required', seat_switch_v1: true, seats: [seat('default', '', true, 'required')] } }, backends: [] } as never, visible: true },
      global: { plugins: [ElementPlus, i18n] }, attachTo: document.body,
    })
    await flushPromises()
    expect(q('[data-test="seats-opencode"]')?.textContent).toContain('OpenCode')
    q<HTMLButtonElement>('[data-test="seats-opencode"] button')!.click()
    await flushPromises()
    expect(runtimeSeats.startLogin).toHaveBeenCalledWith('n1', 'opencode', 'default', 'oauth')
    expect(document.body.textContent).toContain('OpenCode Go')
    expect(q<HTMLInputElement>('[data-test="seat-login-code"] input, input[data-test="seat-login-code"]')?.placeholder).toBe('API Key')
    wrapper.unmount()
  })

  it('shows each seat with its account quota and marks an exhausted account', async () => {
    const quota = (five: number | null, seven: number | null, exhausted: string | null = null) => ({
      rate_limit_5h_used_pct: five, rate_limit_5h_resets_at: null, rate_limit_7d_used_pct: seven, rate_limit_7d_resets_at: null,
      rate_limit_probed_at: new Date().toISOString(), quota_observation: null, exhausted_until: exhausted,
    })
    const soon = new Date(Date.now() + 3600_000).toISOString()
    const past = new Date(Date.now() - 3600_000).toISOString()
    const wrapper = mountDialog({ seat_switch_v1: true, seats: [
      { ...seat('default', '', true), quota: quota(100, 40, soon) },
      // 备用席位用它账号的额度，不看实例上按席位存的旧快照（那里是 5%）。
      { ...seat('aaaaaaaaaaaa', '张三', false), quota: quota(61, null, past) },
      // 账号没有任何数据：不画进度条。
      { ...seat('bbbbbbbbbbbb', '李四', false), quota: null },
    ] })
    await flushPromises()
    expect(document.querySelectorAll('[data-test="quota-bar"]').length).toBe(4)
    expect(document.body.textContent).toContain('61%')
    expect(document.body.textContent).not.toContain('5%')
    // 只有还没到恢复时间的才标「已用完」。
    const marks = document.querySelectorAll('[data-test="seat-exhausted"]')
    expect(marks.length).toBe(1)
    expect(marks[0].textContent).toContain('已用完')
    // 未声明能力的节点没有「刷新额度」。
    expect(q('[data-test="probe-aaaaaaaaaaaa"]')).toBeNull()
    wrapper.unmount()
  })

  it('refreshes one seat quota on a runtime that supports it', async () => {
    const fresh = { rate_limit_5h_used_pct: 12, rate_limit_5h_resets_at: null, rate_limit_7d_used_pct: null, rate_limit_7d_resets_at: null, rate_limit_probed_at: new Date().toISOString(), quota_observation: null, exhausted_until: null }
    vi.mocked(runtimeSeats.probeQuota).mockResolvedValueOnce({ observed: true, seats: [{ ...seat('default', '', true), quota: null }, { ...seat('aaaaaaaaaaaa', '张三', false), quota: fresh }] } as never)
    const wrapper = mountDialog({ seat_switch_v1: true, seat_quota_probe_v1: true, seats: [{ ...seat('default', '', true), quota: null }, { ...seat('aaaaaaaaaaaa', '张三', false, 'required'), quota: null }, { ...seat('bbbbbbbbbbbb', '李四', false), quota: null }] })
    await flushPromises()
    // 未登录的席位读不了额度。
    expect(q('[data-test="probe-aaaaaaaaaaaa"]')).toBeNull()
    expect(document.querySelectorAll('[data-test="quota-bar"]').length).toBe(0)
    await click('[data-test="probe-bbbbbbbbbbbb"]')
    expect(runtimeSeats.probeQuota).toHaveBeenCalledWith('n1', 'claude', 'bbbbbbbbbbbb')
    expect(document.body.textContent).toContain('12%')
    expect(wrapper.emitted('changed')?.length).toBe(1)
    wrapper.unmount()
  })

  it('offers long-lived token sign-in only on runtimes that support it and shows its expiry', async () => {
    const old = mountDialog({ seat_switch_v1: true, seats: [seat('default', '', true)] })
    await flushPromises()
    expect(q('[data-test="login-token-default"]')).toBeNull()
    old.unmount()

    const token = { ...seat('default', '', true), account: '', auth: 'token', token_expires_at: 1830000000 }
    const wrapper = mountDialog({ seat_switch_v1: true, claude_setup_token_v1: true, seats: [token] })
    await flushPromises()
    expect(q('[data-test="token-default"]')!.textContent).toContain('长期令牌')
    await click('[data-test="login-token-default"]')
    expect(runtimeSeats.startLogin).toHaveBeenLastCalledWith('n1', 'claude', 'default', 'token')
    expect(document.body.textContent).toContain('setup-token')
    await type('[data-test="seat-login-code"]', 'abc#state')
    await click('[data-test="seat-login-finish"]')
    expect(runtimeSeats.completeLogin).toHaveBeenLastCalledWith('n1', 'claude', 'default', { session_id: 's1', code: 'abc#state' })
    wrapper.unmount()
  })

  it('imports an existing Claude token without an OAuth session and masks the input', async () => {
    const wrapper = mountDialog({ seat_switch_v1: true, claude_token_import_v1: true, seats: [seat('default', '', true)] })
    await flushPromises()
    await click('[data-test="import-token-default"]')
    expect(q('[data-test="seat-login-link"]')).toBeNull()
    expect(q('input[type="password"][data-test="seat-import-token"]')).toBeTruthy()
    await type('[data-test="seat-import-token"]', 'abc#state')
    expect(q<HTMLButtonElement>('[data-test="seat-login-finish"]')!.disabled).toBe(true)
    const token = 'sk-ant-oat01-' + 'B'.repeat(60)
    await type('[data-test="seat-import-token"]', `export CLAUDE_CODE_OAUTH_TOKEN="${token}"`)
    await click('[data-test="seat-login-finish"]')
    expect(runtimeSeats.completeLogin).toHaveBeenLastCalledWith('n1', 'claude', 'default', { method: 'import_token', token })
    wrapper.unmount()
  })

  it('lets the user move a token pasted in the code field to the import dialog', async () => {
    const wrapper = mountDialog({ seat_switch_v1: true, claude_token_import_v1: true, seats: [seat('default', '', true)] })
    await flushPromises()
    await click('[data-test="login-default"]')
    const token = 'sk-ant-oat01-' + 'A'.repeat(60)
    await type('[data-test="seat-login-code"]', token)
    expect(q<HTMLButtonElement>('[data-test="seat-login-finish"]')!.disabled).toBe(true)
    await click('[data-test="switch-to-import"]')
    await click('[data-test="seat-login-finish"]')
    expect(runtimeSeats.completeLogin).toHaveBeenLastCalledWith('n1', 'claude', 'default', { method: 'import_token', token })
    wrapper.unmount()
  })

  it('pauses the current seat and resumes it', async () => {
    const wrapper = mountDialog({ seat_switch_v1: true, seats: [seat('default', '', true)] })
    await flushPromises()
    expect(q('[data-test="paused-default"]')).toBeNull()
    vi.spyOn(ElMessageBox, 'confirm').mockResolvedValueOnce('confirm' as never)
    await click('[data-test="pause-default"]')
    expect(runtimeSeats.pause).toHaveBeenCalledWith('n1', 'claude', 'default')
    expect(q('[data-test="paused-default"]')!.textContent).toContain('已暂停')
    expect(document.body.textContent).toContain('正在把员工换走')
    await click('[data-test="resume-default"]')
    expect(runtimeSeats.resume).toHaveBeenCalledWith('n1', 'claude', 'default')
    expect(q('[data-test="paused-default"]')).toBeNull()
    wrapper.unmount()
  })

  it('does not let a paused seat become current', async () => {
    const wrapper = mountDialog({ seat_switch_v1: true, seats: [seat('default', '', true), { ...seat('aaaaaaaaaaaa', '张三', false), paused: true }] })
    await flushPromises()
    expect(q('[data-test="activate-aaaaaaaaaaaa"]')!.hasAttribute('disabled')).toBe(true)
    expect(q('[data-test="resume-aaaaaaaaaaaa"]')).not.toBeNull()
    wrapper.unmount()
  })
})
