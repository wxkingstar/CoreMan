import { defineStore } from 'pinia'
import { ref, watch } from 'vue'
import type { SeatState } from '@/api/runtimeNodes'
import { useAuthStore } from './auth'

export const FEEDBACK_MS = 120_000
export interface SeatNotice {
  node: string; provider: string; id: string; label: string; account: string
  authorized: boolean; at: number
}

// 只在当前用户从席位弹窗切回首页时补足滞后的清单，不缓存登录凭据、可用状态或额度。
export const useSeatFeedback = defineStore('seatFeedback', () => {
  const auth = useAuthStore()
  const notices = ref<SeatNotice[]>([])
  watch(() => auth.user?.id, () => { notices.value = [] })

  function forget(node: string, provider: string, id: string) {
    notices.value = notices.value.filter(n => Date.now() - n.at < FEEDBACK_MS
      && !(n.node === node && n.provider === provider && n.id === id))
  }
  function remember(node: string, provider: string, seat: Pick<SeatState, 'id' | 'label' | 'account'>, authorized: boolean) {
    forget(node, provider, seat.id)
    notices.value.push({ node, provider, id: seat.id, label: seat.label, account: seat.account, authorized, at: Date.now() })
  }
  return { notices, remember, forget }
})

export function waitingForAccount(provider: string, seat: SeatState) {
  return seat.login === 'ready' && !seat.account && seat.auth !== 'token' && provider !== 'opencode'
}

export type DisplaySeat = SeatState & { notice?: 'created' | 'authorized' }

export function seatFeedback(node: string, provider: string, seats: SeatState[], notices: SeatNotice[], now: number) {
  const rows: DisplaySeat[] = [...seats]
  for (const n of notices) {
    if (n.node !== node || n.provider !== provider || now - n.at >= FEEDBACK_MS) continue
    const i = rows.findIndex(s => s.id === n.id)
    const seat = rows[i] ?? { id: n.id, label: n.label, account: '', login: 'required', active: false }
    if (seat.login === 'ready') continue
    rows[i < 0 ? rows.length : i] = n.authorized
      ? { ...seat, login: 'unknown', account: seat.account || n.account, notice: 'authorized' }
      : { ...seat, login: 'required', notice: 'created' }
  }
  return rows
}
