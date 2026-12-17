import { call, http } from '@/api/client'

/** 平台管理员看到的一位助理：只有元数据，没有任何内容。 */
export interface AssistantRow {
  bot_id: string
  state: 'provisioning' | 'active' | 'deprovisioning' | 'deprovisioned' | null
  enabled: boolean
  created_at: string | null
  owner: { id: string; login_name: string | null; display_name: string }
  relay: { id: string; name: string } | null
  node: { id: string; name: string; online: boolean } | null
  lifecycle: { action: string; step: string; trigger: string; error_code: string | null } | null
  /** 此刻是否在班：记录启用、开通好且在工作时段内（含「上班」「下班」的临时切换）。 */
  on_shift: boolean
  /** 还没有设置行的助理是 null。 */
  cold_start: {
    state: 'pending' | 'in_progress' | 'done'
    step: string | null
    outcome: string | null
    started_at: string | null
    done_at: string | null
  } | null
  directories_pending_removal: number
  watch: { state: string; last_ok_at: string | null; last_error: string | null } | null
  turns: { today: number; budget: number } | null
  inbox_pending: number
  jobs_active: number
  /** 最近一次非所有者访问这位助理个人内容的时间（管理命令等）；从来没有是 null。只有时间。 */
  last_non_owner_access_at: string | null
}

export interface ExtensionTool { name: string; access: 'read' | 'write' }
export interface ReviewedTool extends ExtensionTool {
  schema_digest?: string
  inputSchema?: Record<string, unknown>
  readOnlyHint?: boolean | null
  destructiveHint?: boolean | null
}
interface ExtensionPolicy { background: boolean; tools: ExtensionTool[] }
interface ExtensionSource { skill_id: string | null; system_key: string | null; revision: number }
interface SkillCredentials {
  user_env_vars: string[]
  bindings?: Record<string, string>
}
interface SkillOptions extends SkillCredentials {
  env_groups: string[]
  selectable_env_groups: string[]
  required_vars: string[]
  data_sources: string[]
  default_data_source: string | null
}
interface SkillSelection { selected_env_groups: string[]; data_source: string | null }
export interface ReleaseConfig extends SkillSelection, SkillCredentials {
  env_groups: string[]
  entrypoints: string[]
}
interface ExtensionRelease extends ExtensionPolicy { id: string; digest: string; size: number; tools: ReviewedTool[]; config?: ReleaseConfig }
export interface ExtensionPreview extends ExtensionRelease { files: string[] }
export interface ExtensionTarget extends ExtensionSource {
  name: string
  kind: 'git' | 'pool' | 'system'
  config?: SkillOptions
  problem: string | null
  can_revoke?: boolean
  release: (ExtensionRelease & { valid: boolean }) | null
}

const root = '/api/admin/assistants'
const extensions = `${root}/extensions`
export const assistantsAdmin = {
  list: () => call<{ items: AssistantRow[] }>(http.get(root)),
  extensions: () => call<{ targets: ExtensionTarget[] }>(http.get(extensions)),
  // 预览 Git 技能需要等服务端拉取仓库，克隆本身最长可用 180 秒。
  prepare: (body: ExtensionSource & ExtensionPolicy & Partial<SkillSelection>) => call<ExtensionPreview>(http.post(`${extensions}/prepare`, body, { timeout: 200000 })),
  publish: (id: string, digest: string, approval?: { entrypoints: string[]; allow_shared: boolean }) => call<unknown>(http.put(`${extensions}/${id}`, { digest, ...approval })),
  revoke: (id: string) => call<unknown>(http.delete(`${extensions}/${id}`)),
  /** 停用不可撤销：调用前必须已经二次确认。 */
  deprovision: (botId: string) => call<{ bot_id: string; state: string }>(http.post(`${root}/${botId}/deprovision`, { confirm: true })),
}
