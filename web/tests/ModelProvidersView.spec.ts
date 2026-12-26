import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus, { ElMessage, ElMessageBox } from 'element-plus'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

vi.mock('@/api/modelProviders', () => ({
  modelProviders: {
    list: vi.fn(),
    get: vi.fn(),
    create: vi.fn(),
    update: vi.fn(),
    remove: vi.fn(),
    test: vi.fn(),
  },
  providerBindings: {
    list: vi.fn(), create: vi.fn(), update: vi.fn(), remove: vi.fn(), setSubscriptionModels: vi.fn(),
  },
}))

vi.mock('@/api/admin', () => ({
  relays: { list: vi.fn() },
}))

import { ApiError } from '@/api/client'
import { modelProviders } from '@/api/modelProviders'
import { relays } from '@/api/admin'
import type { ModelProviderOut } from '@/api/types'
import { i18n } from '@/i18n'
import ModelProvidersView from '@/views/ModelProvidersView.vue'
import EnvVarsEditor from '@/components/EnvVarsEditor.vue'
import { VERSION_CONFLICT_CODE } from '@/utils/errors'

const t = i18n.global.t

function provider(over: Partial<ModelProviderOut> = {}): ModelProviderOut {
  return {
    id: 'p1',
    slug: 'deepseek',
    display_name: 'DeepSeek',
    endpoints: { openai_chat: 'https://api.deepseek.com/v1' },
    models: [{ id: 'deepseek-chat', display_name: 'DeepSeek Chat', supports_xhigh: false, supports_max: false }],
    api_key_masked: 'sk••••xx',
    has_api_key: true,
    extra_headers: {},
    has_extra_headers: false,
    is_active: true,
    version: 3,
    created_at: '2026-12-24T01:00:00Z',
    updated_at: '2026-12-24T02:00:00Z',
    ...over,
  }
}

function page(items: unknown[]) {
  return { items, total: items.length, page: 1, per_page: 200 }
}

async function mountView() {
  const wrapper = mount(ModelProvidersView, { global: { plugins: [ElementPlus, i18n] }, attachTo: document.body })
  await flushPromises()
  return wrapper
}

const q = <T extends Element = HTMLElement>(selector: string) => document.querySelector(selector) as T | null
const input = (test: string) => q<HTMLInputElement>(`input[data-test="${test}"], [data-test="${test}"] input`)!

beforeEach(() => {
  vi.clearAllMocks()
  vi.mocked(relays.list).mockResolvedValue(page([]) as never)
})

afterEach(() => {
  vi.restoreAllMocks()
  document.body.innerHTML = ''
})

describe('ModelProvidersView', () => {
  it('lists providers and keeps a bound slug read-only while sending versioned edits without a blank key', async () => {
    const p1 = provider({ extra_headers: { 'X-Tenant': 'te••••nt' } })
    const p2 = provider({ id: 'p2', slug: 'anthropic-gw', display_name: 'Anthropic GW', endpoints: { anthropic: 'https://gw.example/anthropic' }, models: [], api_key_masked: 'sk••••bb' })
    vi.mocked(modelProviders.list).mockResolvedValue([p1, p2])
    vi.mocked(relays.list).mockResolvedValue(page([
      { id: 'r1', provider_bindings: [{ id: 'b1', provider_id: 'p1', provider_slug: 'deepseek', provider_display_name: 'DeepSeek', provider_active: true, protocol: 'openai_chat', allowed_models: ['deepseek-chat'], effective_models: [], is_active: true }] },
    ]) as never)

    const wrapper = await mountView()
    expect(wrapper.text()).toContain('deepseek')
    expect(wrapper.text()).toContain('DeepSeek')
    expect(wrapper.text()).toContain(t('modelProviders.protocols.openai_chat'))
    expect(wrapper.text()).toContain(t('modelProviders.modelsCount', { n: 1 }))
    expect(wrapper.text()).toContain(t('common.enabled'))
    expect(wrapper.text()).toContain('sk••••xx')

    // 有绑定的供应商不能改 slug；另一家未绑定，仍可修改。
    const editButtons = wrapper.findAll('[data-test="edit-provider"]')
    await editButtons[0].trigger('click')
    await flushPromises()
    expect(input('provider-slug').disabled).toBe(true)
    expect(document.body.textContent).toContain(t('modelProviders.form.slugBoundHint'))
    expect(input('provider-api-key').value).toBe('')
    expect(input('provider-api-key').placeholder).toContain('sk••••xx')

    const vm = wrapper.vm as unknown as {
      form: { display_name: string }; dialogVisible: boolean; submitForm: () => Promise<void>
    }
    vm.form.display_name = 'DeepSeek GW'
    vi.mocked(modelProviders.update).mockResolvedValue({ ...p1, display_name: 'DeepSeek GW', version: 4 })
    await vm.submitForm()
    await flushPromises()
    expect(modelProviders.update).toHaveBeenCalledWith('p1', expect.objectContaining({
      slug: 'deepseek', display_name: 'DeepSeek GW', version: 3,
      endpoints: { openai_chat: 'https://api.deepseek.com/v1' },
      extra_headers: { 'X-Tenant': 'te••••nt' },
    }))
    const sent = vi.mocked(modelProviders.update).mock.calls[0][1]
    expect('api_key' in sent).toBe(false)

    await wrapper.findAll('[data-test="edit-provider"]')[1].trigger('click')
    await flushPromises()
    expect(input('provider-slug').disabled).toBe(false)
    wrapper.unmount()
  })

  it('requires at least one endpoint and creates a provider with model capabilities', async () => {
    vi.mocked(modelProviders.list).mockResolvedValue([])
    const error = vi.spyOn(ElMessage, 'error').mockImplementation(() => ({ close: () => {} }) as never)
    const wrapper = await mountView()
    const vm = wrapper.vm as unknown as {
      form: { slug: string; display_name: string; endpoints: Record<string, string>; api_key: string; extra_headers: Record<string, string>; models: { id: string; display_name: string; supports_xhigh: boolean; supports_max: boolean }[] }; dialogVisible: boolean
      openCreate: () => void; addModel: () => void; submitForm: () => Promise<void>
    }
    vm.openCreate()
    await flushPromises()
    vm.form.slug = 'newapi'
    vm.form.display_name = 'New API'
    vm.form.api_key = 'sk-new'
    const editor = wrapper.findComponent(EnvVarsEditor)
    expect(editor.exists()).toBe(true)
    editor.vm.$emit('invalid', '请求头格式不正确')
    expect(error).toHaveBeenCalledWith('请求头格式不正确')
    await vm.submitForm()
    expect(modelProviders.create).not.toHaveBeenCalled()
    expect(error).toHaveBeenCalledWith(t('modelProviders.form.endpointsRequired'))

    vm.form.endpoints.openai_chat = 'https://gw.example/v1'
    vm.addModel()
    vm.form.models[0].id = 'glm-4.6'
    vm.form.models[0].display_name = 'GLM 4.6'
    vm.form.models[0].supports_xhigh = true
    vi.mocked(modelProviders.create).mockResolvedValue(provider({ id: 'p3', slug: 'newapi' }))
    vi.mocked(modelProviders.list).mockResolvedValue([provider({ id: 'p3', slug: 'newapi' })])
    await vm.submitForm()
    await flushPromises()
    expect(modelProviders.create).toHaveBeenCalledWith({
      slug: 'newapi', display_name: 'New API', endpoints: { openai_chat: 'https://gw.example/v1' },
      api_key: 'sk-new', extra_headers: {},
      models: [{ id: 'glm-4.6', display_name: 'GLM 4.6', supports_xhigh: true, supports_max: false }],
      is_active: true,
    })
    expect(vm.dialogVisible).toBe(false)
    wrapper.unmount()
  })

  it('warns and reloads on a version conflict but keeps the form for other 409 errors', async () => {
    const p1 = provider()
    vi.mocked(modelProviders.list).mockResolvedValue([p1])
    const error = vi.spyOn(ElMessage, 'error').mockImplementation(() => ({ close: () => {} }) as never)
    const warning = vi.spyOn(ElMessage, 'warning').mockImplementation(() => ({ close: () => {} }) as never)
    const wrapper = await mountView()
    const vm = wrapper.vm as unknown as { dialogVisible: boolean; openEdit: (row: ModelProviderOut) => void; submitForm: () => Promise<void> }

    vm.openEdit(p1)
    vi.mocked(modelProviders.update).mockRejectedValueOnce(new ApiError(409, 409, '供应商 slug「deepseek」已存在'))
    await vm.submitForm()
    await flushPromises()
    expect(error).toHaveBeenCalledWith('供应商 slug「deepseek」已存在')
    expect(vm.dialogVisible).toBe(true)

    vi.mocked(modelProviders.update).mockRejectedValueOnce(new ApiError(409, VERSION_CONFLICT_CODE, '记录已被他人修改，请刷新后重试'))
    const callsBefore = vi.mocked(modelProviders.list).mock.calls.length
    await vm.submitForm()
    await flushPromises()
    expect(warning).toHaveBeenCalledWith(t('common.conflict'))
    expect(vm.dialogVisible).toBe(false)
    expect(vi.mocked(modelProviders.list).mock.calls.length).toBeGreaterThan(callsBefore)
    wrapper.unmount()
  })

  it('tests connectivity with the chosen protocol and model and shows latency, status and errors', async () => {
    const p1 = provider()
    vi.mocked(modelProviders.list).mockResolvedValue([p1])
    vi.mocked(modelProviders.test)
      .mockResolvedValueOnce({ ok: true, protocol: 'openai_chat', model_id: 'deepseek-chat', status_code: 200, latency_ms: 123, message: '连通性测试成功' })
      .mockResolvedValueOnce({ ok: false, protocol: 'openai_chat', model_id: 'deepseek-chat', status_code: 401, latency_ms: 45, message: 'HTTP 401: unauthorized' })
    const wrapper = await mountView()
    const vm = wrapper.vm as unknown as { runTest: () => Promise<void>; testVisible: boolean }

    await wrapper.findAll('[data-test="test-provider"]')[0].trigger('click')
    await flushPromises()
    expect(vm.testVisible).toBe(true)
    expect(document.body.textContent).toContain(t('modelProviders.testDialog.title', { name: 'DeepSeek' }))
    expect(q('[data-test="test-protocol"]')).not.toBeNull()
    expect(q('[data-test="test-model"]')).not.toBeNull()

    await vm.runTest()
    await flushPromises()
    expect(modelProviders.test).toHaveBeenCalledWith('p1', { protocol: 'openai_chat', model_id: 'deepseek-chat' })
    const result = q('[data-test="test-result"]')!
    expect(result.getAttribute('data-ok')).toBe('true')
    expect(result.textContent).toContain('123 ms')
    expect(result.textContent).toContain('200')
    expect(result.textContent).toContain('连通性测试成功')

    await vm.runTest()
    await flushPromises()
    const failed = q('[data-test="test-result"]')!
    expect(failed.getAttribute('data-ok')).toBe('false')
    expect(failed.textContent).toContain('401')
    expect(failed.textContent).toContain('HTTP 401: unauthorized')
    wrapper.unmount()
  })

  it('confirms deletion and surfaces the 409 message when the provider is still bound', async () => {
    const p1 = provider()
    vi.mocked(modelProviders.list).mockResolvedValue([p1])
    const confirm = vi.spyOn(ElMessageBox, 'confirm').mockRejectedValueOnce('cancel')
    const error = vi.spyOn(ElMessage, 'error').mockImplementation(() => ({ close: () => {} }) as never)
    const wrapper = await mountView()

    await wrapper.findAll('[data-test="delete-provider"]')[0].trigger('click')
    await flushPromises()
    expect(confirm).toHaveBeenCalled()
    expect(String(confirm.mock.calls[0][0])).toContain('DeepSeek')
    expect(modelProviders.remove).not.toHaveBeenCalled()

    confirm.mockResolvedValueOnce('confirm' as never)
    vi.mocked(modelProviders.remove).mockResolvedValueOnce(null)
    await wrapper.findAll('[data-test="delete-provider"]')[0].trigger('click')
    await flushPromises()
    expect(modelProviders.remove).toHaveBeenCalledWith('p1')

    confirm.mockResolvedValueOnce('confirm' as never)
    vi.mocked(modelProviders.remove).mockRejectedValueOnce(new ApiError(409, 409, '仍有运行时实例绑定该供应商，请先解除绑定'))
    await wrapper.findAll('[data-test="delete-provider"]')[0].trigger('click')
    await flushPromises()
    expect(error).toHaveBeenCalledWith('仍有运行时实例绑定该供应商，请先解除绑定')
    wrapper.unmount()
  })

  it('requires re-entering api_key and custom headers when an endpoint changes', async () => {
    const p1 = provider({ extra_headers: { 'X-Tenant': 'te••••nt' } })
    vi.mocked(modelProviders.list).mockResolvedValue([p1])
    const error = vi.spyOn(ElMessage, 'error').mockImplementation(() => ({ close: () => {} }) as never)
    const wrapper = await mountView()

    await wrapper.findAll('[data-test="edit-provider"]')[0].trigger('click')
    await flushPromises()
    const vm = wrapper.vm as unknown as {
      form: { endpoints: Record<string, string>; api_key: string; extra_headers: Record<string, string> }
      dialogVisible: boolean
      submitForm: () => Promise<void>
    }
    vm.form.endpoints.openai_chat = 'https://new.deepseek.com/v1'
    await flushPromises()
    expect(q('[data-test="endpoint-change-warning"]')).not.toBeNull()

    // Missing api_key is rejected before calling the API.
    await vm.submitForm()
    expect(error).toHaveBeenCalledWith(t('modelProviders.form.apiKeyRequiredOnEndpointChange'))
    expect(modelProviders.update).not.toHaveBeenCalled()

    // Masked old headers cannot be reused for the new address.
    vm.form.api_key = 'sk-new-key-123456'
    await vm.submitForm()
    expect(error).toHaveBeenCalledWith(t('modelProviders.form.extraHeadersReenter'))
    expect(modelProviders.update).not.toHaveBeenCalled()

    // Re-entered key and headers succeed.
    vm.form.extra_headers = { 'X-Tenant': 'tenant-new' }
    vi.mocked(modelProviders.update).mockResolvedValue({ ...p1, version: 4 })
    await vm.submitForm()
    await flushPromises()
    expect(modelProviders.update).toHaveBeenCalledWith('p1', expect.objectContaining({
      endpoints: { openai_chat: 'https://new.deepseek.com/v1' },
      api_key: 'sk-new-key-123456',
      extra_headers: { 'X-Tenant': 'tenant-new' },
    }))
    expect(vm.dialogVisible).toBe(false)
    wrapper.unmount()
  })
})
