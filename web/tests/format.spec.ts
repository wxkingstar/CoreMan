import { beforeEach, describe, expect, it } from 'vitest'
import { formatBytes, formatDateTime, localizeUtcStamps, resetCountdown, secondsBetween, secondsParts } from '@/utils/format'
import { setDisplayZone, systemDisplayZone } from '@/utils/displayZone'

describe('formatDateTime', () => {
  beforeEach(() => setDisplayZone('Asia/Shanghai'))
  it('renders in Asia/Shanghai regardless of host timezone', () => {
    expect(formatDateTime('2026-09-10T00:30:00Z')).toBe('2026-09-10 08:30:00')
    expect(formatDateTime('2026-09-10T08:30:00+08:00')).toBe('2026-09-10 08:30:00')
  })
  it('renders Shanghai midnight as 00:00:00, not 24:00:00', () => {
    // hourCycle 若落到 h24，这里会渲染成 24:00:00。
    expect(formatDateTime('2026-09-09T16:00:00Z')).toBe('2026-09-10 00:00:00')
  })
  it('handles empty values', () => {
    expect(formatDateTime(null)).toBe('—')
    expect(formatDateTime(undefined)).toBe('—')
    expect(formatDateTime('')).toBe('—')
  })
  it('follows the selected display zone, including US Eastern daylight saving', () => {
    try {
      setDisplayZone('America/New_York')
      expect(formatDateTime('2026-10-31T16:00:00Z')).toBe('2026-10-31 12:00:00') // EDT, UTC-4
      expect(formatDateTime('2026-11-02T17:00:00Z')).toBe('2026-11-02 12:00:00') // EST, UTC-5
      setDisplayZone('America/Los_Angeles')
      expect(formatDateTime('2026-11-02T17:00:00Z')).toBe('2026-11-02 09:00:00') // PST, UTC-8
      expect(localStorage.getItem('coreman.displayZone')).toBe('America/Los_Angeles')
    } finally {
      setDisplayZone('Asia/Shanghai')
    }
  })
})

describe('systemDisplayZone', () => {
  const summer = new Date('2026-07-01T00:00:00Z')
  it('uses the system zone when it is one of the choices', () => {
    expect(systemDisplayZone('America/Los_Angeles', summer)).toBe('America/Los_Angeles')
    expect(systemDisplayZone('Asia/Shanghai', summer)).toBe('Asia/Shanghai')
  })
  it('maps other zones by current offset, falling back to Beijing', () => {
    expect(systemDisplayZone('America/Toronto', summer)).toBe('America/New_York')
    expect(systemDisplayZone('America/Vancouver', summer)).toBe('America/Los_Angeles')
    expect(systemDisplayZone('Asia/Singapore', summer)).toBe('Asia/Shanghai')
    expect(systemDisplayZone('Europe/London', summer)).toBe('Asia/Shanghai')
  })
})

describe('formatBytes', () => {
  it('keeps bytes whole and larger units at one decimal', () => {
    expect(formatBytes(0)).toBe('0 B')
    expect(formatBytes(512)).toBe('512 B')
    expect(formatBytes(1024)).toBe('1.0 KB')
    expect(formatBytes(1536)).toBe('1.5 KB')
    expect(formatBytes(1024 * 1024)).toBe('1.0 MB')
    expect(formatBytes(3.5 * 1024 * 1024 * 1024)).toBe('3.5 GB')
  })
  it('handles missing or nonsensical sizes', () => {
    // file_info.size 是后端透传的 JSON，缺字段时上层会传进 NaN。
    expect(formatBytes(Number.NaN)).toBe('—')
    expect(formatBytes(-1)).toBe('—')
  })
})

describe('resetCountdown', () => {
  const now = Date.parse('2026-10-21T00:00:00Z')
  it('splits the time left into days, hours and minutes', () => {
    expect(resetCountdown('2026-10-21T02:13:00Z', now)).toEqual({ d: 0, h: 2, m: 13 })
    expect(resetCountdown('2026-10-24T05:00:00Z', now)).toEqual({ d: 3, h: 5, m: 0 })
    // 不足一分钟按一分钟算，别显示成 0 分钟。
    expect(resetCountdown('2026-10-21T00:00:20Z', now)).toEqual({ d: 0, h: 0, m: 1 })
  })
  it('reports a reset time that has already passed', () => {
    expect(resetCountdown('2026-10-20T23:59:00Z', now)).toBe('done')
  })
  it('handles empty or invalid values', () => {
    expect(resetCountdown(null, now)).toBe(null)
    expect(resetCountdown('not a date', now)).toBe(null)
  })
})

describe('secondsParts', () => {
  it('keeps at most two decimals and drops trailing zeros', () => {
    expect(secondsParts(12.3456)).toEqual({ whole: '12', fraction: '.35' })
    expect(secondsParts(1.5)).toEqual({ whole: '1', fraction: '.5' })
    expect(secondsParts(2.004)).toEqual({ whole: '2', fraction: '' })
    expect(secondsParts(0.05)).toEqual({ whole: '0', fraction: '.05' })
    expect(secondsParts(1234)).toEqual({ whole: '1234', fraction: '' })
  })
  it('handles empty, invalid or negative values', () => {
    expect(secondsParts(null)).toBeNull()
    expect(secondsParts(undefined)).toBeNull()
    expect(secondsParts(Number.NaN)).toBeNull()
    expect(secondsParts(-1)).toBeNull()
  })
})

describe('secondsBetween', () => {
  it('measures the seconds between two instants', () => {
    expect(secondsBetween('2026-10-01T00:00:00Z', '2026-10-01T00:00:01.250Z')).toBe(1.25)
    expect(secondsBetween('2026-10-01T00:00:00.123456+00:00', '2026-10-01T00:00:00.456789+00:00')).toBeCloseTo(0.333, 3)
  })
  it('handles a missing, invalid or reversed range', () => {
    expect(secondsBetween(null, '2026-10-01T00:00:00Z')).toBeNull()
    expect(secondsBetween('2026-10-01T00:00:00Z', null)).toBeNull()
    expect(secondsBetween('nope', '2026-10-01T00:00:00Z')).toBeNull()
    expect(secondsBetween('2026-10-01T00:00:01Z', '2026-10-01T00:00:00Z')).toBeNull()
  })
})

describe('localizeUtcStamps', () => {
  it('换成所选时区，跨年往后推一年', () => {
    setDisplayZone('Asia/Shanghai')
    expect(localizeUtcStamps('王鑫延期 1 天，截止改为 12-08 04:00 UTC', '2026-12-06T08:44:16Z'))
      .toBe('王鑫延期 1 天，截止改为 12-08 12:00')
    expect(localizeUtcStamps('快到期：截止 01-01 20:00 UTC', '2026-12-31T21:00:00Z')).toBe('快到期：截止 01-02 04:00')
    setDisplayZone('America/New_York')
    expect(localizeUtcStamps('已超期：截止 12-07 10:00 UTC', '2026-12-07T11:00:00Z')).toBe('已超期：截止 12-07 05:00')
    expect(localizeUtcStamps('没有时间', '2026-12-07T11:00:00Z')).toBe('没有时间')
  })
})
