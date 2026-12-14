import type { Backend } from '@/api/types'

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

/**
 * 用不了的实例不出现在可选列表里，免得干扰选择：未启用、未安装、未登录、状态未知、主目录修改未生效、节点离线、
 * 登录失效（本地凭据还在但推理检查被拒）。员工当前所在的那台照常列出。
 * 比后端 `coreman/core/relay/labels.py::signed_in`（只排除没装、没登录）更严，两边各管各的列表。
 */
export function selectableRelays<T extends { id: string; unavailable_reason?: string | null; runtime_online?: boolean; health_status?: string }>(rows: T[], currentId?: string | null): T[] {
  return rows.filter(r => r.id === currentId || (r.unavailable_reason === null && r.runtime_online !== false && r.health_status !== 'auth_fail'))
}
