import type { User } from '@/api/client'
import type { BotIn, Platform } from '@/api/types'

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
