import { call, http } from './client'
export interface WorkspaceInfo { directory: string; state: string; error?: string | null; phase?: string | null; memory_snapshot_at?: string | null }
export interface WorkspaceEntry { name: string; path: string; type: string; size: number }
export interface WorkspaceFile { content: string | null; data: string; size: number; hash: string; editable: boolean; eof: boolean }
export interface GitStatus { initialized: boolean; remote?: string; branch?: string; upstream?: string; ahead?: number | null; head?: { hash: string; subject: string; date: string } | null; files?: { path: string; status: string }[]; truncated?: boolean }
export interface GitDiff { path: string; diff: string; truncated: boolean }
export interface SwitchPreview { directory: string; exists: boolean; empty: boolean; owned: boolean; marked: boolean; source_online: boolean; shared: boolean; rebind?: boolean; memory_snapshot_at: string | null; active_tasks?: Record<string, number>; target_health?: string; target_health_detail?: string | null; reauthorize?: { skill_id: string; name: string }[]; reauthorize_console?: boolean; env?: 'off' | 'carry' | 'reinstall'; tier?: number | null; sessions?: { native: number; summary: number; text: number } | null }
export interface WorkspaceArchive { id: string; path: string; kind: 'file' | 'tar'; size: number; archived_at: string; expires_at: string; url: string }
export interface StaleWorktree { name: string; idle_days: number; bytes: number }
export interface WorkspaceMeasurement { bytes: number; files: number; parts: Record<string, number>; transfer_files: number; transfer_bytes: number; worktrees: { count: number; stale: number; stale_bytes: number; items: StaleWorktree[] }; partial: boolean; disk: { total?: number | null; free?: number | null } }
export type UsageWarning = 'over_direct' | 'over_relay' | 'near_relay' | 'stale_worktrees' | 'partial'
export interface WorkspaceUsageView { working_dir: string; measured_at: string; usage: WorkspaceMeasurement; warnings: UsageWarning[] }
export interface SwitchLimits { relay: { files: number; bytes: number }; direct: { files: number; bytes: number } }
export interface WorkspaceCopy { id: string; bot_id: string; bot_key: string; bot_name: string; relay_server_id: string; relay_name: string; working_dir: string; stage: 'found' | 'full' | 'slim'; source: 'switch' | 'manual' | 'node'; left_at: string | null; size_bytes: number | null; next_step: 'slim' | 'remove' | null; next_at: string | null; error_code: string | null }
export interface BotWorkspaceUsage { usage: WorkspaceUsageView | null; limits: SwitchLimits; copies: WorkspaceCopy[] }
export interface FleetUsageItem extends WorkspaceUsageView { bot_id: string; bot_key: string; bot_name: string; relay_name: string }
export interface WorkspaceCopies { items: WorkspaceCopy[]; enabled: boolean; slim_after_days: number; remove_after_days: number }
const base = (id: string) => `/api/admin/bots/${id}/workspace`
export const workspace = {
  get: (id: string) => call<WorkspaceInfo>(http.get(base(id))),
  list: (id: string, path = '') => call<{ entries: WorkspaceEntry[]; truncated?: boolean }>(http.get(`${base(id)}/files`, { params: { path } })),
  read: (id: string, path: string, offset = 0) => call<WorkspaceFile>(http.get(`${base(id)}/file`, { params: { path, offset, length: 262144 } })),
  write: (id: string, body: { path: string; content: string; expected_hash: string }) => call<{ hash: string }>(http.put(`${base(id)}/file`, body)),
  initialize: (id: string) => call<WorkspaceInfo>(http.post(`${base(id)}/initialize`, {}, { timeout: 300000 })),
  gitStatus: (id: string) => call<GitStatus>(http.get(`${base(id)}/git/status`)),
  gitDiff: (id: string, path: string) => call<GitDiff>(http.get(`${base(id)}/git/diff`, { params: { path } })),
  archives: (id: string) => call<{ items: WorkspaceArchive[] }>(http.get(`${base(id)}/archives`)),
  usage: (id: string) => call<BotWorkspaceUsage>(http.get(`${base(id)}/usage`)),
  preview: (id: string, relay_server_id: string, target_directory: string, signal?: AbortSignal) => call<SwitchPreview>(http.post(`${base(id)}/switch-preview`, { relay_server_id, target_directory }, { signal })),
}
/** 全部员工的占用与换走之后留在节点上的旧副本（平台管理员）。 */
export const workspaceFleet = {
  usage: () => call<{ items: FleetUsageItem[]; limits: SwitchLimits }>(http.get('/api/admin/workspace-usage')),
  copies: () => call<WorkspaceCopies>(http.get('/api/admin/workspace-copies')),
  confirm: (id: string, left_at?: string) => call<{ id: string; stage: string; left_at: string }>(http.post(`/api/admin/workspace-copies/${id}/confirm`, left_at ? { left_at } : {})),
  drop: (id: string) => call<{ id: string }>(http.delete(`/api/admin/workspace-copies/${id}`)),
}
