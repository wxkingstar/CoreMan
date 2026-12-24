import type { Backend, ProviderBindingSummary, ProviderProtocol } from '@/api/types'

/**
 * 按模型名前缀判断后端：`codex/`、`opencode/`、`antigravity/` 开头各走自己的后端，其余走 claude。
 * 与后端 `coreman/core/relay/models.py::backend_of` 同一条规则，改动要同步。
 */
export function backendOf(model: string): Backend {
  if (model.startsWith('codex/')) return 'codex'
  if (model.startsWith('opencode/')) return 'opencode'
  if (model.startsWith('antigravity/')) return 'antigravity'
  return 'claude'
}

/** 节点上的 AI 后端，按页面上的展示顺序。 */
export const BACKENDS: readonly Backend[] = ['claude', 'antigravity', 'codex', 'opencode']

const PROVIDER_LABELS: Record<string, string> = { claude: 'Claude Code', antigravity: 'Antigravity', codex: 'Codex / GPT', opencode: 'OpenCode' }
const PROVIDER_ICONS: Record<string, string> = { claude: 'claude', antigravity: 'antigravity', codex: 'openai', opencode: 'opencode' }

/** 后端的展示名；未知的原样显示。 */
export function providerLabel(provider: string): string {
  return PROVIDER_LABELS[provider] ?? provider
}

/** 后端图标（public/providers/ 下）。 */
export function providerIcon(provider: string): string {
  return `/providers/${PROVIDER_ICONS[provider] ?? 'openai'}.svg`
}

/** 各 Agent 实例支持的外部供应商协议；与后端 `BACKEND_PROTOCOLS`（含默认顺序）保持一致。 */
export const BACKEND_PROTOCOLS: Record<string, readonly ProviderProtocol[]> = {
  claude: ['anthropic'],
  codex: ['openai_responses', 'openai_chat'],
  opencode: ['openai_chat', 'openai_responses', 'anthropic'],
}

/** 供应商在该 Agent 上可用的协议（已配置地址且该 Agent 支持）。 */
export function compatibleProtocols(backend: string, endpoints: Partial<Record<string, string>> | null | undefined): ProviderProtocol[] {
  return (BACKEND_PROTOCOLS[backend] ?? []).filter(protocol => !!endpoints?.[protocol])
}

/** 实例是否有有效的外部供应商绑定（绑定与供应商都启用）。 */
export function hasValidProviderBinding(row: { provider_bindings?: ProviderBindingSummary[] } | null | undefined): boolean {
  return !!row?.provider_bindings?.some(binding =>
    binding.is_active && binding.provider_active && (binding.effective_models?.length ?? 0) > 0,
  )
}

/** 实例是否被后端标记为不可用；有有效外部绑定的纯外部 API 节点不因未登录订阅而被挡下。 */
export function relayUnavailable(row: { unavailable_reason?: string | null; provider_bindings?: ProviderBindingSummary[] }): boolean {
  if (row.unavailable_reason == null) return false
  return !(row.unavailable_reason === 'login_required' && hasValidProviderBinding(row))
}

/**
 * 用不了的实例不出现在可选列表里，免得干扰选择：未启用、未安装、未登录、状态未知、主目录修改未生效、节点离线、
 * 登录失效（本地凭据还在但推理检查被拒）。员工当前所在的那台照常列出。
 * 比后端 `coreman/core/relay/labels.py::signed_in`（只排除没装、没登录）更严，两边各管各的列表。
 */
export function selectableRelays<T extends { id: string; unavailable_reason?: string | null; runtime_online?: boolean; health_status?: string; provider_bindings?: ProviderBindingSummary[] }>(rows: T[], currentId?: string | null): T[] {
  return rows.filter(r => r.id === currentId || (
    !relayUnavailable(r)
    && r.runtime_online !== false
    && (r.health_status !== 'auth_fail' || hasValidProviderBinding(r))
  ))
}
