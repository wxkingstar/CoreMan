import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { describe, expect, it } from 'vitest'
import type { AssistantPrefs } from '@/api/myAssistant'
import { PROMPT_SEGMENTS, type CatalogOut, type EffortLevel } from '@/api/types'
import { toForm, validate } from '@/utils/assistantSettings'
import { CRED_KEYS } from '@/utils/botDefaults'
import { EFFORT_LEVELS, fitEffort, supportedEfforts } from '@/utils/effort'
import { backendOf } from '@/utils/models'
import { resolveLink } from '@/utils/noteLinks'

interface Rules {
  credential_keys: Record<string, string[]>; prompt_segments: string[]; backends: Record<string, string>
  effort_levels: string[]; effort_catalog: unknown[]; effort_fits: Record<string, Record<string, string>>
  note_paths: string[]; note_links: Record<string, string[]>
  prefs: Record<string, unknown>; prefs_limits: Record<string, number>
  prefs_cases: { change: Record<string, unknown>; field: string | null }[]
}
// 运行时才读：构建镜像时只有 web 目录，直接 import 会让类型检查找不到文件。
const rules = JSON.parse(readFileSync(resolve(process.cwd(), '../tests/fixtures/web_mirrored_rules.json'), 'utf-8')) as Rules

// 前端照着后端又写了一遍的规则。同一份清单由 tests/api/test_web_mirrored_rules.py 核对后端：
// 只改一边会有一侧变红。
describe('rules mirrored from the server', () => {
  it('credential fields per platform', () => {
    expect(CRED_KEYS).toEqual(rules.credential_keys)
  })

  it('prompt segments', () => {
    expect(PROMPT_SEGMENTS).toEqual(rules.prompt_segments)
  })

  it('backend of a model', () => {
    const found = Object.keys(rules.backends).map((model) => [model, backendOf(model)])
    expect(Object.fromEntries(found)).toEqual(rules.backends)
  })

  it('effort levels and how an unsupported level is lowered', () => {
    expect(EFFORT_LEVELS).toEqual(rules.effort_levels)
    for (const [model, fits] of Object.entries(rules.effort_fits)) {
      const supported = supportedEfforts(model, rules.effort_catalog as unknown as CatalogOut[])
      const found = Object.keys(fits).map((level) => [level, fitEffort(level as EffortLevel, supported)])
      expect(Object.fromEntries(found), model).toEqual(fits)
    }
  })

  it('knowledge base links', () => {
    const found = Object.keys(rules.note_links).map((target) => [target, resolveLink(rules.note_paths, target)])
    expect(Object.fromEntries(found)).toEqual(rules.note_links)
  })

  it.each(rules.prefs_cases)('assistant settings: $change', ({ change, field }) => {
    const saved = {
      ...rules.prefs, daily_turn_budget: null, platform_daily_turn_budget: 100,
      limits: { ...rules.prefs_limits, budget_min: 1 },
    } as unknown as AssistantPrefs
    const form = toForm({ ...saved, ...change } as AssistantPrefs)
    expect(Object.keys(validate(form, saved))).toEqual(field ? [field] : [])
  })
})
