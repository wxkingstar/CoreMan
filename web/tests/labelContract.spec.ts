import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { describe, expect, it } from 'vitest'
import { DISPATCH_TOOL, PROXIED_TOOLS } from '@/api/myAssistant'
import { eventTag } from '@/components/workTasks/eventTag'
import { i18n } from '@/i18n'
import { quotaWindows } from '@/utils/runtimeTelemetry'

/**
 * 用后端返回的取值拼出来的文案，与 tests/fixtures/web_labels.json 逐个对照。
 *
 * 后端一侧（tests/unit/test_web_label_contract.py）保证清单里的取值就是真实取值；这里保证每个取值
 * 在三种语言里都有文案，并且页面上没有清单之外的拼法。少了文案时页面显示的是键名或英文代码，不会报错。
 */
interface Group { labels: string[]; values: string[]; not_shown?: string[]; untranslated?: string[] }
const { groups, event_kinds: eventKinds } = JSON.parse(
  readFileSync(resolve(process.cwd(), '../tests/fixtures/web_labels.json'), 'utf8'),
) as { groups: Record<string, Group>; event_kinds: string[] }

/** 取值由页面自己算出来的几组：后端没有对应的枚举，取值写在这里。 */
const COMPUTED: Record<string, string[]> = {
  'collaboration.humanStatus.{}': ['enabled', 'paused', 'unreachable'],
  'home.level.{}': ['exhausted', 'tight', 'ok', 'unknown'],
  'runtimeSeats.{}': ['pendingLogin', 'pendingReport', 'waitingAccount'],
  'systemBatches.results.{}': ['ok', 'failed', 'unknown', 'skipped'],
  'assistant.board.gap.levels.{}': ['read', 'write'],
  'assistant.attention.{}': ['dispatch', ...Object.values(PROXIED_TOOLS)],
  'assistant.recent.{}': ['dispatch', ...Object.values(PROXIED_TOOLS)],
  'myWecom.kinds.{}': ['read', 'write', 'send'],
  'runtimeNodes.visibility{}': ['All', 'Private', 'Admins'],
  'modelProviders.protocols.{}': ['openai_chat', 'openai_responses', 'anthropic'],
  // 飞书开放平台的应用版本审核状态，接口原样透传。
  'feishuApp.versionStatus.{}': ['0', '1', '2', '3', '4'],
  'workTasks.eventTags.{}': eventKinds.map((kind) => eventTag(kind)?.label ?? kind),
}
/** 页面自己写死取值（菜单、选项、说明条目），或拿到不认识的取值时另有兜底的，不与后端对照。 */
const PAGE_ONLY = [
  'advice.stats.{}', 'advice.stats.{}Value', 'apiModes.{}', 'apiTasksGuide.{}',
  'assistant.actions.{}.done', 'assistant.actions.{}.hint', 'assistant.actions.{}.placeholder', 'assistant.actions.{}.submit',
  'assistant.actions.{}.title', 'assistant.actions.reschedule.quick.{}', 'assistant.extensions.{}', 'assistant.extensions.kind.{}',
  'assistant.jobs.{}', 'assistant.jobs.{}Empty', 'assistant.notes.importReasons.{}', 'assistant.page.resetClearItems.{}',
  'assistant.page.resetKeepItems.{}', 'assistant.settings.errors.{}', 'assistant.settings.zones.{}', 'bots.cred.{}', 'bots.scope.{}',
  'cronSchedule.days.{}', 'cronSchedule.presets.{}', 'cronSchedule.summary.{}', 'feishuApp.menuKindHints.{}', 'films.{}',
  'knowledge.{}.{}', 'knowledge.edit.modes.{}', 'knowledge.edit.page.{}', 'knowledge.history.actions.{}', 'knowledge.platform.{}', 'knowledge.platform.sizes.{}',
  'layout.zones.{}', 'login.errors.{}', 'menu.{}', 'relays.{}', 'releaseNotes.areas.{}', 'releaseNotes.types.{}',
  'runtime.{}', 'skillEditor.envError.{}', 'statistics.{}', 'statistics.{}Short', 'workspace.{}',
  'workTasks.attachments.kinds.{}', 'workTasks.terms.{}.body', 'workTasks.terms.{}.name', 'workTasks.views.{}',
]

const messages = i18n.global.messages.value as unknown as Record<'zh' | 'en' | 'ja', Record<string, unknown>>
const LOCALES = ['zh', 'en', 'ja'] as const

/** 直接查各语言自己的文案，不走回退：英文缺了会悄悄显示中文，也算没有。 */
function missing(label: string, values: string[]): string[] {
  return LOCALES.flatMap((locale) => values.flatMap((value) => {
    // 访问记录的动作带点（notes.read），文案的键用下划线。
    const path = label.replace('{}', value.replace(/\./g, '_'))
    const text = path.split('.').reduce<unknown>((at, key) => (at as Record<string, unknown> | undefined)?.[key], messages[locale])
    return typeof text === 'string' && text.trim() ? [] : [`${locale} ${path}`]
  }))
}

describe('texts looked up by backend values', () => {
  it.each(Object.entries(groups))('has a text in every language for %s', (_name, { labels, values }) => {
    expect(values.length).toBeGreaterThan(0)
    expect(labels.flatMap((label) => missing(label, values))).toEqual([])
  })

  it.each(Object.entries(COMPUTED))('has a text in every language for %s', (label, values) => {
    expect(missing(label, values)).toEqual([])
  })

  it('lists every way pages build a text from a value', () => {
    const sources = import.meta.glob<string>(['../src/**/*.{vue,ts}', '!../src/api/**'], { query: '?raw', import: 'default', eager: true })
    const spaces = Object.keys(messages.zh)
    const listed = new Set([...Object.values(groups).flatMap((group) => group.labels), ...Object.keys(COMPUTED), ...PAGE_ONLY])
    const unlisted = Object.entries(sources).flatMap(([file, source]) => {
      const built = [
        ...[...source.matchAll(/`([a-zA-Z][\w.]*(?:\$\{[^}]*\}[\w.]*)+)`/g)].map((hit) => hit[1].replace(/\$\{[^}]*\}/g, '{}')),
        ...[...source.matchAll(/'([a-zA-Z][\w.]*\.)' \+ [\w.?()[\] ]+(?:\+ '([\w.]+)')?/g)].map((hit) => `${hit[1]}{}${hit[2] ?? ''}`),
        // 知识库、我的提醒两页把前缀交给自己的 label()。
        ...[...source.matchAll(/\blabel\('([\w.]+)', /g)].map((hit) => `${spaces.includes(hit[1].split('.')[0]) ? '' : 'knowledge.'}${hit[1]}.{}`),
      ]
      // 直接交给 t() 的一定是文案：最前面一段写错、哪个文案分区都对不上，也算没登记。
      const passed = [
        ...[...source.matchAll(/\bt\(\s*`([a-zA-Z][\w.]*(?:\$\{[^}]*\}[\w.]*)+)`/g)].map((hit) => hit[1].replace(/\$\{[^}]*\}/g, '{}')),
        ...[...source.matchAll(/\bt\(\s*'([a-zA-Z][\w.]*\.)' \+/g)].map((hit) => `${hit[1]}{}`).filter((label) => !spaces.includes(label.split('.')[0])),
      ]
      return [...new Set([...built.filter((label) => spaces.includes(label.split('.')[0])), ...passed])].filter((label) => !listed.has(label)).map((label) => `${file} ${label}`)
    })
    expect(unlisted).toEqual([])
  })

  it('marks every recorded kind of task event', () => {
    expect(eventKinds.filter((kind) => !eventTag(kind))).toEqual([])
  })

  it('names the tool behind an approval the way the backend does', () => {
    expect(Object.keys(PROXIED_TOOLS).sort()).toEqual([...groups['assistant.proxied_tool'].values].sort())
    expect([DISPATCH_TOOL]).toEqual(groups['assistant.dispatch_tool'].values)
  })

  it('explains why a quota is not current for every way a reading can fail', () => {
    const { values, not_shown: silent = [] } = groups['quota.read_status']
    const now = Date.parse('2026-09-20T12:00:00Z')
    const states = [...values, ...silent].flatMap((status) => [null, 40].flatMap((used) =>
      quotaWindows({ rate_limit_5h_used_pct: used, rate_limit_7d_used_pct: used, quota_observation: { read_status: status } as never }, 'claude', now).map((w) => w.state)))
    const shown = [...new Set([...states, 'not_applicable'])].filter((state) => state !== 'fresh')
    expect(shown.sort()).toEqual(['error', 'history', 'not_applicable', 'not_provided', 'unsupported'])
    expect(missing('runtimeMonitor.quotaState.{}', shown)).toEqual([])
  })
})
