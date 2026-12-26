import type { User } from '@/api/client'
import type { BotIn, Platform, RelayOut } from '@/api/types'
import { pctNum } from '@/utils/format'
import { hasValidProviderBinding, relayUnavailable } from '@/utils/models'

// 与后端 coreman/core/bots/secrets.py 的 CREDENTIAL_KEYS 一一对应（顺序也一致）。
export const CRED_KEYS: Record<Platform, readonly string[]> = {
  wecom: ['bot_id', 'secret'],
  feishu: ['app_id', 'app_secret', 'encrypt_key', 'verification_token'],
}

export function credDefaults(platform: Platform): Record<string, string> {
  return Object.fromEntries(CRED_KEYS[platform].map((k) => [k, '']))
}

/** 新建 AI 员工的表单默认值：新建表单与首次上手引导共用。 */
export function emptyBotForm(user: Pick<User, 'team_id'> | null | undefined): BotIn {
  return {
    bot_key: '',
    platform: 'feishu',
    name: '',
    description: '',
    avatar_url: null,
    team_id: user?.team_id ?? null,
    relay_server_id: null,
    model: '',
    working_dir: '',
    system_prompt: '',
    verbosity_level: 4,
    effort_level: null,
    sse_timeout_seconds: 3600,
    credentials: credDefaults('feishu'),
    env_vars: {},
    welcome_message: null,
    rich_cards: true,
    dev_mode: false,
    enabled: true,
  }
}

/** 新建员工默认运行时的类型优先级（越靠前越优先）。 */
const DEFAULT_BACKEND_ORDER = ['antigravity', 'codex', 'claude', 'opencode']
/** 5 小时与 7 天用量都低于它才算额度充足（与切换运行时弹框的「额度充足」同一口径）。 */
const AMPLE_USED_PCT = 70

/**
 * 新建员工时默认挑的运行时：只看能选、正常服务中（健康检查通过）的实例，额度充足的优先，
 * 再按 Antigravity → Codex → Claude → OpenCode，同类型里挑用量最低的。没有健康的才退到状态未知的。
 * 个人助理池的实例只给个人助理用，不参与。
 */
export function pickDefaultRelay(rows: RelayOut[]): RelayOut | null {
  const used = (r: RelayOut) => Math.max(pctNum(r.rate_limit_5h_used_pct) ?? 0, pctNum(r.rate_limit_7d_used_pct) ?? 0)
  const rank = (r: RelayOut) => {
    const i = DEFAULT_BACKEND_ORDER.indexOf(r.model_provider)
    return i < 0 ? DEFAULT_BACKEND_ORDER.length : i
  }
  const key = (r: RelayOut) => [r.health_status === 'healthy' ? 0 : 1, used(r) < AMPLE_USED_PCT ? 0 : 1, rank(r), used(r)]
  const candidates = rows.filter(r => !relayUnavailable(r) && r.runtime_online !== false && r.effective_models.length > 0
    && !r.assistant_pool && !['down', 'timeout'].includes(r.health_status)
    && (r.health_status !== 'auth_fail' || hasValidProviderBinding(r)))
  candidates.sort((a, b) => {
    const ka = key(a)
    const kb = key(b)
    for (let i = 0; i < ka.length; i++) if (ka[i] !== kb[i]) return ka[i] - kb[i]
    return 0
  })
  return candidates[0] ?? null
}

/** 后端 bot_key 规则：小写字母或数字开头，2–50 位。 */
const BOT_KEY_MAX = 50

/** 按名称生成 AI 员工标识：汉字转不带声调的拼音，其余字母数字保留，其它字符换成连字符。 */
export async function botKeyFromName(name: string): Promise<string> {
  if (!name.trim()) return ''
  // 拼音字典较大，只在新建表单里用到，按需加载。
  const { pinyin } = await import('pinyin-pro')
  const parts = pinyin(name, { toneType: 'none', type: 'array', nonZh: 'consecutive', v: true })
  let key = parts.join('').toLowerCase().replace(/[^a-z0-9_]+/g, '-').replace(/^[-_]+|[-_]+$/g, '')
  key = key.slice(0, BOT_KEY_MAX).replace(/[-_]+$/, '')
  if (key.length < 2) key = `bot-${key || Math.random().toString(36).slice(2, 6)}`
  return key
}
