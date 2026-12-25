<script setup lang="ts">
import { errorMessage } from '@/utils/errors'
import { computed, onMounted, onUnmounted, reactive, ref } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { MoreFilled, Refresh, WarningFilled } from '@element-plus/icons-vue'
import { useI18n } from 'vue-i18n'
import { runtimeNodes, type RuntimeNode, type InstallInput, type InstallLink } from '@/api/runtimeNodes'
import { relays, teams } from '@/api/admin'
import { modelProviders } from '@/api/modelProviders'
import type { TeamOut, RelayOut, Visibility, ModelProviderOut } from '@/api/types'
import { useAuthStore } from '@/stores/auth'
import ProviderBadge from '@/components/ProviderBadge.vue'
import RelayLiveStatus from '@/components/RelayLiveStatus.vue'
import CompactQuota from '@/components/CompactQuota.vue'
import RuntimeDeviceIcon from '@/components/RuntimeDeviceIcon.vue'
import RuntimeTelemetry from '@/components/RuntimeTelemetry.vue'
import { quotaWindows as observedQuotaWindows, modelHealth } from '@/utils/runtimeTelemetry'
import CatalogPanel from '@/views/CatalogPanel.vue'
import RuntimeSeatsDialog from '@/components/RuntimeSeatsDialog.vue'
import RuntimeBotsDialog from '@/components/RuntimeBotsDialog.vue'
import RuntimeEvacuateDialog from '@/components/RuntimeEvacuateDialog.vue'
import RuntimeRebalanceDialog from '@/components/RuntimeRebalanceDialog.vue'
import WorkspaceUsageDialog from '@/components/WorkspaceUsageDialog.vue'
import RuntimeProviderPanel from '@/components/RuntimeProviderPanel.vue'
import RuntimeProviderBindings from '@/components/RuntimeProviderBindings.vue'
import RuntimeAccountStats from '@/components/RuntimeAccountStats.vue'
import LoadState from '@/components/LoadState.vue'
import { formatDateTime } from '@/utils/format'
import { BACKENDS, providerLabel, hasValidProviderBinding } from '@/utils/models'
const { t } = useI18n()
const auth = useAuthStore()
const canManage = computed(() => ['ai_committee', 'platform_admin'].includes(auth.user?.role ?? ''))
/** 普通成员只能管自己注册的节点；有一行能管就显示操作列。 */
const anyManaged = computed(() => canManage.value || nodes.value.some(n => n.can_manage))
/** 仅管理员可见只给管理员选；普通成员在公开与私有之间选。 */
const visibilityOptions = computed<Visibility[]>(() => canManage.value ? ['all', 'private', 'admins'] : ['all', 'private'])
const seatNodeId = ref('')
const seatNode = computed(() => nodes.value.find(n => n.id === seatNodeId.value))
/** 正在迁出员工的节点（打开迁出对话框）。 */
const evacuateNodeId = ref('')
const evacuateNode = computed(() => nodes.value.find(n => n.id === evacuateNodeId.value))
/** 按剩余额度重新分配运行时的对话框（平台管理员与 AI 委员会）。 */
const rebalanceOpen = ref(false)
const usageOpen = ref(false)
const boundBots = (node: RuntimeNode) => node.backends.reduce((sum, backend) => sum + backend.bot_count, 0)
/** 点「员工数」打开的绑定员工与用量弹框。 */
const botsTarget = ref<{ relayIds: string[]; title: string } | null>(null)
const nodes = ref<RuntimeNode[]>([])
const teamList = ref<TeamOut[]>([])
/** 管理员可选的启用中外部模型供应商；供节点展开后的实例绑定区块选择。 */
const externalProviders = ref<ModelProviderOut[]>([])
const query = ref('')
const tab = ref('nodes')
const loading = ref(false)
/** 最近一次拉列表失败的原因；下一次成功后清空。有值时不显示「还没有节点」的空态。 */
const loadError = ref('')
const creating = ref(false)
const dialog = ref(false)
const editDialog = ref(false)
const editId = ref('')
const editForm = reactive({ name: '', workspace_root: '', team_id: null as string | null, visibility: 'all' as Visibility })
const editingNode = computed(() => nodes.value.find(n => n.id === editId.value))
const rootEditable = computed(() => !!editingNode.value?.root_edit_supported && editingNode.value?.root_change?.status !== 'pending')
const saving = ref(false)
function openEdit(node: RuntimeNode) {
  editId.value = node.id
  editForm.name = node.name
  editForm.workspace_root = node.workspace_root ?? ''
  editForm.team_id = node.team_id
  editForm.visibility = node.visibility
  editDialog.value = true
}
/** 只提交有变化的字段；团队清空即改回公共池（team_id: null）。 */
async function saveEdit() {
  const name = editForm.name.trim()
  if (!name || name.length > 100 || saving.value) return
  const node = nodes.value.find(n => n.id === editId.value)
  const teamId = editForm.team_id || null
  const body: { name?: string; workspace_root?: string; team_id?: string | null; visibility?: Visibility } = {}
  const root = editForm.workspace_root.trim()
  if (root !== (node?.workspace_root ?? '')) {
    if (!rootEditable.value || !root.startsWith('/') || root === '/' || root.split('/').includes('..')) {
      ElMessage.error(t('runtimeNodes.rootEditHint')); return
    }
    body.workspace_root = root
  }
  if (name !== node?.name) body.name = name
  if (teamId !== (node?.team_id ?? null)) body.team_id = teamId
  if (editForm.visibility !== node?.visibility) body.visibility = editForm.visibility
  if (!Object.keys(body).length) { editDialog.value = false; return }
  saving.value = true
  try {
    await runtimeNodes.patch(editId.value, body)
    editDialog.value = false
    if (body.workspace_root) ElMessage.info(t('runtimeNodes.rootPending'))
    else ElMessage.success(t('common.saved'))
    await refresh()
  } catch (error) { ElMessage.error(errorMessage(error)) }
  finally { saving.value = false }
}
const generated = ref<InstallLink | null>(null)
const form = reactive({ name: '', workspace_root: '/home/ai', team_id: null as string | null, visibility: 'all' as Visibility,
  options: { control_proxy: '', environment: 'auto', proxy: '', ca_pem: '', claude_path: '', codex_path: '', git_hosts: ['github.com'], max_concurrent: 10 } })
const CA_PEM_MAX_BYTES = 64 * 1024
const CA_PEM_RE = /-----BEGIN CERTIFICATE-----[\s\S]+?-----END CERTIFICATE-----/
/** 私有 CA 证书即时校验：留空合法（不传该键）；填了就必须是 PEM 证书且不超过 64 KB。 */
const caPemError = computed(() => {
  const pem = form.options.ca_pem.trim()
  if (!pem) return ''
  if (new TextEncoder().encode(pem).length > CA_PEM_MAX_BYTES) return t('runtimeNodes.caPemTooLarge')
  return CA_PEM_RE.test(pem) ? '' : t('runtimeNodes.caPemInvalid')
})
function installPayload(): InstallInput {
  const { ca_pem, ...options } = form.options
  const pem = ca_pem.trim()
  return { ...form, options: pem ? { ...options, ca_pem: pem } : options }
}
/** 有实例在个人助理池里的节点单独放一个标签页：只给个人助理用，AI 员工选不到，混在运行时列表里会被误认为可用。 */
const isAssistantNode = (node: RuntimeNode) => node.backends.some(b => b.assistant_pool)
const filtered = computed(() => nodes.value
  .filter(n => isAssistantNode(n) === (tab.value === 'assistants'))
  .filter(n => `${n.name} ${n.hostname} ${n.username} ${n.ip ?? ''} ${n.workspace_root}`.toLowerCase().includes(query.value.toLowerCase()))
  .sort((a, b) => a.name.localeCompare(b.name, undefined, { numeric: true, sensitivity: 'base' })))
let timer: ReturnType<typeof setInterval> | undefined
let fetching: Promise<RuntimeNode[]> | undefined
/** 按 id 把新数据写进已有行对象：行不重建，展开的详情和其中的组件保持原状，只有变化的字段重绘。 */
function mergeNodes(next: RuntimeNode[]) {
  const current = new Map(nodes.value.map(n => [n.id, n]))
  nodes.value = next.map((n) => {
    const old = current.get(n.id)
    if (!old) return n
    for (const key of Object.keys(old)) if (!(key in n)) delete (old as Record<string, unknown>)[key]
    return Object.assign(old, n)
  })
}
/** 定时刷新是静默的：不盖加载遮罩、不弹错误，避免表格每 10 秒闪一下；失败原因留在列表上方，旧数据不清。 */
async function refresh(silent = false) {
  if (fetching) return
  fetching = runtimeNodes.list()
  if (!silent) loading.value = true
  try {
    mergeNodes(await fetching)
    loadError.value = ''
  } catch (error) {
    loadError.value = errorMessage(error)
    if (!silent) ElMessage.error(loadError.value)
  } finally { fetching = undefined; loading.value = false }
}
/** 正在提交启停/排空的节点：提交期间禁用该行开关，避免连点。 */
const pendingId = ref('')
async function update(node: RuntimeNode, body: { is_active?: boolean; draining?: boolean }) {
  if (pendingId.value) return
  pendingId.value = node.id
  try { await runtimeNodes.patch(node.id, body); await refresh() }
  catch (error) { ElMessage.error(errorMessage(error)) }
  finally { pendingId.value = '' }
}
async function confirmed(message: string, title: string, danger = false): Promise<boolean> {
  try {
    await ElMessageBox.confirm(message, title, { type: 'warning', confirmButtonText: danger ? t('common.delete') : t('common.confirm'), cancelButtonText: t('common.cancel'), confirmButtonClass: danger ? 'el-button--danger' : undefined })
    return true
  } catch {
    return false
  }
}
/** 停用会把该节点下全部运行时置为停用并取消所有未完成的调用，必须先确认；重新启用不需要。 */
async function toggleActive(node: RuntimeNode) {
  if (node.is_active && !(await confirmed(t('runtimeNodes.disableConfirm', { name: node.name }), t('runtimeNodes.disableTitle')))) return
  await update(node, { is_active: !node.is_active })
}
/** 排空只停止接收新调用，进行中的会跑完；恢复接单不需要确认。 */
async function toggleDrain(node: RuntimeNode) {
  if (!node.draining && !(await confirmed(t('runtimeNodes.drainConfirm', { name: node.name }), t('runtimeNodes.drain')))) return
  await update(node, { draining: !node.draining })
}
/** 仍有 AI 员工绑定时直接提示先切换运行时（服务端还会核对迁移中的员工）；删除不可恢复，必须确认。 */
async function remove(node: RuntimeNode) {
  if (pendingId.value) return
  const inUse = node.backends.reduce((sum, backend) => sum + backend.bot_count, 0)
  if (inUse) { ElMessage.warning(t('runtimeNodes.deleteInUse', { n: inUse, name: node.name })); return }
  if (!(await confirmed(t('runtimeNodes.deleteConfirm', { name: node.name }), t('runtimeNodes.deleteTitle'), true))) return
  pendingId.value = node.id
  try {
    await runtimeNodes.remove(node.id)
    nodes.value = nodes.value.filter(n => n.id !== node.id)
    ElMessage.success(t('common.deleted'))
    await refresh()
  } catch (error) { ElMessage.error(errorMessage(error)) }
  finally { pendingId.value = '' }
}
/** 「更多」菜单的各项。 */
function onCommand(node: RuntimeNode, cmd: string) {
  if (cmd === 'edit') openEdit(node)
  else if (cmd === 'seats') seatNodeId.value = node.id
  else if (cmd === 'evacuate') evacuateNodeId.value = node.id
  else if (cmd === 'drain') void toggleDrain(node)
  else if (cmd === 'toggle') void toggleActive(node)
  else if (cmd === 'delete') void remove(node)
}
async function create() {
  if (!form.workspace_root.startsWith('/') || form.workspace_root === '/') {
    ElMessage.warning(t('runtimeNodes.rootRequired')); return
  }
  if (caPemError.value) { ElMessage.warning(caPemError.value); return }
  creating.value = true
  try { generated.value = await runtimeNodes.createLink(installPayload()); await refresh() }
  catch (error) { ElMessage.error(errorMessage(error)) }
  finally { creating.value = false }
}
async function copy() {
  try { await navigator.clipboard.writeText(generated.value?.command ?? ''); ElMessage.success(t('common.copied')); dialog.value = false }
  catch { ElMessage.info(t('runtimeNodes.copyManually')) }
}
async function probe(row: RelayOut) {
  try { await relays.probe(row.id); await refresh() }
  catch (error) { ElMessage.error(errorMessage(error)) }
}
const checkingLogin = reactive(new Set<string>())
function canRefreshLogin(node: RuntimeNode, provider: string) {
  const cap = node.capabilities[provider]
  return canManage.value && node.online && node.is_active && cap?.installed && cap.login_refresh_v1 &&
    (cap.login === 'required' || authFailed(node, provider))
}
async function refreshLogin(node: RuntimeNode, provider: string) {
  const key = node.id + provider
  if (checkingLogin.has(key)) return
  checkingLogin.add(key)
  try {
    await runtimeNodes.refreshLogin(node.id, provider)
  } catch (error) {
    ElMessage.error(errorMessage(error))
  } finally {
    // 若轮询已经在途，等旧结果落下后再读取操作结果。
    await fetching?.catch(() => undefined)
    await refresh(true)
    checkingLogin.delete(key)
  }
}
function capabilityState(node: RuntimeNode, provider: string) {
  const cap = node.capabilities[provider]
  if (!cap?.installed) return t('runtimeNodes.notInstalled')
  if (!node.online) return t('runtimeNodes.offline')
  if (cap.login === 'ready' && authFailed(node, provider)) return t('runtimeNodes.login.failed')
  if (cap.login !== 'ready' && cap.custom_provider_v1 === true && hasValidProviderBinding(backendOf(node, provider))) {
    return t('runtimeBindings.externalOnly')
  }
  return t(`runtimeNodes.login.${cap.login}`)
}
/** 装了 Claude、心跳却没声明后台阶段：后台任务仍由 CLI 等 10 分钟后停掉，提示升级驱动。 */
function needsBackgroundUpgrade(node: RuntimeNode, provider: string) {
  const cap = node.capabilities[provider]
  return provider === 'claude' && !!cap?.installed && cap.claude_background_sessions_v1 !== true
}
/** 本地凭据还在（auth status 报已登录），但推理检查被拒：账号已被停用、令牌已吊销等。 */
function backendOf(node: RuntimeNode, provider: string) {
  return node.backends.find(b => b.model_provider === provider)
}
function authFailed(node: RuntimeNode, provider: string) {
  const backend = backendOf(node, provider)
  return modelHealth(backend?.model_health) === 'auth_fail' || backend?.health_status === 'auth_fail'
}
/** 没登录订阅账号、但已有有效外部供应商绑定的实例（纯外部 API 节点）：照常展示模型并可选。 */
function externalOnly(node: RuntimeNode, provider: string) {
  const cap = node.capabilities[provider]
  const backend = backendOf(node, provider)
  return !!cap?.installed && cap.custom_provider_v1 === true && node.online && !!backend
    && cap.login !== 'ready' && hasValidProviderBinding(backend)
}
/** 版本号只留数字部分：列头已标明是哪个 CLI，「2.1.310 (Claude Code)」「codex-cli 0.164.0」不用再重复。 */
function shortVersion(version?: string | null) {
  return version?.match(/\d+(?:\.\d+)+\S*/)?.[0] ?? version
}
/** 在线、已登录且推理检查没被拒：第一行直接显示账号。 */
function loginReady(node: RuntimeNode, provider: string) {
  const cap = node.capabilities[provider]
  return !!cap?.installed && node.online && cap.login === 'ready' && !authFailed(node, provider)
}
/** 当前席位被管理员暂停了服务：账号前的小绿点变红。 */
function activeSeatPaused(node: RuntimeNode, provider: string) {
  return !!node.capabilities[provider]?.seats?.some(s => s.active && s.paused)
}
/** 手机上不列没装的运行时和公共池这类默认值，免得每台都多出几行。 */
function cardCellClass({ row, column }: { row: RuntimeNode; column: { columnKey?: string } }) {
  if (!column.columnKey) return ''
  const shown = column.columnKey === 'team' ? row.team_name : row.capabilities[column.columnKey]?.installed
  return shown ? '' : 'cm-off'
}
/** 展开行里的各 CLI 版本：「Claude Code 2.1.310 · Codex / GPT 0.164.0」。 */
function cliVersions(node: RuntimeNode) {
  return BACKENDS.filter(p => node.capabilities[p]?.installed && node.capabilities[p]?.version)
    .map(p => `${providerLabel(p)} ${shortVersion(node.capabilities[p].version)}`).join(' · ')
}
/** 列表里直接展示的额度窗口：未安装、未登录、认证失败或没采到用量的窗口不展示（认证失败时库里是失效前的旧值）。 */
function quotaWindows(node: RuntimeNode, provider: string) {
  const cap = node.capabilities[provider]
  const backend = node.backends.find(b => b.model_provider === provider)
  if (!backend || !cap?.installed || cap.login === 'required' || authFailed(node, provider)) return []
  return observedQuotaWindows(backend, provider)
}
// 与安装链接的校验一致：写成 URL 或带路径的条目永远匹配不到仓库主机。
const GIT_HOST_RE = /^[A-Za-z0-9][A-Za-z0-9.-]{0,252}$/
function invalidGitHosts(node: RuntimeNode) {
  return (node.git_hosts ?? []).filter(host => !GIT_HOST_RE.test(host))
}
onMounted(async () => {
  // 先设定时器再等列表：列表没回来就离开页面时，也清得掉。
  timer = setInterval(() => { void refresh(true) }, 10000)
  await refresh()
  if (canManage.value) {
    try { teamList.value = await teams.list() } catch { /* node list remains usable */ }
    try { externalProviders.value = await modelProviders.list() } catch { /* bindings stay read-only until providers load */ }
  }
})
onUnmounted(() => { if (timer) clearInterval(timer) })
</script>
<template>
  <div class="runtime-nodes-view">
    <header class="page-header">
      <div>
        <h2>{{ t('runtimeNodes.title') }}</h2><p class="cm-page-intro">
          {{ t('runtimeNodes.intro') }}
        </p>
      </div>
      <div class="header-actions">
        <el-button
          v-if="canManage"
          data-test="rebalance-runtimes"
          @click="rebalanceOpen = true"
        >
          {{ t('runtimeRebalance.action') }}
        </el-button>
        <el-button
          v-if="canManage"
          data-test="workspace-usage"
          @click="usageOpen = true"
        >
          {{ t('workspaceFiles.fleetAction') }}
        </el-button>
        <el-button
          type="primary"
          data-test="install-runtime"
          @click="dialog = true; generated = null"
        >
          {{ t('runtimeNodes.install') }}
        </el-button>
      </div>
    </header>
    <div class="tabs-bar">
      <RuntimeAccountStats
        class="tabs-stats"
        :nodes="nodes"
      />
      <el-tabs v-model="tab">
        <el-tab-pane
          :label="t('runtimeNodes.nodes')"
          name="nodes"
        />
        <el-tab-pane
          :label="t('runtimeProviders.tab')"
          name="providers"
          lazy
        >
          <RuntimeProviderPanel :nodes="nodes" />
        </el-tab-pane>
        <el-tab-pane
          :label="t('runtimeNodes.assistantTab')"
          name="assistants"
        />
        <el-tab-pane
          :label="t('relays.tabCatalog')"
          name="catalog"
        >
          <CatalogPanel />
        </el-tab-pane>
      </el-tabs>
    </div>
    <!-- 运行时与个人助理运行时两个标签页共用这一张表，按标签页筛节点。 -->
    <template v-if="tab === 'nodes' || tab === 'assistants'">
      <p
        v-if="tab === 'assistants'"
        class="cm-page-intro"
        data-test="assistant-runtime-intro"
      >
        {{ t('runtimeNodes.assistantIntro') }}
      </p>
      <div class="toolbar">
        <el-input
          v-model="query"
          clearable
          :placeholder="t('runtimeNodes.search')"
        /><el-button @click="refresh()">
          {{ t('common.refresh') }}
        </el-button>
      </div>
      <LoadState
        :error="loadError"
        @retry="refresh()"
      />
      <el-empty
        v-if="!nodes.length && !loading && !loadError"
        :description="t('runtimeNodes.empty')"
      >
        <el-button
          type="primary"
          @click="dialog = true; generated = null"
        >
          {{ t('runtimeNodes.install') }}
        </el-button>
      </el-empty>
      <div
        v-else-if="nodes.length || loading"
        class="table-scroll"
      >
        <el-table
          v-loading="loading"
          :data="filtered"
          row-key="id"
          size="small"
          class="node-table cm-list"
          :cell-class-name="cardCellClass"
        >
          <el-table-column
            type="expand"
            class-name="cm-r1"
          >
            <template #default="{ row }: { row: RuntimeNode }">
              <div class="node-detail">
                <p>{{ t('runtimeNodes.workspace') }}: <code>{{ row.workspace_root }}</code></p>
                <p
                  v-if="row.root_change?.status === 'pending'"
                  role="status"
                >
                  {{ t('runtimeNodes.rootPending') }}: <code>{{ row.root_change.path }}</code>
                </p>
                <p
                  v-if="row.root_change?.status === 'failed'"
                  role="alert"
                >
                  {{ t('runtimeNodes.rootFailed') }}: <code>{{ row.root_change.path }}</code>
                </p>
                <p>{{ t('runtimeNodes.version') }}: {{ row.version }} · {{ t('runtimeNodes.service') }}: {{ row.service_status }} · {{ t('runtimeNodes.heartbeat') }}: {{ formatDateTime(row.heartbeat_at) }}</p>
                <p>
                  {{ t('runtimeNodes.platformLabel') }}: {{ row.platform }} / {{ row.architecture }} / {{ row.environment }}<template v-if="row.owner_name">
                    · {{ t('runtimeNodes.owner') }}: {{ row.owner_name }}
                  </template>
                </p>
                <p
                  v-if="cliVersions(row)"
                  data-test="runtime-cli-versions"
                >
                  {{ t('runtimeNodes.cliVersions') }}: {{ cliVersions(row) }}
                </p>
                <div
                  class="git-hosts"
                  data-test="runtime-git-hosts"
                >
                  <span>{{ t('runtimeNodes.gitHosts') }}:</span>
                  <span v-if="row.git_hosts == null">{{ t('runtimeNodes.nodeGitHostsUnknown') }}</span>
                  <span v-else-if="!row.git_hosts.length">{{ t('runtimeNodes.nodeGitHostsEmpty') }}</span>
                  <template v-else>
                    <el-tag
                      v-for="host in row.git_hosts"
                      :key="host"
                      size="small"
                      :type="invalidGitHosts(row).includes(host) ? 'danger' : 'info'"
                    >
                      {{ host }}
                    </el-tag>
                  </template>
                  <small
                    v-if="invalidGitHosts(row).length"
                    class="git-hosts-invalid"
                  >{{ t('runtimeNodes.nodeGitHostsInvalid', { hosts: invalidGitHosts(row).join(', ') }) }}</small>
                  <small class="git-hosts-hint">{{ t('runtimeNodes.nodeGitHostsHint') }}</small>
                </div>
                <div
                  class="node-proxy"
                  data-test="runtime-proxy"
                >
                  <span>{{ t('runtimeNodes.nodeProxy') }}:</span>
                  <span v-if="row.proxy == null">{{ t('runtimeNodes.nodeProxyUnknown') }}</span>
                  <template v-else-if="row.proxy.source === 'none'">
                    <el-tag
                      size="small"
                      type="warning"
                    >
                      {{ t('runtimeNodes.nodeProxyNone') }}
                    </el-tag>
                    <small class="node-proxy-risk">{{ t('runtimeNodes.nodeProxyNoneHint') }}</small>
                  </template>
                  <template v-else>
                    <el-tag size="small">
                      {{ t(row.proxy.source === 'coreman' ? 'runtimeNodes.nodeProxyCoreman' : 'runtimeNodes.nodeProxyEnv') }}
                    </el-tag>
                    <el-tag
                      size="small"
                      type="info"
                    >
                      {{ row.proxy.url }}
                    </el-tag>
                  </template>
                  <small
                    v-if="row.proxy?.pending"
                    class="node-proxy-risk"
                  >{{ t('runtimeNodes.nodeProxyPending') }}</small>
                  <small class="git-hosts-hint">{{ t('runtimeNodes.nodeProxyHint') }}</small>
                </div>
                <el-alert
                  v-if="['supervised', 'systemd-user-session'].includes(row.service_status)"
                  type="warning"
                  :closable="false"
                  :title="t(row.service_status === 'supervised' ? 'runtimeNodes.supervised' : 'runtimeNodes.sessionService')"
                />
                <div
                  v-for="backend in row.backends"
                  :key="backend.id"
                  class="backend-detail"
                >
                  <ProviderBadge :provider="backend.model_provider" /><RuntimeTelemetry :backend="backend" />
                  <span>{{ t('runtimeNodes.bots') }}: <el-button
                    link
                    type="primary"
                    :title="t('runtimeBots.open')"
                    data-test="runtime-bot-count"
                    @click="botsTarget = { relayIds: [backend.id], title: `${row.name} · ${providerLabel(backend.model_provider)}` }"
                  >{{ backend.bot_count }}</el-button></span>
                  <RelayLiveStatus
                    v-if="canManage && row.online && row.is_active"
                    :relay-id="backend.id"
                    :name="backend.name"
                  />
                  <el-button
                    v-if="canManage"
                    size="small"
                    :disabled="!row.online || !row.is_active"
                    @click="probe(backend)"
                  >
                    {{ t('relays.probe') }}
                  </el-button>
                  <div class="backend-models">
                    {{ backend.effective_models.join(', ') || t('runtimeNodes.noModels') }}
                  </div>
                  <small>{{ row.capabilities[backend.model_provider]?.detail || backend.health_detail }}</small>
                  <RuntimeProviderBindings
                    v-if="canManage && (row.capabilities[backend.model_provider]?.installed || (backend.provider_bindings?.length ?? 0) > 0)"
                    :backend="backend"
                    :node="row"
                    :providers="externalProviders"
                    @changed="refresh(true)"
                  />
                </div>
              </div>
            </template>
          </el-table-column>
          <el-table-column
            class-name="cm-r1 cm-grow node-name"
            :label="t('runtimeNodes.nodes')"
            min-width="190"
          >
            <template #default="{ row }: { row: RuntimeNode }">
              <div class="one-line">
                <RuntimeDeviceIcon :name="row.name" /><strong class="ellipsis">{{ row.name }}</strong><el-tag
                  v-if="row.visibility !== 'all'"
                  size="small"
                  type="warning"
                  data-test="runtime-visibility"
                >
                  {{ t(row.visibility === 'private' ? 'runtimeNodes.visibilityPrivate' : 'runtimeNodes.visibilityAdmins') }}
                </el-tag>
              </div>
              <div
                class="muted ellipsis"
                :title="`${row.username}@${row.hostname}${row.ip ? ` · ${row.ip}` : ''}`"
              >
                {{ row.username }}@{{ row.hostname }}<template v-if="row.ip">
                  · {{ row.ip }}
                </template>
              </div>
            </template>
          </el-table-column>
          <!-- 每个运行时一列，最多两行：第一行账号或状态，第二行额度；版本等细节在展开行里。 -->
          <el-table-column
            v-for="provider in BACKENDS"
            :key="provider"
            :column-key="provider"
            class-name="cm-r2 node-provider"
            min-width="185"
          >
            <template #header>
              <ProviderBadge :provider="provider" />
            </template>
            <template #default="{ row }: { row: RuntimeNode }">
              <div class="one-line">
                <ProviderBadge
                  :provider="provider"
                  class="cell-provider"
                /><span
                  v-if="row.online && authFailed(row, provider) && !externalOnly(row, provider)"
                  class="auth-failed"
                >{{ capabilityState(row, provider) }}<el-popover
                  trigger="hover"
                  placement="bottom-start"
                  :width="340"
                  :show-after="80"
                >
                  <template #reference>
                    <button
                      type="button"
                      class="auth-fail-mark"
                      :aria-label="t('runtimeNodes.login.failedShowReason')"
                      data-test="auth-fail-mark"
                    >
                      <el-icon><WarningFilled /></el-icon>
                    </button>
                  </template>
                  <div
                    class="auth-fail-panel"
                    data-test="auth-detail"
                  >
                    <div class="auth-fail-head">
                      <el-icon class="auth-fail-icon"><WarningFilled /></el-icon>
                      <ProviderBadge :provider="provider" />
                      <span class="auth-fail-title">{{ t('runtimeNodes.login.failed') }}</span>
                    </div>
                    <div class="auth-fail-label">{{ t('runtimeNodes.login.failedReason') }}</div>
                    <pre class="auth-fail-reason">{{ backendOf(row, provider)?.health_detail || t('runtimeNodes.login.failedNoDetail') }}</pre>
                    <div
                      v-if="backendOf(row, provider)?.health_checked_at"
                      class="auth-fail-time"
                    >
                      {{ t('runtimeNodes.login.failedCheckedAt', { time: formatDateTime(backendOf(row, provider)?.health_checked_at) }) }}
                    </div>
                  </div>
                </el-popover></span><span
                  v-else-if="loginReady(row, provider) || externalOnly(row, provider)"
                  :class="['state-ok', 'ellipsis', { 'state-paused': activeSeatPaused(row, provider) }]"
                  :title="activeSeatPaused(row, provider) ? t('runtimeSeats.statePaused') : row.capabilities[provider]?.account || capabilityState(row, provider)"
                  :data-test="activeSeatPaused(row, provider) ? 'seat-paused-dot' : undefined"
                >{{ row.capabilities[provider]?.account || capabilityState(row, provider) }}</span><span
                  v-else
                  class="muted"
                >{{ capabilityState(row, provider) }}</span><el-button
                  v-if="canRefreshLogin(row, provider) || checkingLogin.has(row.id + provider)"
                  link
                  size="small"
                  :icon="Refresh"
                  :loading="checkingLogin.has(row.id + provider)"
                  :title="t('runtimeNodes.login.refreshLogin')"
                  :aria-label="t('runtimeNodes.login.refreshLogin')"
                  data-test="refresh-login"
                  @click.stop="refreshLogin(row, provider)"
                /><el-icon
                  v-if="needsBackgroundUpgrade(row, provider)"
                  class="upgrade-mark"
                  :title="t('runtimeNodes.backgroundUpgrade')"
                  data-test="background-upgrade"
                >
                  <WarningFilled />
                </el-icon>
              </div>
              <CompactQuota :windows="quotaWindows(row, provider)" />
            </template>
          </el-table-column>
          <el-table-column
            column-key="team"
            class-name="cm-r3 cm-sub"
            :label="t('runtimeNodes.team')"
            min-width="100"
          >
            <template #default="{ row }: { row: RuntimeNode }">
              {{ row.team_name ?? t('bots.publicPool') }}
            </template>
          </el-table-column>
          <el-table-column
            class-name="cm-r1 node-state"
            :label="t('runtimeNodes.state')"
            width="130"
          >
            <template #default="{ row }: { row: RuntimeNode }">
              <div class="one-line">
                <el-tag
                  size="small"
                  :type="!row.is_active ? 'info' : row.online ? 'success' : 'danger'"
                >
                  {{ !row.is_active ? t('common.disabled') : row.online ? t('runtimeNodes.online') : t('runtimeNodes.offline') }}
                </el-tag><el-tag
                  v-if="row.draining"
                  size="small"
                  type="warning"
                >
                  {{ t('runtimeNodes.draining') }}
                </el-tag>
              </div>
              <div
                v-if="row.max_concurrent != null && row.active_calls != null"
                class="muted"
                data-test="runtime-concurrency"
              >
                {{ t('runtimeNodes.concurrencyUsage', { n: row.active_calls, total: row.max_concurrent }) }}
              </div>
            </template>
          </el-table-column>
          <!-- 操作都收进「更多」，表格不用横向滚动。 -->
          <el-table-column
            v-if="anyManaged"
            class-name="cm-r1 node-more"
            width="64"
            align="center"
          >
            <template #default="{ row }: { row: RuntimeNode }">
              <el-dropdown
                v-if="row.can_manage"
                trigger="click"
                placement="bottom-end"
                :disabled="pendingId === row.id"
                @command="(cmd: string) => onCommand(row, cmd)"
              >
                <el-button
                  text
                  :icon="MoreFilled"
                  :aria-label="t('runtimeNodes.more')"
                  :loading="pendingId === row.id"
                  data-test="runtime-more"
                />
                <template #dropdown>
                  <el-dropdown-menu>
                    <el-dropdown-item
                      command="edit"
                      data-test="edit-runtime"
                    >
                      {{ t('common.edit') }}
                    </el-dropdown-item>
                    <el-dropdown-item
                      v-if="canManage"
                      command="seats"
                      data-test="runtime-seats"
                    >
                      {{ t('runtimeSeats.manage') }}
                    </el-dropdown-item>
                    <el-dropdown-item
                      v-if="canManage"
                      command="evacuate"
                      :disabled="!boundBots(row)"
                      data-test="evacuate-runtime"
                    >
                      {{ t('autoSwitch.evacuate.action') }}
                    </el-dropdown-item>
                    <el-dropdown-item
                      command="drain"
                      divided
                      data-test="drain-runtime"
                    >
                      {{ row.draining ? t('runtimeNodes.resume') : t('runtimeNodes.drain') }}
                    </el-dropdown-item>
                    <el-dropdown-item
                      command="toggle"
                      data-test="toggle-runtime"
                    >
                      {{ row.is_active ? t('runtimeNodes.disableTitle') : t('runtimeNodes.enable') }}
                    </el-dropdown-item>
                    <el-dropdown-item
                      command="delete"
                      class="danger-item"
                      data-test="delete-runtime"
                    >
                      {{ t('common.delete') }}
                    </el-dropdown-item>
                  </el-dropdown-menu>
                </template>
              </el-dropdown>
            </template>
          </el-table-column>
        </el-table>
      </div>
    </template>
    <RuntimeBotsDialog
      v-if="botsTarget"
      :visible="!!botsTarget"
      :relay-ids="botsTarget.relayIds"
      :title="botsTarget.title"
      @update:visible="botsTarget = $event ? botsTarget : null"
    />
    <RuntimeSeatsDialog
      v-if="seatNode"
      :node="seatNode"
      :visible="!!seatNode"
      @update:visible="seatNodeId = $event ? seatNodeId : ''"
      @changed="refresh(true)"
    />
    <WorkspaceUsageDialog
      v-if="usageOpen"
      v-model:visible="usageOpen"
    />
    <RuntimeRebalanceDialog
      v-if="rebalanceOpen"
      v-model:visible="rebalanceOpen"
      @changed="refresh(true)"
    />
    <RuntimeEvacuateDialog
      v-if="evacuateNode"
      :node="evacuateNode"
      :visible="!!evacuateNode"
      @update:visible="evacuateNodeId = $event ? evacuateNodeId : ''"
      @changed="refresh(true)"
    />
    <el-dialog
      v-model="editDialog"
      :title="t('runtimeNodes.edit')"
      width="min(460px, 95vw)"
      :close-on-click-modal="false"
      :close-on-press-escape="!saving"
      :show-close="!saving"
      destroy-on-close
    >
      <el-form
        label-position="top"
        @submit.prevent="saveEdit"
      >
        <el-form-item
          :label="t('runtimeNodes.name')"
          required
        >
          <el-input
            v-model="editForm.name"
            data-test="runtime-name"
            maxlength="100"
            show-word-limit
            :disabled="saving"
          />
          <p class="muted field-hint">
            {{ t('runtimeNodes.renameHint') }}
          </p>
        </el-form-item>
        <el-form-item
          :label="t('runtimeNodes.workspace')"
          required
        >
          <el-input
            v-model="editForm.workspace_root"
            data-test="runtime-root"
            maxlength="400"
            :disabled="saving || !rootEditable"
          />
          <p class="muted field-hint">
            {{ t('runtimeNodes.rootEditHint') }}
          </p>
          <p
            v-if="!editingNode?.root_edit_supported"
            class="muted field-hint"
          >
            {{ t('runtimeNodes.rootUpgrade') }}
          </p>
          <p
            v-if="editingNode?.root_change?.status === 'pending'"
            class="muted field-hint"
          >
            {{ t('runtimeNodes.rootPending') }}
          </p>
        </el-form-item>
        <el-form-item :label="t('runtimeNodes.visibility')">
          <el-radio-group
            v-model="editForm.visibility"
            :disabled="saving"
            data-test="runtime-edit-visibility"
          >
            <el-radio
              v-for="item in visibilityOptions"
              :key="item"
              :value="item"
            >
              {{ t(`runtimeNodes.visibility${item === 'all' ? 'All' : item === 'private' ? 'Private' : 'Admins'}`) }}
            </el-radio>
          </el-radio-group>
          <p class="muted field-hint">
            {{ t('runtimeNodes.visibilityHint') }}
          </p>
        </el-form-item>
        <el-form-item
          v-if="canManage"
          :label="t('runtimeNodes.team')"
        >
          <el-select
            v-model="editForm.team_id"
            clearable
            :placeholder="t('bots.publicPool')"
            :disabled="saving"
            data-test="runtime-team"
          >
            <el-option
              v-for="team in teamList"
              :key="team.id"
              :value="team.id"
              :label="team.name_zh"
            />
          </el-select>
          <p class="muted field-hint">
            {{ t('runtimeNodes.teamHint') }}
          </p>
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button
          :disabled="saving"
          @click="editDialog = false"
        >
          {{ t('common.cancel') }}
        </el-button>
        <el-button
          type="primary"
          data-test="save-runtime"
          :loading="saving"
          :disabled="!editForm.name.trim() || editForm.name.trim().length > 100"
          @click="saveEdit"
        >
          {{ t('common.save') }}
        </el-button>
      </template>
    </el-dialog>
    <el-dialog
      v-model="dialog"
      :title="t('runtimeNodes.install')"
      width="min(680px, 95vw)"
      destroy-on-close
      @closed="generated = null"
    >
      <template v-if="!generated">
        <p>{{ t('runtimeNodes.installHint') }}</p>
        <el-form
          label-position="top"
          @submit.prevent="create"
        >
          <el-form-item
            :label="t('runtimeNodes.workspace')"
            required
          >
            <el-input
              v-model="form.workspace_root"
              placeholder="/home/ai/projects"
              data-test="runtime-root"
            /><small>{{ t('runtimeNodes.rootHint') }}</small>
          </el-form-item>
          <el-form-item :label="t('runtimeNodes.name')">
            <el-input
              v-model="form.name"
              :placeholder="t('runtimeNodes.nameAuto')"
            />
          </el-form-item>
          <el-form-item :label="t('runtimeNodes.visibility')">
            <el-radio-group
              v-model="form.visibility"
              data-test="runtime-visibility-input"
            >
              <el-radio
                v-for="item in visibilityOptions"
                :key="item"
                :value="item"
              >
                {{ t(`runtimeNodes.visibility${item === 'all' ? 'All' : item === 'private' ? 'Private' : 'Admins'}`) }}
              </el-radio>
            </el-radio-group>
            <p class="muted field-hint">
              {{ t('runtimeNodes.visibilityHint') }}
            </p>
          </el-form-item>
          <el-form-item
            v-if="canManage"
            :label="t('runtimeNodes.team')"
          >
            <el-select
              v-model="form.team_id"
              clearable
              :placeholder="t('bots.publicPool')"
            >
              <el-option
                v-for="team in teamList"
                :key="team.id"
                :value="team.id"
                :label="team.name_zh"
              />
            </el-select>
          </el-form-item>
          <p class="muted">
            {{ t('runtimeNodes.validityHint') }}
          </p>
          <el-collapse>
            <el-collapse-item
              :title="t('runtimeNodes.advanced')"
              name="advanced"
            >
              <el-form-item :label="t('runtimeNodes.proxy')">
                <el-input
                  v-model="form.options.proxy"
                  placeholder="http://127.0.0.1:7890"
                />
                <p class="muted field-hint">
                  {{ t('runtimeNodes.proxyHint') }}
                </p>
              </el-form-item>
              <el-form-item :label="t('runtimeNodes.controlProxy')">
                <el-input
                  v-model="form.options.control_proxy"
                  placeholder="http://127.0.0.1:7890"
                />
                <p class="muted field-hint">
                  {{ t('runtimeNodes.controlProxyHint') }}
                </p>
              </el-form-item>
              <el-form-item
                :label="t('runtimeNodes.caPem')"
                :error="caPemError"
                data-test="runtime-ca-pem"
              >
                <el-input
                  v-model="form.options.ca_pem"
                  type="textarea"
                  :rows="4"
                  placeholder="-----BEGIN CERTIFICATE-----"
                />
                <p class="muted field-hint">
                  {{ t('runtimeNodes.caPemHint') }}
                </p>
              </el-form-item>
              <el-form-item :label="t('runtimeNodes.environment')">
                <el-select v-model="form.options.environment">
                  <el-option
                    v-for="item in ['auto', 'host', 'chroot', 'nspawn']"
                    :key="item"
                    :value="item"
                    :label="item === 'auto' ? t('runtimeNodes.autoDiscover') : item"
                  />
                </el-select>
              </el-form-item>
              <el-form-item label="Claude CLI">
                <el-input
                  v-model="form.options.claude_path"
                  :placeholder="t('runtimeNodes.autoDiscover')"
                />
              </el-form-item>
              <el-form-item label="Codex CLI">
                <el-input
                  v-model="form.options.codex_path"
                  :placeholder="t('runtimeNodes.autoDiscover')"
                />
              </el-form-item>
              <el-form-item
                :label="t('runtimeNodes.gitHosts')"
                data-test="runtime-git-hosts"
              >
                <el-select
                  v-model="form.options.git_hosts"
                  multiple
                  filterable
                  allow-create
                  default-first-option
                  :reserve-keyword="false"
                  placeholder="github.com"
                />
                <p class="muted proxy-hint">
                  {{ t('runtimeNodes.gitHostsHint') }}
                </p>
              </el-form-item>
              <el-form-item :label="t('runtimeNodes.concurrency')">
                <el-input-number
                  v-model="form.options.max_concurrent"
                  :min="1"
                  :max="32"
                />
              </el-form-item>
            </el-collapse-item>
          </el-collapse>
        </el-form>
      </template>
      <template v-else>
        <el-alert
          type="success"
          :closable="false"
          :title="t('runtimeNodes.linkReady')"
        /><p>{{ t('runtimeNodes.commandHint') }}</p><el-input
          :model-value="generated.command"
          type="textarea"
          :rows="4"
          readonly
          data-test="runtime-install-command"
        /><p>{{ t('runtimeNodes.expires') }}: {{ formatDateTime(generated.expires_at) }}</p><small>{{ t('runtimeNodes.credentialHint') }}</small><p>
          <!-- 命令片段走插槽：文案里的 | 会被 vue-i18n 当成复数分隔符截断。 -->
          <i18n-t
            keypath="runtimeNodes.replaceHint"
            tag="small"
            data-test="runtime-replace-hint"
          >
            <template #from>
              <code>| sh</code>
            </template>
            <template #to>
              <code>| sh -s -- --replace</code>
            </template>
          </i18n-t>
        </p>
      </template>
      <template #footer>
        <el-button @click="dialog = false">
          {{ t('common.close') }}
        </el-button><el-button
          v-if="!generated"
          type="primary"
          :loading="creating"
          data-test="create-runtime-link"
          @click="create"
        >
          {{ t('runtimeNodes.createLink') }}
        </el-button><el-button
          v-else
          type="primary"
          @click="copy"
        >
          {{ t('runtimeNodes.copyCommand') }}
        </el-button>
      </template>
    </el-dialog>
  </div>
</template>
<style>
.el-dropdown-menu__item.danger-item:not(.is-disabled) { color: var(--el-color-danger); }
</style>
<style scoped>
.page-header { display: flex; align-items: center; justify-content: space-between; gap: 16px; margin-bottom: 20px; }
.page-header h2 { margin: 0 0 8px; }
/* 账号摘要放在标签栏右侧、与标签同一行；窄屏时挪到标签上方。 */
.tabs-bar { position: relative; }
.tabs-stats { position: absolute; top: 0; right: 0; height: 40px; z-index: 2; }
@media (max-width: 1100px) { .tabs-stats { position: static; height: auto; margin-bottom: 8px; } }
.header-actions { display: flex; gap: 8px; flex-shrink: 0; }
.toolbar { display: flex; gap: 12px; margin: 12px 0 20px; max-width: 520px; }
.muted, small { color: var(--el-text-color-secondary); font-size: 12px; }
/* 登录失效只做弱提示：灰字加小图标，悬停图标看原因；页面主角是额度。 */
.auth-failed { color: var(--el-text-color-secondary); display: inline-flex; align-items: center; gap: 4px; }
.auth-fail-mark { display: inline-flex; align-items: center; justify-content: center; padding: 0; border: 0; background: none; color: var(--el-text-color-placeholder); font-size: 13px; line-height: 1; cursor: help; border-radius: 50%; }
.auth-fail-mark:hover, .auth-fail-mark:focus-visible { color: var(--el-color-warning); outline: none; }
.auth-fail-panel { display: flex; flex-direction: column; gap: 8px; margin: -12px; padding: 12px 14px; border-top: 3px solid var(--el-color-danger); border-radius: 4px; }
.auth-fail-head { display: flex; align-items: center; gap: 6px; }
.auth-fail-icon { color: var(--el-color-danger); font-size: 16px; }
.auth-fail-title { color: var(--el-color-danger); font-weight: 600; }
.auth-fail-label { color: var(--el-text-color-secondary); font-size: 12px; }
.auth-fail-reason { margin: 0; max-height: 220px; overflow: auto; padding: 8px 10px; border-radius: 4px; background: var(--el-color-danger-light-9); color: var(--el-text-color-primary); font-family: var(--el-font-family); font-size: 12px; line-height: 1.6; white-space: pre-wrap; overflow-wrap: anywhere; }
.auth-fail-time { color: var(--el-text-color-placeholder); font-size: 12px; }
/* 每行最多两行：长内容单行截断，悬停看全。 */
.node-table :deep(.el-table__cell) { padding: 6px 0; vertical-align: middle; }
.one-line { display: flex; flex-wrap: nowrap; align-items: center; gap: 4px; min-width: 0; line-height: 1.6; }
.one-line .el-tag { flex-shrink: 0; }
.ellipsis { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.state-ok::before { content: ''; display: inline-block; width: 6px; height: 6px; margin-right: 6px; border-radius: 50%; background: var(--el-color-success); vertical-align: middle; }
.state-paused::before { background: var(--el-color-danger); }
.upgrade-mark { flex-shrink: 0; color: var(--el-color-warning); cursor: help; }
.field-hint { width: 100%; margin: 6px 0 0; line-height: 1.6; overflow-wrap: anywhere; }
.table-scroll { overflow-x: auto; }
.cell-provider { display: none; }
/* 手机：名称、状态、更多一行；装了的运行时两列并排，各自是账号加额度。 */
@media (max-width: 767px) {
  .page-header .cm-page-intro { display: none; }
  .runtime-nodes-view .toolbar { flex-wrap: nowrap; margin: 0 0 12px; }
  .runtime-nodes-view .toolbar > .el-input { flex: 1 1 0; width: auto; }
  .node-table :deep(.el-table__body tr.el-table__row) { column-gap: 8px; }
  .node-table :deep(.node-name .one-line) { flex-wrap: wrap; }
  .node-table :deep(.node-name .one-line > :first-child) { display: none; }
  .node-table :deep(.node-name strong) { white-space: normal; overflow-wrap: anywhere; }
  .node-table :deep(.node-more .el-button) { width: 28px; padding: 0; }
  .node-table :deep(.el-table__body .el-table__row > td:is(.node-name, .node-state)) { align-self: flex-start; }
  .node-table :deep(.node-state .muted) { text-align: right; }
  .node-table :deep(.node-state .one-line) { justify-content: flex-end; }
  .node-table :deep(.el-table__body .el-table__row > td.node-provider) { flex: 1 1 calc(50% - 5px); align-self: flex-start; padding-block: 3px; }
  .node-provider .compact-quota { gap: 8px; font-size: 11px; }
  .node-provider :deep(.window .reading) { gap: 3px; }
  .node-provider :deep(.window .quota-label) { flex: none; }
  .node-provider :deep(.window .quota-track) { min-width: 12px; }
  .cell-provider { display: inline-flex; flex: none; gap: 0; font-size: 0; }
  .cell-provider :deep(img) { width: 15px; height: 15px; }
}
.node-detail { padding: 10px 28px 24px; }
.git-hosts { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; margin: 1em 0; }
.git-hosts .el-tag { max-width: 100%; height: auto; white-space: normal; overflow-wrap: anywhere; }
.git-hosts-invalid, .git-hosts-hint { flex-basis: 100%; }
.git-hosts-invalid { color: var(--el-color-danger); }
.node-proxy { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; margin: 1em 0; }
.node-proxy .el-tag { max-width: 100%; height: auto; white-space: normal; overflow-wrap: anywhere; }
.node-proxy-risk { flex-basis: 100%; color: var(--el-color-warning); }
.backend-detail { display: flex; flex-wrap: wrap; align-items: center; gap: 12px; padding: 18px 0; border-bottom: 1px solid var(--el-border-color-lighter); }
.backend-models { width: 100%; overflow-wrap: anywhere; font-size: 13px; }
@media (max-width: 640px) { .page-header { align-items: flex-start; flex-direction: column; } .header-actions { flex-wrap: wrap; } .header-actions .el-button { margin-left: 0; } .node-detail { padding: 12px; } }
</style>
