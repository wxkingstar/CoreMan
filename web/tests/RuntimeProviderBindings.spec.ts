import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus, { ElMessage, ElMessageBox } from 'element-plus'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

vi.mock('@/api/modelProviders', () => ({
  providerBindings: {
    list: vi.fn(), create: vi.fn(), update: vi.fn(), remove: vi.fn(), setSubscriptionModels: vi.fn(),
  },
}))

import { ApiError } from '@/api/client'
import { providerBindings } from '@/api/modelProviders'
import type { ModelProviderOut, ProviderBindingOut, RelayOut } from '@/api/types'
import type { RuntimeNode } from '@/api/runtimeNodes'
import { i18n } from '@/i18n'
import RuntimeProviderBindings from '@/components/RuntimeProviderBindings.vue'

const t = i18n.global.t

function provider(over: Partial<ModelProviderOut> = {}): ModelProviderOut {
  return {
    id: 'p1',
    slug: 'gateway',
    display_name: 'Gateway',
    endpoints: {
      anthropic: 'https://gw.example/anthropic',
      openai_responses: 'https://gw.example/v1/responses',
      openai_chat: 'https://gw.example/v1/chat',
    },
    models: [
      { id: 'claude-x', display_name: 'Claude X', supports_xhigh: true, supports_max: false },
      { id: 'gpt-x', display_name: null, supports_xhigh: false, supports_max: true },
    ],
    api_key_masked: 'sk••••xx',
    has_api_key: true,
    extra_headers: {},
    has_extra_headers: false,
    is_active: true,
    version: 1,
    created_at: '',
    updated_at: '',
    ...over,
  }
}

function node(providerKey = 'claude', cap: Record<string, unknown> = {}): RuntimeNode {
  return {
    id: 'n1',
    name: 'node-1',
    capabilities: { [providerKey]: { installed: true, login: 'required', custom_provider_v1: true, ...cap } },
    backends: [],
  } as unknown as RuntimeNode
}

function backend(providerKey = 'claude', over: Partial<RelayOut> = {}): RelayOut {
  return {
    id: 'relay1',
    name: 'n1/claude',
    model_provider: providerKey,
    allow_subscription_models: true,
    provider_bindings: [],
    effective_models: [],
    assistant_pool: false,
    assistant_sandbox: false,
    ...over,
  } as RelayOut
}

function binding(over: Partial<ProviderBindingOut> = {}): ProviderBindingOut {
  return {
    id: 'b1',
    relay_server_id: 'relay1',
    provider_id: 'p1',
    provider_slug: 'gateway',
    provider_display_name: 'Gateway',
    provider_active: true,
    protocol: 'anthropic',
    allowed_models: ['claude-x'],
    effective_models: ['claude/ext/gateway/claude-x'],
    is_active: true,
    created_at: '',
    updated_at: '',
    ...over,
  }
}

function mountBindings(options: { backend?: RelayOut; node?: RuntimeNode; providers?: ModelProviderOut[] } = {}) {
  return mount(RuntimeProviderBindings, {
    props: {
      backend: options.backend ?? backend(),
      node: options.node ?? node(),
      providers: options.providers ?? [provider()],
    },
    global: { plugins: [ElementPlus, i18n] },
    attachTo: document.body,
  })
}

const q = <T extends Element = HTMLElement>(selector: string) => document.querySelector(selector) as T | null

beforeEach(() => { vi.clearAllMocks() })

afterEach(() => {
  vi.restoreAllMocks()
  document.body.innerHTML = ''
})

describe('RuntimeProviderBindings', () => {
  it.each([
    ['claude', ['anthropic'], 'anthropic'],
    ['codex', ['openai_responses', 'openai_chat'], 'openai_responses'],
    ['opencode', ['openai_chat', 'openai_responses', 'anthropic'], 'openai_chat'],
  ] as const)('filters compatible protocols for %s', async (backendKey, expected, defaultProtocol) => {
    const wrapper = mountBindings({ backend: backend(backendKey), node: node(backendKey) })
    const vm = wrapper.vm as unknown as {
      form: { provider_id: string; protocol: string; allowed_models: string[] }
      openCreate: () => void; onProviderChange: () => void
      protocolOptions: string[]; modelOptions: { id: string }[]
    }
    vm.openCreate()
    vm.form.provider_id = 'p1'
    vm.onProviderChange()
    expect(vm.protocolOptions).toEqual(expected)
    expect(vm.form.protocol).toBe(defaultProtocol)
    expect(vm.modelOptions.map(m => m.id)).toEqual(['claude-x', 'gpt-x'])
    await flushPromises()
    expect(q('[data-test="binding-provider"]')).not.toBeNull()
    wrapper.unmount()
  })

  it('rejects a provider without a compatible protocol for the agent', async () => {
    const anthropicOnly = provider({ id: 'p2', display_name: 'Anthropic Only', endpoints: { anthropic: 'https://a.example/v1' } })
    const wrapper = mountBindings({ backend: backend('codex'), node: node('codex'), providers: [anthropicOnly] })
    const vm = wrapper.vm as unknown as {
      form: { provider_id: string; protocol: string; allowed_models: string[] }
      openCreate: () => void; onProviderChange: () => void; protocolOptions: string[]
    }
    vm.openCreate()
    vm.form.provider_id = 'p2'
    vm.onProviderChange()
    await flushPromises()
    expect(vm.protocolOptions).toEqual([])
    expect(vm.form.protocol).toBe('')
    expect(document.body.textContent).toContain(t('runtimeBindings.noCompatibleProtocols', { backend: 'Codex / GPT' }))
    wrapper.unmount()
  })

  it('tells old runtimes to upgrade and disables adding bindings', async () => {
    const oldNode = node('claude', { custom_provider_v1: false })
    const wrapper = mountBindings({ node: oldNode })
    expect(wrapper.text()).toContain(t('runtimeBindings.upgradeRequired'))
    expect(wrapper.find('[data-test="bindings-upgrade"]').exists()).toBe(true)
    expect(wrapper.get('[data-test="binding-add"]').attributes('disabled')).toBeDefined()
    const vm = wrapper.vm as unknown as { canEditBindings: boolean; openCreate: () => void; dialogVisible: boolean }
    vm.openCreate()
    expect(vm.dialogVisible).toBe(false)
    wrapper.unmount()
  })

  it('marks assistant nodes and antigravity as unsupported', async () => {
    const assistantNode = mountBindings({
      backend: backend('claude', { assistant_pool: true }),
      node: node('claude', { assistant_sandbox_v1: true }),
    })
    expect(assistantNode.text()).toContain(t('runtimeBindings.assistantUnsupported'))
    expect(assistantNode.get('[data-test="binding-add"]').attributes('disabled')).toBeDefined()
    assistantNode.unmount()

    const antigravity = mountBindings({ backend: backend('antigravity'), node: node('antigravity') })
    expect(antigravity.text()).toContain(t('runtimeBindings.unsupportedBackend'))
    expect(antigravity.get('[data-test="binding-add"]').attributes('disabled')).toBeDefined()
    antigravity.unmount()
  })

  it('shows bound provider details and enable states', async () => {
    const active = binding({ id: 'b1' })
    const inactive = binding({ id: 'b2', provider_display_name: 'Paused GW', provider_slug: 'paused', allowed_models: ['claude-y'], is_active: false })
    const providerOff = binding({ id: 'b3', provider_display_name: 'Off GW', provider_slug: 'off', allowed_models: ['claude-z'], provider_active: false })
    const wrapper = mountBindings({ backend: backend('claude', { provider_bindings: [active, inactive, providerOff] }) })
    expect(wrapper.text()).toContain('Gateway')
    expect(wrapper.text()).toContain('Anthropic')
    expect(wrapper.text()).toContain('claude-x')
    expect(wrapper.text()).toContain(t('runtimeBindings.status.active'))
    expect(wrapper.text()).toContain(t('runtimeBindings.status.inactive'))
    expect(wrapper.text()).toContain(t('runtimeBindings.status.providerInactive'))
    wrapper.unmount()
  })

  it('disables providers already bound to this instance when adding another binding', async () => {
    const p1 = provider()
    const p2 = provider({ id: 'p2', slug: 'second', display_name: 'Second' })
    const wrapper = mountBindings({ backend: backend('claude', { provider_bindings: [binding()] }), providers: [p1, p2] })
    const vm = wrapper.vm as unknown as {
      openCreate: () => void; openEdit: (b: ProviderBindingOut) => void; isProviderDisabled: (id: string) => boolean
    }
    vm.openCreate()
    expect(vm.isProviderDisabled('p1')).toBe(true)
    expect(vm.isProviderDisabled('p2')).toBe(false)
    vm.openEdit(binding())
    expect(vm.isProviderDisabled('p1')).toBe(false)
    wrapper.unmount()
  })

  it('requires at least one allowed model, then creates, edits, and unbinds a provider', async () => {
    const error = vi.spyOn(ElMessage, 'error').mockImplementation(() => ({ close: () => {} }) as never)
    const wrapper = mountBindings()
    const vm = wrapper.vm as unknown as {
      dialogVisible: boolean
      bindings: ProviderBindingOut[]
      form: { id: string | null; provider_id: string; protocol: string; allowed_models: string[]; is_active: boolean }
      openCreate: () => void; onProviderChange: () => void; openEdit: (b: ProviderBindingOut) => void
      saveBinding: () => Promise<void>; removeBinding: (b: ProviderBindingOut) => Promise<void>
    }

    vm.openCreate()
    vm.form.provider_id = 'p1'
    vm.onProviderChange()
    vm.form.allowed_models = []
    await vm.saveBinding()
    expect(error).toHaveBeenCalledWith(t('runtimeBindings.allowedModelsRequired'))
    expect(providerBindings.create).not.toHaveBeenCalled()

    vm.form.allowed_models = ['claude-x']
    const created = binding()
    vi.mocked(providerBindings.create).mockResolvedValueOnce(created)
    await vm.saveBinding()
    await flushPromises()
    expect(providerBindings.create).toHaveBeenCalledWith('relay1', {
      provider_id: 'p1', protocol: 'anthropic', allowed_models: ['claude-x'], is_active: true,
    })
    expect(vm.dialogVisible).toBe(false)
    expect(wrapper.emitted('changed')).toBeTruthy()
    expect(wrapper.text()).toContain('Gateway')

    vm.openEdit(created)
    vm.form.is_active = false
    const updated = { ...created, is_active: false }
    vi.mocked(providerBindings.update).mockResolvedValueOnce(updated)
    await vm.saveBinding()
    await flushPromises()
    expect(providerBindings.update).toHaveBeenCalledWith('relay1', 'b1', {
      protocol: 'anthropic', allowed_models: ['claude-x'], is_active: false,
    })
    expect(wrapper.text()).toContain(t('runtimeBindings.status.inactive'))

    vi.spyOn(ElMessageBox, 'confirm').mockResolvedValueOnce('confirm' as never)
    vi.mocked(providerBindings.remove).mockResolvedValueOnce(null)
    await vm.removeBinding(updated)
    await flushPromises()
    expect(providerBindings.remove).toHaveBeenCalledWith('relay1', 'b1')
    expect(vm.bindings).toHaveLength(0)
    wrapper.unmount()
  })

  it('toggles whether the instance exposes subscription models and reverts on failure', async () => {
    const b = backend('claude', { allow_subscription_models: true })
    const wrapper = mountBindings({ backend: b })
    const vm = wrapper.vm as unknown as { allowSubscription: boolean; toggleSubscription: (v: boolean) => Promise<void> }
    vi.mocked(providerBindings.setSubscriptionModels).mockResolvedValueOnce({ ...b, allow_subscription_models: false } as RelayOut)
    await vm.toggleSubscription(false)
    await flushPromises()
    expect(providerBindings.setSubscriptionModels).toHaveBeenCalledWith('relay1', false)
    expect(vm.allowSubscription).toBe(false)
    expect(wrapper.emitted('changed')).toBeTruthy()
    wrapper.unmount()

    const failing = mountBindings({ backend: backend('claude', { allow_subscription_models: true }) })
    const failingVm = failing.vm as unknown as { allowSubscription: boolean; toggleSubscription: (v: boolean) => Promise<void> }
    vi.spyOn(ElMessage, 'error').mockImplementation(() => ({ close: () => {} }) as never)
    vi.mocked(providerBindings.setSubscriptionModels).mockRejectedValueOnce(new ApiError(500, 500, '保存失败'))
    await failingVm.toggleSubscription(false)
    await flushPromises()
    expect(failingVm.allowSubscription).toBe(true)
    failing.unmount()
  })
})
