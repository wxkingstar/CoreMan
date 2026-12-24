import { describe, expect, it } from 'vitest'
import type { ProviderBindingSummary, RelayOut } from '@/api/types'
import type { RuntimeNode } from '@/api/runtimeNodes'
import { availableProviders } from '@/components/home/runtimeLevels'

function binding(over: Partial<ProviderBindingSummary> = {}): ProviderBindingSummary {
  return {
    id: 'b1', provider_id: 'p1', provider_slug: 'deepseek', provider_display_name: 'DeepSeek',
    provider_active: true, protocol: 'anthropic', allowed_models: ['deepseek-chat'],
    effective_models: ['claude/ext/deepseek/deepseek-chat'], is_active: true, ...over,
  }
}

function backend(over: Partial<RelayOut> = {}): RelayOut {
  return {
    id: 'relay1', name: 'n1/claude', relay_url: '', model_provider: 'claude', supported_models_mode: 'inherit',
    supported_models: null, effective_models: ['claude/ext/deepseek/deepseek-chat'], default_model: null,
    team_id: null, team_name: null, visibility: 'all', description: null, is_active: true,
    rate_limit_5h_used_pct: null, rate_limit_5h_resets_at: null, rate_limit_7d_used_pct: null,
    rate_limit_7d_resets_at: null, rate_limit_probed_at: null, health_status: 'unknown',
    health_checked_at: null, health_detail: null, health_latency_ms: null, health_fail_count: 0,
    relay_version: null, relay_mode: null, bot_count: 0, version: 1, created_at: '', updated_at: '',
    unavailable_reason: null, provider_bindings: [binding()], ...over,
  }
}

function node(cap: Record<string, unknown>, relays: RelayOut[]): RuntimeNode {
  return {
    id: 'n1', name: 'node-1', online: true, draining: false, is_active: true,
    capabilities: { claude: { installed: true, login: 'required', ...cap } },
    backends: relays,
  } as unknown as RuntimeNode
}

describe('availableProviders', () => {
  it('counts a login_required claude runtime as available once it declares custom_provider_v1 with a valid binding', () => {
    expect(availableProviders(node({ custom_provider_v1: true }, [backend()]), Date.now())).toEqual(['claude'])
  })

  it('does not count old runtimes that did not declare custom_provider_v1', () => {
    expect(availableProviders(node({}, [backend()]), Date.now())).toEqual([])
  })

  it('does not count bindings without effective models', () => {
    const noModels = backend({ provider_bindings: [binding({ effective_models: [] })] })
    expect(availableProviders(node({ custom_provider_v1: true }, [noModels]), Date.now())).toEqual([])
  })
})
