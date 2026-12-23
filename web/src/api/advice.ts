import { call, http } from '@/api/client'

export interface AdvicePoint { title: string; detail: string }
/** said：本人原来先后说的原话（旧报告没有）；try_this：可以直接复制发给 AI 员工的一段话。 */
export interface AdviceImprovement extends AdvicePoint { said?: string[]; try_this: string }

export interface AdviceStats {
  days: number; messages: number; active_days: number
  bots: { name: string; messages: number }[]
  median_seconds: number; long_runs: number
  long_segment_share: number; longest_segment: number
  tasks: number; schedules: number
  /** 每天各段连续对话的条数，没用的日子是空数组（旧报告没有）。 */
  daily?: { day: string; segments: number[] }[]
}

export interface Advice {
  report: { headline?: string; summary: string; strengths: AdvicePoint[]; improvements: AdviceImprovement[]; opportunities: AdvicePoint[] }
  stats: AdviceStats
  finished_at: string; since: string; until: string
}

export interface AdviceState {
  days: number; min_messages: number
  /** 最近的对话够不够看出习惯。 */
  enough: boolean
  /** 生成好后能不能私聊通知本人。 */
  notify: boolean
  /** 最近一次请求的状态；没请求过为 null。 */
  status: 'pending' | 'running' | 'done' | 'failed' | null
  error: string | null
  /** 还在间隔期内时，下次可以生成的时间。 */
  next_at: string | null
  advice: Advice | null
}

const root = '/api/me/advice'
export const adviceApi = {
  get: () => call<AdviceState>(http.get(root)),
  request: () => call<AdviceState>(http.post(root)),
}
