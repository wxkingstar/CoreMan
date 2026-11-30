import { describe, expect, it } from 'vitest'
import { makeBotKey, suffixedBotKey } from '@/utils/botKey'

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
  it('keeps suffixed keys within the backend pattern', () => {
    const long = 'abcdefghij'.repeat(5)
    expect(makeBotKey(long)).toHaveLength(50)
    for (const name of [long, 'abcdefghij'.repeat(4) + 'abcd-fghij', 'Weekly Bot', '周报助手']) {
      const key = suffixedBotKey(name)
      expect(key).toMatch(RE)
      expect(key).toMatch(/[a-z0-9]-[a-z0-9]{4}$/)
    }
    expect(suffixedBotKey('Weekly Bot', () => 0)).toBe('weekly-bot-aaaa')
  })
})
