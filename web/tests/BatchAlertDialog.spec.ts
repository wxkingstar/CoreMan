import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { beforeEach, describe, expect, it, vi } from 'vitest'

vi.mock('@/api/infrastructure', () => ({ batchAlert: { get: vi.fn(), save: vi.fn(), test: vi.fn() } }))

import { batchAlert, type BatchAlertOut } from '@/api/infrastructure'
import BatchAlertDialog from '@/components/BatchAlertDialog.vue'
import { i18n } from '@/i18n'

const saved: BatchAlertOut = {
  version: 3, enabled: true, threshold: 1000, timezone: 'Asia/Shanghai', url_host: 'hooks.example.com',
  header_names: ['X-API-Key'], template: '{"text":"{{count}}"}', variables: ['count', 'url'],
}
const t = i18n.global.t
async function open(data: BatchAlertOut) {
  vi.mocked(batchAlert.get).mockResolvedValue(data)
  const wrapper = mount(BatchAlertDialog, { props: { modelValue: true }, global: { plugins: [ElementPlus, i18n], stubs: { teleport: true } } })
  await flushPromises()
  return wrapper
}

describe('BatchAlertDialog', () => {
  beforeEach(() => { vi.clearAllMocks() })

  it('keeps the saved address and header values unless they are filled in again', async () => {
    const wrapper = await open(saved)
    expect(wrapper.get('[data-test="alert-url"]').attributes('placeholder')).toContain('hooks.example.com')
    expect(wrapper.text()).toContain('{{count}}')
    vi.mocked(batchAlert.save).mockResolvedValue({ ...saved, version: 4 })
    await wrapper.get('[data-test="alert-save"]').trigger('click')
    await flushPromises()
    expect(batchAlert.save).toHaveBeenCalledWith({
      enabled: true, threshold: 1000, timezone: 'Asia/Shanghai', template: saved.template, headers: [{ name: 'X-API-Key' }],
    }, 3)
    expect(wrapper.emitted('update:modelValue')).toEqual([[false]])
    wrapper.unmount()
  })

  it('sends a test with what is in the form and shows the answer', async () => {
    const wrapper = await open({ ...saved, version: 0, enabled: false, url_host: '', header_names: [] })
    await wrapper.get('[data-test="alert-test"]').trigger('click')
    expect(batchAlert.test).not.toHaveBeenCalled()
    await wrapper.get('[data-test="alert-url"]').setValue('https://hooks.example.com/x')
    await wrapper.get('[data-test="alert-header-add"]').trigger('click')
    await wrapper.get('[data-test="alert-header-name-0"]').setValue('X-API-Key')
    await wrapper.get('[data-test="alert-test"]').trigger('click')
    expect(batchAlert.test).not.toHaveBeenCalled()
    await wrapper.get('[data-test="alert-header-value-0"]').setValue('demo')
    vi.mocked(batchAlert.test).mockResolvedValue({ ok: false, reason: 'HTTP 400', response: 'unknown field' })
    await wrapper.get('[data-test="alert-test"]').trigger('click')
    await flushPromises()
    expect(vi.mocked(batchAlert.test).mock.calls[0][0]).toMatchObject({ url: 'https://hooks.example.com/x', headers: [{ name: 'X-API-Key', value: 'demo' }] })
    const result = wrapper.get('[data-test="alert-result"]').text()
    expect(result).toContain(t('batchAlert.testFailed', { reason: 'HTTP 400' }))
    expect(result).toContain('unknown field')
    expect(batchAlert.save).not.toHaveBeenCalled()
    wrapper.unmount()
  })
})
