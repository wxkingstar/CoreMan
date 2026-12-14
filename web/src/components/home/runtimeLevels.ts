import type { RuntimeNode } from '@/api/runtimeNodes'
import type { RelayOut } from '@/api/types'
import { modelHealth, quotaWindows } from '@/utils/runtimeTelemetry'

/** 首页把运行时分成几档：额度用完、紧张（任一窗口到 80%）、用不了（离线、没登录、登录失效、席位暂停）、没读到额度、正常。 */
export type RuntimeLevel = 'exhausted' | 'tight' | 'down' | 'unknown' | 'ok'
export const TIGHT_PCT = 80
const ORDER: Record<RuntimeLevel, number> = { exhausted: 0, tight: 1, down: 2, unknown: 3, ok: 4 }
const DOWN_REASONS = new Set(['login_required', 'unknown', 'root_pending', 'seat_paused'])

export interface RuntimeRow {
  node: RuntimeNode; backend: RelayOut
  windows: ReturnType<typeof quotaWindows>
  peak: number | null; level: RuntimeLevel
}

/** 启用节点上已安装、已启用的运行时，按紧张程度排好：先用完的，再紧张的，同档按用量从高到低。 */
export function runtimeRows(nodes: RuntimeNode[], now = Date.now()): RuntimeRow[] {
  const rows = nodes.filter(node => node.is_active).flatMap(node => node.backends
    .filter(backend => backend.is_active && !['disabled', 'not_installed'].includes(backend.unavailable_reason ?? ''))
    .map((backend): RuntimeRow => {
      const windows = quotaWindows(backend, backend.model_provider, now)
      const read = windows.filter(w => w.pct !== null && !['not_applicable', 'unsupported'].includes(w.state)).map(w => w.pct as number)
      const peak = read.length ? Math.max(...read) : null
      const down = !node.online || DOWN_REASONS.has(backend.unavailable_reason ?? '')
        || modelHealth(backend.model_health, now) === 'auth_fail' || backend.health_status === 'auth_fail'
      const level: RuntimeLevel = peak !== null && peak >= 100 ? 'exhausted' : peak !== null && peak >= TIGHT_PCT ? 'tight'
        : down ? 'down' : peak === null ? 'unknown' : 'ok'
      return { node, backend, windows, peak, level }
    }))
  return rows.sort((a, b) => ORDER[a.level] - ORDER[b.level] || (b.peak ?? -1) - (a.peak ?? -1))
}
