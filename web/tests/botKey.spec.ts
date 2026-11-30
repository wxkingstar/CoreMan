import { describe, expect, it } from 'vitest'
import { makeBotKey } from '@/utils/botKey'

const RE = /^[a-z0-9][a-z0-9_-]{1,49}$/

describe('makeBotKey', () => {
  it('slugs ascii names', () => {
    expect(makeBotKey('Weekly Report Bot')).toBe('weekly-report-bot')
  })
  it('falls back to a random key for non-ascii names', () => {
    const key = makeBotKey('周报助手', () => 0.5)
    expect(key).toMatch(/^bot-[a-z0-9]{6}$/)
  })
  it('always matches the backend pattern', () => {
    for (const name of ['a', '--x--', 'A'.repeat(80), '数据 Bot', '_lead']) {
      expect(makeBotKey(name)).toMatch(RE)
    }
  })
})
