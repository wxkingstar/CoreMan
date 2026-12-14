import type { Pct } from '@/api/types'
import { displayZone } from '@/utils/displayZone'

const formatters = new Map<string, Intl.DateTimeFormat>()
function formatter(timeZone: string): Intl.DateTimeFormat {
  let fmt = formatters.get(timeZone)
  if (!fmt) {
    // hourCycle 显式给 h23：zh-CN 的默认时制是 12 小时，只写 hour12: false 在部分 ICU 上
    // 会落到 h24，午夜渲染成 24:00:00 而不是 00:00:00。
    fmt = new Intl.DateTimeFormat('zh-CN', {
      timeZone,
      hourCycle: 'h23',
      year: 'numeric',
      month: '2-digit',
      day: '2-digit',
      hour: '2-digit',
      minute: '2-digit',
      second: '2-digit',
    })
    formatters.set(timeZone, fmt)
  }
  return fmt
}

/** 按顶栏所选显示时区（默认东八区）输出 `YYYY-MM-DD HH:mm:ss`；空值或非法时间返回 '—'。 */
export function formatDateTime(value: string | null | undefined): string {
  if (!value) return '—'
  const d = new Date(value)
  if (Number.isNaN(d.getTime())) return '—'
  const p = Object.fromEntries(formatter(displayZone.value).formatToParts(d).map((x) => [x.type, x.value]))
  return `${p.year}-${p.month}-${p.day} ${p.hour}:${p.minute}:${p.second}`
}

/** 短时间：和现在同一天只写 `HH:mm`，否则 `MM-DD HH:mm`（按顶栏所选显示时区）；空值或非法时间返回 '—'。 */
export function formatClock(value: string | null | undefined, now: number = Date.now()): string {
  if (!value) return '—'
  const d = new Date(value)
  if (Number.isNaN(d.getTime())) return '—'
  const parts = (x: Date) => Object.fromEntries(formatter(displayZone.value).formatToParts(x).map((i) => [i.type, i.value]))
  const p = parts(d)
  const n = parts(new Date(now))
  const time = `${p.hour}:${p.minute}`
  return p.year === n.year && p.month === n.month && p.day === n.day ? time : `${p.month}-${p.day} ${time}`
}

/**
 * 秒数拆成整数和小数两段，最多两位小数、去掉末尾的 0（1.5 → `1` `.5`，2.004 → `2` ``）。
 * 空值、非法或负数返回 null。
 */
export function secondsParts(value: number | null | undefined): { whole: string; fraction: string } | null {
  if (value === null || value === undefined || !Number.isFinite(value) || value < 0) return null
  const [whole, fraction] = String(Number(value.toFixed(2))).split('.')
  return { whole, fraction: fraction ? `.${fraction}` : '' }
}

/** 两个时间点之间的秒数；任一为空、非法或结束早于开始时返回 null。 */
export function secondsBetween(start: string | null | undefined, end: string | null | undefined): number | null {
  if (!start || !end) return null
  const seconds = (new Date(end).getTime() - new Date(start).getTime()) / 1000
  return Number.isFinite(seconds) && seconds >= 0 ? seconds : null
}

const BYTE_UNITS = ['KB', 'MB', 'GB', 'TB'] as const

/**
 * 文件体积：不足 1 KB 按整字节显示，其余进位到 KB/MB/GB/TB 保留一位小数（1024 → `1.0 KB`）。
 * 来源是 `chat_logs.file_info` 里后端透传的 JSON，字段缺失时上层会传进 NaN，这里统一回 '—'。
 */
export function formatBytes(bytes: number): string {
  if (!Number.isFinite(bytes) || bytes < 0) return '—'
  if (bytes < 1024) return `${Math.round(bytes)} B`
  let value = bytes / 1024
  let unit = 0
  while (value >= 1024 && unit < BYTE_UNITS.length - 1) {
    value /= 1024
    unit += 1
  }
  return `${value.toFixed(1)} ${BYTE_UNITS[unit]}`
}

/** Numeric 列可能序列化成字符串，比较与渲染之前统一过一次 Number()。 */
export function pctNum(value: Pct): number | null {
  if (value === null || value === undefined || value === '') return null
  const n = Number(value)
  return Number.isNaN(n) ? null : n
}

/**
 * 距离限额重置还有多久，拆成天/小时/分（不足一分钟按一分钟算）。
 * 采集到的重置时刻可能早已过去，此时返回 'done'；空值或非法时间返回 null。
 */
export function resetCountdown(resetsAt: string | null | undefined, now: number): { d: number; h: number; m: number } | 'done' | null {
  if (!resetsAt) return null
  const at = new Date(resetsAt).getTime()
  if (Number.isNaN(at)) return null
  if (at <= now) return 'done'
  const minutes = Math.ceil((at - now) / 60000)
  return { d: Math.floor(minutes / 1440), h: Math.floor(minutes / 60) % 24, m: minutes % 60 }
}

/** 限额进度条配色：>90% 红、60–90% 橙、其余绿。 */
export function pctColor(value: Pct): string {
  const n = pctNum(value) ?? 0
  if (n > 90) return '#f56c6c'
  if (n >= 60) return '#e6a23c'
  return '#67c23a'
}

const UTC_STAMP = /(\d{2})-(\d{2}) (\d{2}):(\d{2}) UTC/g
const HALF_YEAR_MS = 183 * 24 * 3600 * 1000

/**
 * 服务端写进文字里的「MM-DD HH:mm UTC」换成顶栏所选时区的「MM-DD HH:mm」。
 * 文字里没有年份，按 `at`（这条记录的时间）所在年份补；跨年（12 月写 1 月的截止）往后推一年。
 */
export function localizeUtcStamps(text: string, at: string | null | undefined): string {
  const base = at ? new Date(at) : new Date()
  if (Number.isNaN(base.getTime())) return text
  return text.replace(UTC_STAMP, (whole, mm, dd, hh, mi) => {
    let ms = Date.UTC(base.getUTCFullYear(), Number(mm) - 1, Number(dd), Number(hh), Number(mi))
    if (ms < base.getTime() - HALF_YEAR_MS) {
      ms = Date.UTC(base.getUTCFullYear() + 1, Number(mm) - 1, Number(dd), Number(hh), Number(mi))
    }
    if (Number.isNaN(ms)) return whole
    const p = Object.fromEntries(formatter(displayZone.value).formatToParts(new Date(ms)).map((x) => [x.type, x.value]))
    return `${p.month}-${p.day} ${p.hour}:${p.minute}`
  })
}
