import { call, http } from './client'
import type { AutoSwitchMode, Page } from './types'

export type AutoSwitchOutcome = 'observed' | 'switched' | 'waiting' | 'failed' | 'skipped'
export type AutoSwitchTrigger = 'pre_turn' | 'limit_hit' | 'manual_evacuate' | 'dispatcher_request' | 'seat_paused' | 'node_offline'
/** 方案里的一个候选：记录的 detail.plan 里按先后排着，第一个就是当时选中的。 */
export interface AutoSwitchCandidate {
  tier: number; kind: 'seat' | 'relay'; node_name: string; provider: string; seat_id: string | null
  account: string; capacity: 'ok' | 'tight' | 'unknown' | 'exhausted'; used: number | null
  lossy: boolean; needs_probe: boolean; bound?: number; until?: string | null; rebind?: boolean
}
/** 自动切换的一次决定（额度用完时平台自己换的，或管理员迁出节点时换的）。 */
export interface AutoSwitchEvent {
  id: number; created_at: string; bot_id: string; bot_key: string | null; bot_name: string | null
  trigger: AutoSwitchTrigger; mode: 'observe' | 'on'
  from_runtime: string | null; from_seat_id: string | null; from_account: string | null
  /** 选中的候选属于哪一层（1～5）；没有可选的为 null。 */
  tier: number | null; kind: 'seat' | 'relay' | null
  target_runtime: string | null; target_seat_id: string | null; target_account: string | null
  outcome: AutoSwitchOutcome; lossy: boolean; duration_ms: number | null
  detail: { plan?: AutoSwitchCandidate[]; candidates?: number; [key: string]: unknown }
  error: string | null; resume_at: string | null
}
/** 自动切换相关的几个开关此刻的状态（只读）。 */
export interface AutoSwitchGates {
  auto_switch_mode: AutoSwitchMode
  session_state_mirror: 'off' | 'on'; workspace_delta_sync: 'off' | 'on'; workspace_env_carry: 'off' | 'on'
  /** 部署是否配了跨底座接续摘要用的模型。 */
  handoff_summary: boolean
}
/** 排了作业、还没有结论的切换：作业结束后才写成一条 AutoSwitchEvent。 */
export interface AutoSwitchPending {
  task_id: number; bot_id: string; bot_key: string | null; bot_name: string | null
  trigger: AutoSwitchTrigger
  /** queued：还在队列里；running：已开始（员工已隔离，等这一轮结束或正在迁移）。 */
  state: 'queued' | 'running'
  queued_at: string | null; started_at: string | null
  from_runtime: string | null; from_seat_id: string | null; from_account: string | null
  tier: number | null; kind: 'seat' | 'relay' | null
  target_runtime: string | null; target_seat_id: string | null; target_account: string | null
  lossy: boolean
}
type Query = Record<string, string | number | boolean | undefined | null>
const base = '/api/admin/auto-switch-events'
export const autoSwitch = {
  list: (params: Query) => call<Page<AutoSwitchEvent>>(http.get(base, { params })),
  pending: () => call<{ items: AutoSwitchPending[] }>(http.get(`${base}/pending`)),
  gates: () => call<AutoSwitchGates>(http.get(`${base}/gates`)),
}
