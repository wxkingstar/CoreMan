import type { RuntimeNode, SeatState } from '@/api/runtimeNodes'
import type { RelayOut } from '@/api/types'
import { modelHealth, quotaWindows } from '@/utils/runtimeTelemetry'
import { BACKENDS, hasValidProviderBinding, selectableRelays } from '@/utils/models'
import { seatFeedback, waitingForAccount, type SeatNotice } from '@/stores/seatFeedback'

export const ACCOUNT_TYPES = [
  { provider: 'claude', name: 'Claude' },
  { provider: 'codex', name: 'GPT' },
  { provider: 'antigravity', name: 'Antigravity' },
  { provider: 'opencode', name: 'OpenCode' },
] as const

type AccountLevel = 'exhausted' | 'tight' | 'unknown' | 'ok'
const ORDER: Record<AccountLevel, number> = { exhausted: 0, tight: 1, unknown: 2, ok: 3 }

export interface AccountRow {
  key: string; provider: string; name: string
  windows: ReturnType<typeof quotaWindows>
  peak: number | null; level: AccountLevel; observedAt: number
  pending?: 'pendingLogin' | 'pendingReport' | 'waitingAccount'
  noQuota?: boolean
}

/** 同一类型的账号跨节点共享额度。OpenCode 只报服务商名，和读不到账号的长期令牌一样按席位区分。 */
function accountRow(node: RuntimeNode, backend: RelayOut, seat: SeatState, now: number): AccountRow {
  const provider = backend.model_provider
  const account = seat.account?.trim() || ''
  const separate = provider === 'opencode' || !account
  const key = separate ? `${provider}:seat:${node.id}:${seat.id}` : `${provider}:${account.toLowerCase()}`
  const name = separate ? [account, node.name, seat.label].filter(Boolean).join(' · ') : account
  const source = seat.quota !== undefined ? seat.quota : (seat.active ? backend : backend.seat_quotas?.[seat.id])
  const windows = quotaWindows(source ?? {}, provider, now).reverse().map(w =>
    ['not_applicable', 'unsupported'].includes(w.state) ? { ...w, pct: null } : w)
  const values = windows.map(w => w.pct).filter(pct => pct !== null)
  const peak = values.length ? Math.max(...values) : null
  const observedAt = Math.max(0, ...windows.map(w => Date.parse(w.observedAt ?? '') || 0))
  const exhausted = Date.parse(seat.quota?.exhausted_until ?? '') > now || (peak !== null && peak >= 100)
  const level = exhausted ? 'exhausted' : peak === null ? 'unknown' : peak >= 80 ? 'tight' : 'ok'
  return { key, provider, name, windows, peak, level, observedAt, noQuota: seat.quota === null }
}

function expired(seat: SeatState, now: number) {
  return seat.token_expires_at != null && seat.token_expires_at * 1000 <= now
}

/** 图标表示当前能接任务的底座，备用席位不能替当前席位证明已登录。 */
export function availableProviders(node: RuntimeNode, now: number) {
  if (!node.online || node.draining || !node.is_active) return []
  const relays = selectableRelays(node.backends)
  return BACKENDS.filter(provider => {
    const cap = node.capabilities[provider]
    // 纯外部 API 节点没有订阅登录，但只要有有效外部供应商绑定，照样算可用底座。
    const externalOnly = !!cap?.installed && cap.custom_provider_v1 === true && cap.login !== 'ready' && relays.some(backend =>
      backend.model_provider === provider && backend.is_active && hasValidProviderBinding(backend)
      && backend.effective_models.length > 0)
    if (!cap?.installed || (cap.login !== 'ready' && !externalOnly)) return false
    const seat = cap.seats?.find(s => s.active)
    if (!externalOnly) {
      if (cap.seats?.length && (!seat || seat.login !== 'ready' || seat.paused || expired(seat, now))) return false
      if (Date.parse(seat?.quota?.exhausted_until ?? '') > now) return false
    }
    return relays.some(backend => {
      if (backend.model_provider !== provider || !backend.is_active || backend.effective_models?.length === 0) return false
      const health = modelHealth(backend.model_health, now)
      if (['down', 'timeout'].includes(health) || ['down', 'timeout'].includes(backend.health_status)) return false
      if (!externalOnly && (health === 'auth_fail' || quotaWindows(seat?.quota ?? backend, provider, now).some(w => w.state === 'fresh' && w.pct === 100))) return false
      return true
    })
  })
}

export function accountRows(nodes: RuntimeNode[], now = Date.now(), notices?: SeatNotice[]): AccountRow[] {
  const accounts = new Map<string, AccountRow>()
  for (const node of nodes) {
    if (!node.is_active || !node.online || node.visibility === 'private') continue
    for (const backend of node.backends) {
      const provider = backend.model_provider
      const cap = node.capabilities[provider]
      if (!ACCOUNT_TYPES.some(type => type.provider === provider) || !backend.is_active || cap?.installed === false
        || ['disabled', 'not_installed', 'root_pending'].includes(backend.unavailable_reason ?? '')) continue

      // 登录失效或暂停只影响当前席位，备用席位有各自的登录状态和额度。
      const activeUnavailable = backend.unavailable_reason || backend.health_status === 'auth_fail'
        || modelHealth(backend.model_health, now) === 'auth_fail'
      const seats: SeatState[] = cap?.seats?.length ? cap.seats : [{
        id: 'default', label: '', active: true, login: cap?.login ?? 'ready', account: backend.account || cap?.account || '',
      }]
      for (const seat of notices ? seatFeedback(node.id, provider, seats, notices, now) : seats) {
        if (seat.paused || expired(seat, now) || (seat.active && activeUnavailable)) continue
        // 管理员可以看到尚未完成登录的备用席位。按席位区分，不把名称当作已确认的账号。
        if (seat.login !== 'ready') {
          if (!notices || seat.active || !seat.label || (seat.login === 'required' && seat.account)) continue
          const key = `${provider}:seat:${node.id}:${seat.id}`
          accounts.set(key, {
            key, provider, name: [seat.account || seat.label, node.name].join(' · '),
            windows: quotaWindows({}, provider, now).reverse(), level: 'unknown', peak: null, observedAt: 0,
            pending: seat.login === 'required' ? 'pendingLogin' : 'pendingReport',
          })
          continue
        }
        const row = accountRow(node, backend, seat, now)
        if (notices && seat.label && waitingForAccount(provider, seat)) row.pending = 'waitingAccount'
        const previous = accounts.get(row.key)
        if (!previous || (row.level !== 'unknown' && (previous.level === 'unknown' || row.observedAt > previous.observedAt))) {
          accounts.set(row.key, row)
        }
      }
    }
  }
  return [...accounts.values()].sort((a, b) => ORDER[a.level] - ORDER[b.level] || (b.peak ?? -1) - (a.peak ?? -1))
}
