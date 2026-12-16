import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus, { ElMessage, ElMessageBox } from 'element-plus'
import { beforeEach, describe, expect, it, vi } from 'vitest'

vi.mock('@/api/assistantsAdmin', () => ({ assistantsAdmin: { list: vi.fn(), impact: vi.fn(), deprovision: vi.fn(), enableManaged: vi.fn(), extensions: vi.fn() } }))

import { assistantsAdmin, type AssistantRow } from '@/api/assistantsAdmin'
import { i18n } from '@/i18n'
import { MENU } from '@/layouts/AdminLayout.vue'
import { formatDateTime } from '@/utils/format'
import { router } from '@/router'
import AssistantsView from '@/views/AssistantsView.vue'

const t = i18n.global.t
const row = (over: Partial<AssistantRow>): AssistantRow => ({
  bot_id: 'b1', state: 'active', enabled: true, created_at: '2026-11-10T00:00:00Z',
  managed_extensions: false, extensions_supported: true,
  owner: { id: 'u1', login_name: 'zhangsan', display_name: '张三' },
  relay: { id: 'r1', name: 'n1/claude' }, node: { id: 'n1', name: 'pool-1', online: true },
  lifecycle: null, on_shift: true,
  cold_start: { state: 'in_progress', step: 'focus', outcome: null, started_at: '2026-11-13T01:00:00Z', done_at: null },
  directories_pending_removal: 0,
  watch: { state: 'backoff', last_ok_at: '2026-11-13T02:00:00Z', last_error: 'rate_limited' },
  turns: { today: 12, budget: 200 }, inbox_pending: 4, jobs_active: 2, last_non_owner_access_at: null, ...over,
})
const render = () => mount(AssistantsView, { global: { plugins: [ElementPlus, i18n] } })

beforeEach(() => {
  vi.restoreAllMocks()
  vi.mocked(assistantsAdmin.list).mockReset().mockResolvedValue({
    items: [
      row({}),
      row({ bot_id: 'b2', state: 'deprovisioned', enabled: false, owner: { id: 'u2', login_name: null, display_name: '李四' }, node: null, relay: null, watch: null, turns: null, on_shift: false, cold_start: null }),
    ],
  })
  vi.mocked(assistantsAdmin.deprovision).mockReset().mockResolvedValue({ bot_id: 'b1', state: 'deprovisioning' })
  vi.mocked(assistantsAdmin.impact).mockReset().mockResolvedValue({ direct: ['stock'] })
  vi.mocked(assistantsAdmin.enableManaged).mockReset().mockResolvedValue({ enabled: true })
  vi.spyOn(ElMessage, 'success').mockReturnValue({ close: () => {} })
})

describe('personal assistants (admin)', () => {
  it('shows only the time of the last access by someone other than the owner', async () => {
    vi.mocked(assistantsAdmin.list).mockResolvedValue({
      items: [row({ last_non_owner_access_at: '2026-11-12T08:00:00Z' }), row({ bot_id: 'b2' })],
    })
    const wrapper = render(); await flushPromises()
    expect(wrapper.text()).toContain(t('assistant.admin.lastAccess'))
    expect(wrapper.get('[data-test="last-access-b1"]').text()).toBe(formatDateTime('2026-11-12T08:00:00Z'))
    expect(wrapper.get('[data-test="last-access-b2"]').text()).toBe(t('assistant.admin.none'))
    wrapper.unmount()
  })

  it('is open to the AI committee and platform administrators', () => {
    expect(MENU.find((item) => item.key === 'assistants')).toMatchObject({ path: '/assistants', roles: ['ai_committee', 'platform_admin'] })
    const route = router.resolve({ name: 'assistants' })
    expect(route.path).toBe('/assistants')
    expect(route.meta.roles).toEqual(['ai_committee', 'platform_admin'])
  })

  it('shows who, where, health and counters, and says it is metadata only', async () => {
    const wrapper = render(); await flushPromises()
    const text = wrapper.text()
    expect(text).toContain(t('assistant.admin.intro'))
    for (const expected of ['张三 (zhangsan)', '李四', 'pool-1', '12 / 200', 'rate_limited', 'focus']) expect(text).toContain(expected)
    expect(text).toContain(t('assistant.overview.states.active'))
    expect(text).toContain(t('assistant.overview.states.deprovisioned'))
    expect(text).toContain(t('assistant.overview.coldStartStates.in_progress'))
    expect(text).toContain(t('assistant.overview.watchStates.backoff'))
    wrapper.unmount()
  })

  it('says so when nobody has an assistant', async () => {
    vi.mocked(assistantsAdmin.list).mockResolvedValue({ items: [] })
    const wrapper = render(); await flushPromises()
    expect(wrapper.text()).toContain(t('assistant.admin.empty'))
    wrapper.unmount()
  })

  it('requires explicit confirmation and never offers a way back to direct token access', async () => {
    const confirm = vi.spyOn(ElMessageBox, 'confirm').mockRejectedValueOnce('cancel').mockResolvedValue('confirm' as never)
    const wrapper = render(); await flushPromises()
    const button = wrapper.get('[data-test="managed-b1"]')
    await button.trigger('click'); await flushPromises()
    expect(confirm.mock.calls[0][0]).toContain('stock')
    expect(confirm.mock.calls[0][0]).toContain(t('assistant.admin.enableManaged', { name: '张三 (zhangsan)' }))
    expect(assistantsAdmin.enableManaged).not.toHaveBeenCalled()
    await button.trigger('click'); await flushPromises()
    expect(assistantsAdmin.enableManaged).toHaveBeenCalledWith('b1')
    expect(wrapper.find('[data-test="managed-b1"]').exists()).toBe(false)
    expect(wrapper.text()).toContain(t('assistant.admin.enabled'))
    wrapper.unmount()
  })

  it('disables opt-in on unsupported, disabled or inactive assistants', async () => {
    vi.mocked(assistantsAdmin.list).mockResolvedValue({ items: [
      row({ extensions_supported: false }), row({ bot_id: 'b2', state: 'provisioning' }), row({ bot_id: 'b3', enabled: false }),
    ] })
    const wrapper = render(); await flushPromises()
    for (const id of ['b1', 'b2', 'b3']) expect(wrapper.get(`[data-test="managed-${id}"]`).attributes('disabled')).toBeDefined()
    expect(wrapper.text()).toContain(t('assistant.admin.unsupported'))
    wrapper.unmount()
  })

  it('opens global release management even before any assistant is provisioned', async () => {
    vi.mocked(assistantsAdmin.list).mockResolvedValue({ items: [] })
    vi.mocked(assistantsAdmin.extensions).mockResolvedValue({ targets: [] })
    const wrapper = render(); await flushPromises()
    await wrapper.get('[data-test="extensions"]').trigger('click'); await flushPromises()
    expect(assistantsAdmin.extensions).toHaveBeenCalled()
    wrapper.unmount()
  })

  it('shuts an assistant down only after the owner login name is typed', async () => {
    const prompt = vi.spyOn(ElMessageBox, 'prompt').mockResolvedValue({ value: 'zhangsan', action: 'confirm' } as never)
    const wrapper = render(); await flushPromises()
    expect(wrapper.find('[data-test="deprovision-b2"]').exists()).toBe(false)
    await wrapper.get('[data-test="deprovision-b1"]').trigger('click'); await flushPromises()
    expect(prompt.mock.calls[0][0]).toBe(t('assistant.admin.deprovisionPrompt', { name: 'zhangsan' }))
    const options = prompt.mock.calls[0][2] as { inputValidator: (value: string) => boolean | string }
    expect(options.inputValidator('zhangsan')).toBe(true)
    expect(options.inputValidator('张三')).toBe(t('assistant.admin.deprovisionMismatch'))
    expect(assistantsAdmin.deprovision).toHaveBeenCalledWith('b1')
    expect(assistantsAdmin.list).toHaveBeenCalledTimes(2)
    wrapper.unmount()
  })

  it('does nothing when the confirmation is dismissed', async () => {
    vi.spyOn(ElMessageBox, 'prompt').mockRejectedValue('cancel')
    const wrapper = render(); await flushPromises()
    await wrapper.get('[data-test="deprovision-b1"]').trigger('click'); await flushPromises()
    expect(assistantsAdmin.deprovision).not.toHaveBeenCalled()
    wrapper.unmount()
  })
})
