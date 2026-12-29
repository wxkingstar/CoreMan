import { describe, expect, it } from 'vitest'
import type { RelayOut } from '@/api/types'
import { botKeyFromName, pickDefaultRelay } from '@/utils/botDefaults'

const relay = (id: string, provider: string, extra: Partial<RelayOut> = {}): RelayOut => ({
  id, name: id, model_provider: provider, unavailable_reason: null, runtime_online: true, effective_models: ['m'],
  health_status: 'healthy', rate_limit_5h_used_pct: 0, rate_limit_7d_used_pct: 0, assistant_pool: false, ...extra,
} as RelayOut)

describe('pickDefaultRelay', () => {
  it('prefers Antigravity, then Codex, Claude and OpenCode among healthy runtimes with quota left', () => {
    const rows = [relay('oc', 'opencode'), relay('cl', 'claude'), relay('cx', 'codex'), relay('ag', 'antigravity')]
    expect(pickDefaultRelay(rows)?.id).toBe('ag')
    expect(pickDefaultRelay(rows.filter(r => r.id !== 'ag'))?.id).toBe('cx')
    expect(pickDefaultRelay(rows.filter(r => !['ag', 'cx'].includes(r.id)))?.id).toBe('cl')
  })

  it('skips runtimes that are low on quota, unhealthy, offline or reserved for assistants', () => {
    const rows = [
      relay('ag-full', 'antigravity', { rate_limit_7d_used_pct: 90 }),
      relay('ag-down', 'antigravity', { health_status: 'down' }),
      relay('ag-off', 'antigravity', { runtime_online: false }),
      relay('ag-pool', 'antigravity', { assistant_pool: true }),
      relay('cx-busy', 'codex', { rate_limit_5h_used_pct: 50 }),
      relay('cx-idle', 'codex', { rate_limit_5h_used_pct: '10' }),
    ]
    expect(pickDefaultRelay(rows)?.id).toBe('cx-idle')
    // 都不充足时仍挑一台能用的：按类型优先级。
    expect(pickDefaultRelay([relay('cl', 'claude', { rate_limit_7d_used_pct: 95 }), rows[0]])?.id).toBe('ag-full')
    // 健康的优先于状态未知的。
    expect(pickDefaultRelay([relay('ag-unknown', 'antigravity', { health_status: 'unknown' }), relay('cl', 'claude')])?.id).toBe('cl')
    expect(pickDefaultRelay([rows[1], rows[2], rows[3]])).toBeNull()
  })

  it('never picks down or timeout runtimes even when they have a valid external provider binding', () => {
    const binding = { id: 'b1', provider_id: 'p1', provider_slug: 'deepseek', provider_display_name: 'DeepSeek', provider_active: true, protocol: 'openai_chat', allowed_models: ['deepseek-chat'], effective_models: ['claude/ext/deepseek/deepseek-chat'], is_active: true }
    const down = relay('cl-down', 'claude', { health_status: 'down', provider_bindings: [binding] })
    const timeout = relay('cl-timeout', 'claude', { health_status: 'timeout', provider_bindings: [binding] })
    expect(pickDefaultRelay([down, timeout])).toBeNull()
    const authFail = relay('cl-auth-fail', 'claude', { health_status: 'auth_fail', provider_bindings: [binding] })
    expect(pickDefaultRelay([down, authFail])?.id).toBe('cl-auth-fail')
  })
})

describe('botKeyFromName', () => {
  it('turns the name into a pinyin identifier the backend accepts', async () => {
    expect(await botKeyFromName('大熊铁蛋')).toBe('daxiongtiedan')
    expect(await botKeyFromName('AI 助手')).toBe('ai-zhushou')
    expect(await botKeyFromName('绿萝')).toBe('lvluo')
    expect(await botKeyFromName('Sales_Bot!')).toBe('sales_bot')
    expect(await botKeyFromName('王')).toBe('wang')
    expect(await botKeyFromName('A')).toBe('bot-a')
    expect(await botKeyFromName('  ')).toBe('')
    expect((await botKeyFromName('客'.repeat(30))).length).toBeLessThanOrEqual(50)
    expect(await botKeyFromName('🎉')).toMatch(/^bot-[a-z0-9]+$/)
  })
})
