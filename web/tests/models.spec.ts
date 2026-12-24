import { describe, expect, it } from 'vitest'
import type { ProviderBindingSummary, RelayOut } from '@/api/types'
import { compatibleProtocols, hasValidProviderBinding, relayUnavailable, selectableRelays } from '@/utils/models'

function binding(over: Partial<ProviderBindingSummary> = {}): ProviderBindingSummary {
  return {
    id: 'b1', provider_id: 'p1', provider_slug: 'deepseek', provider_display_name: 'DeepSeek',
    provider_active: true, protocol: 'openai_chat', allowed_models: ['deepseek-chat'],
    effective_models: ['claude/ext/deepseek/deepseek-chat'], is_active: true, ...over,
  }
}

function relay(over: Partial<RelayOut> = {}): RelayOut {
  return {
    id: 'r1', name: 'r1', relay_url: '', model_provider: 'claude', supported_models_mode: 'inherit',
    supported_models: null, effective_models: [], default_model: null, team_id: null, team_name: null,
    visibility: 'all', description: null, is_active: true, rate_limit_5h_used_pct: null,
    rate_limit_5h_resets_at: null, rate_limit_7d_used_pct: null, rate_limit_7d_resets_at: null,
    rate_limit_probed_at: null, health_status: 'unknown', health_checked_at: null, health_detail: null,
    health_latency_ms: null, health_fail_count: 0, relay_version: null, relay_mode: null,
    bot_count: 0, version: 1, created_at: '', updated_at: '',
    unavailable_reason: null, provider_bindings: [], ...over,
  }
}

describe('external provider model helpers', () => {
  it('only treats bindings whose provider and binding are both active as valid', () => {
    expect(hasValidProviderBinding(relay())).toBe(false)
    expect(hasValidProviderBinding(relay({ provider_bindings: [binding()] }))).toBe(true)
    expect(hasValidProviderBinding(relay({ provider_bindings: [binding({ is_active: false })] }))).toBe(false)
    expect(hasValidProviderBinding(relay({ provider_bindings: [binding({ provider_active: false })] }))).toBe(false)
    expect(hasValidProviderBinding(relay({ provider_bindings: [binding({ effective_models: [] })] }))).toBe(false)
  })

  it('does not block a login_required runtime that still has a valid external binding', () => {
    const bound = relay({ unavailable_reason: 'login_required', provider_bindings: [binding()] })
    expect(relayUnavailable(bound)).toBe(false)
    expect(relayUnavailable(relay({ unavailable_reason: 'login_required' }))).toBe(true)
    expect(relayUnavailable(relay({ unavailable_reason: null }))).toBe(false)
    expect(relayUnavailable(relay({ unavailable_reason: 'disabled', provider_bindings: [binding()] }))).toBe(true)
  })

  it('keeps pure external API runtimes selectable and excludes unusable ones', () => {
    const rows = [
      relay({ id: 'external-login-required', unavailable_reason: 'login_required', provider_bindings: [binding()] }),
      relay({ id: 'external-auth-fail', health_status: 'auth_fail', provider_bindings: [binding()] }),
      relay({ id: 'login-required', unavailable_reason: 'login_required' }),
      relay({ id: 'auth-fail', health_status: 'auth_fail' }),
      relay({ id: 'disabled-external', unavailable_reason: 'disabled', provider_bindings: [binding()] }),
      relay({ id: 'offline', runtime_online: false, provider_bindings: [binding()] }),
      relay({ id: 'healthy' }),
    ]
    expect(selectableRelays(rows).map(row => row.id)).toEqual(['external-login-required', 'external-auth-fail', 'healthy'])
    expect(selectableRelays(rows, 'disabled-external').map(row => row.id)).toContain('disabled-external')
  })

  it('filters protocols by agent in backend order and by configured endpoints', () => {
    const endpoints = { anthropic: 'a', openai_responses: 'r', openai_chat: 'c' }
    expect(compatibleProtocols('claude', endpoints)).toEqual(['anthropic'])
    expect(compatibleProtocols('codex', endpoints)).toEqual(['openai_responses', 'openai_chat'])
    expect(compatibleProtocols('opencode', endpoints)).toEqual(['openai_chat', 'openai_responses', 'anthropic'])
    expect(compatibleProtocols('codex', { anthropic: 'a' })).toEqual([])
    expect(compatibleProtocols('antigravity', endpoints)).toEqual([])
  })
})
