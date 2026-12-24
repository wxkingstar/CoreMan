<script setup lang="ts">
import { errorMessage, isVersionConflict } from '@/utils/errors'
import { ElMessage } from 'element-plus'
import { computed, nextTick, onMounted, onBeforeUnmount, ref, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import { workspace, type SwitchPreview } from '@/api/workspace'
import { bots, relays } from '@/api/admin'

import type { BotOut, RelayOut, SwitchJobOut, SwitchRelayOut } from '@/api/types'
import QuotaBar from '@/components/QuotaBar.vue'
import { pctNum } from '@/utils/format'
import { BACKENDS, backendOf, providerIcon, providerLabel, relayUnavailable, selectableRelays } from '@/utils/models'

const props = defineProps<{ bot: BotOut; visible: boolean }>()
const emit = defineEmits<{ 'update:visible': [boolean]; switched: [SwitchRelayOut] }>()

const { t } = useI18n()

const relayList = ref<RelayOut[]>([])
const loading = ref(false)
const saving = ref(false)
const targetId = ref<string | null>(null)
const workspaceMode = ref<'copy' | 'existing'>('copy')
const targetDirectory = ref('')
const allowStoredMemory = ref(false)
const preview = ref<SwitchPreview>()
const checking = ref(false)
const checkError = ref<string | null>(null)
/** 换机经过的每一步：后端每进一步就更新 workspace_phase，这里轮询记下来，带上起始时间。 */
const steps = ref<{ phase: string; at: number }[]>([])
const now = ref(Date.now())
let progressTimer: ReturnType<typeof setInterval> | undefined
let checkTimer: ReturnType<typeof setTimeout> | undefined
let checkAbort: AbortController | undefined
let checkSeq = 0
let skipDirWatch = false
/** 正在等的后台切换作业；关掉对话框不取消它，切换在后台照常完成。 */
const jobId = ref<number | null>(null)
let unmounted = false
const activeTasks = computed(() => Object.entries(preview.value?.active_tasks ?? {}).map(([kind, n]) => `${kind} ${n}`).join('、'))
const targetUnhealthy = computed(() => !!preview.value?.target_health && ['down', 'auth_fail', 'timeout'].includes(preview.value.target_health))
const reauthorize = computed(() => (preview.value?.reauthorize ?? []).map((item) => item.name).join('、'))
/** 这次切换属于候选分层里的哪一层（2～5）；同一个实例、旧服务端没有这一项时为空。 */
const tierNote = computed(() => {
  const tier = preview.value?.tier
  return tier ? t('autoSwitch.preview.tier', { n: tier, name: t(`autoSwitch.tiers.${tier}`), detail: t(`autoSwitch.preview.tierDetail.${tier}`) }) : ''
})
/** 有效期内的各个会话换过去之后预计怎么接上（服务端按当前状态估的）；没有会话、个人助理时为空。 */
const sessionsNote = computed(() => {
  const counts = preview.value?.sessions
  if (!counts) return ''
  const parts = (['native', 'summary', 'text'] as const).filter(key => counts[key] > 0).map(key => t(`autoSwitch.preview.sessions.${key}`, { n: counts[key] }))
  return parts.length ? t('autoSwitch.preview.sessionsNote', { parts: parts.join(t('autoSwitch.preview.separator')) }) : ''
})
const moving = computed(() => !!targetId.value && (targetId.value !== props.bot.relay_server_id || targetDirectory.value !== props.bot.working_dir))
// 使用已有目录：本员工的，或没有任何员工认领（如另一套机器人系统在用的目录，直接接管）。
// 复制当前文件会整体覆盖目标目录，但不能覆盖其他员工的目录。
const unclaimable = computed(() => !!preview.value && (workspaceMode.value === 'existing' ? !preview.value.exists || (!preview.value.owned && preview.value.marked) : preview.value.exists && !preview.value.empty && !preview.value.owned && preview.value.marked))
const takeover = computed(() => !!preview.value && workspaceMode.value === 'existing' && preview.value.exists && !preview.value.owned && !preview.value.marked)
const targetBlocked = computed(() => moving.value && (!preview.value || unclaimable.value || (workspaceMode.value !== 'existing' && preview.value.exists && !preview.value.empty && !props.bot.relay_server_id) || (!!props.bot.relay_server_id && !preview.value.source_online && (!allowStoredMemory.value || !preview.value.memory_snapshot_at || workspaceMode.value === 'copy'))))
// 选中目标或改了目录就自动检查（输入时防抖），不用再点按钮；共享盘直接判出来，处理方式不用选。
watch(targetDirectory, () => {
  if (skipDirWatch) {
    skipDirWatch = false
    return
  }
  preview.value = undefined
  checkError.value = null
  clearTimeout(checkTimer)
  checkTimer = setTimeout(() => { void checkTarget() }, 600)
})
async function checkTarget() {
  clearTimeout(checkTimer)
  checkAbort?.abort()
  checkAbort = undefined
  if (!moving.value || !targetId.value || !targetDirectory.value) {
    checking.value = false
    checkError.value = null
    return
  }
  const seq = ++checkSeq
  const controller = new AbortController()
  checkAbort = controller
  checking.value = true
  checkError.value = null
  try {
    const result = await workspace.preview(props.bot.id, targetId.value, targetDirectory.value, controller.signal)
    if (seq === checkSeq) preview.value = result
  } catch (e) {
    if (seq === checkSeq && !controller.signal.aborted) {
      checkError.value = errorMessage(e)
    }
  } finally {
    if (seq === checkSeq) checking.value = false
  }
}
function track(phase: string | null | undefined): void {
  now.value = Date.now()
  if (phase && steps.value[steps.value.length - 1]?.phase !== phase) steps.value.push({ phase, at: now.value })
}
const seconds = (from: number, to: number) => Math.max(0, Math.round((to - from) / 1000))
onBeforeUnmount(() => { unmounted = true; clearInterval(progressTimer); clearTimeout(checkTimer); checkAbort?.abort() })
const models = ref<string[]>([])
const model = ref<string>('')
/** If-Match 用的版本号：版本冲突后刷新成最新值。 */
const version = ref(props.bot.version)

const target = computed(() => relayList.value.find((r) => r.id === targetId.value) ?? null)
// 挂载时会预选当前 relay，此时直接确认就是空操作：后端照样写一条 diff 为空的 bot.switch_relay 审计。
const unchanged = computed(() => targetId.value === props.bot.relay_server_id && model.value === props.bot.model && targetDirectory.value === props.bot.working_dir)
// 跨 backend（claude ↔ codex）要红字强提示：会话上下文与工具链都不一样。
const backendChanged = computed(() => !!target.value && !!model.value && backendOf(model.value) !== props.bot.backend)
// 未安装或未登录的后端采不到额度，库里留着的是旧值，不展示。
const hasQuota = (row: RelayOut) => !['not_installed', 'login_required'].includes(row.unavailable_reason ?? '')
/** 快捷筛选：只看 5 小时与 7 天用量都低于 70% 的（没采到的窗口不算超）。当前和已选中的那台始终列出。 */
const onlyAmple = ref(false)
const AMPLE_PCT = 70
const ample = (row: RelayOut) => [row.rate_limit_5h_used_pct, row.rate_limit_7d_used_pct].every(p => (pctNum(p) ?? 0) < AMPLE_PCT)
/** 按类型（后端）筛选；空串为全部。只列出现有运行时里出现过的类型。 */
const typeFilter = ref('')
const typeOptions = computed(() => {
  const counts = new Map<string, number>()
  for (const r of relayList.value) counts.set(r.model_provider, (counts.get(r.model_provider) ?? 0) + 1)
  const order = (p: string) => { const i = (BACKENDS as readonly string[]).indexOf(p); return i < 0 ? BACKENDS.length : i }
  return [...counts].sort(([a], [b]) => order(a) - order(b)).map(([value, count]) => ({ value, count }))
})
const shownRelays = computed(() => relayList.value
  .filter(r => !typeFilter.value || r.model_provider === typeFilter.value)
  .filter(r => !onlyAmple.value || r.id === props.bot.relay_server_id || r.id === targetId.value || (!relayUnavailable(r) && ample(r))))
/** 状态列与运行时页同源（节点心跳里的在线与 CLI 登录状态），不用推理检查的结果。 */
function runtimeState(row: RelayOut): { type: 'success' | 'danger' | 'warning'; label: string } {
  if (!row.runtime_online) return { type: 'danger', label: t('runtimeNodes.offline') }
  if (relayUnavailable(row)) return { type: 'warning', label: t('runtimeNodes.unavailable.' + (row.unavailable_reason ?? 'unknown')) }
  return { type: 'success', label: t('relays.health.healthy') }
}

function fail(e: unknown): void {
  ElMessage.error(errorMessage(e))
}

/** 只有乐观锁冲突才提示并发修改，并拉最新版本号；其它 409 给后端原话。 */
async function reloadVersion(): Promise<void> {
  ElMessage.warning(t('common.conflictReloaded'))
  try {
    version.value = (await bots.get(props.bot.id)).version
  } catch (e) {
    fail(e)
  }
}

/** 目标运行时上的默认目录，与后端 target_path 同一规则：保留当前目录相对项目主目录的路径，
 * 共享盘上就是同一个目录；不在主目录下时才落到 bot_key。 */
function defaultDirectory(id: string): string {
  const root = relayList.value.find(r => r.id === id)?.workspace_root || '/home/ai'
  const current = relayList.value.find(r => r.id === props.bot.relay_server_id)?.workspace_root
  const prefix = current ? current.replace(/\/+$/, '') + '/' : ''
  const relative = prefix && props.bot.working_dir?.startsWith(prefix)
    ? props.bot.working_dir.slice(prefix.length)
    : props.bot.bot_key || 'project'
  return `${root.replace(/\/+$/, '')}/${relative}`
}

/** 选中一台 relay：载入它的有效模型集，当前模型还在集合里就留着，否则落到该 relay 的默认模型。 */
async function pick(id: string): Promise<void> {
  const picked = relayList.value.find(r => r.id === id)
  if (id !== props.bot.relay_server_id && picked && relayUnavailable(picked)) return
  targetId.value = id
  preview.value = undefined
  checkError.value = null
  allowStoredMemory.value = false
  const nextDir = id === props.bot.relay_server_id ? props.bot.working_dir : defaultDirectory(id)
  if (nextDir !== targetDirectory.value) {
    // 下面会立刻检查一次：跳过 watch(targetDirectory) 600ms 后的重复请求。
    skipDirWatch = true
    targetDirectory.value = nextDir
    void nextTick(() => { skipDirWatch = false })
  }
  void checkTarget()
  try {
    const info = await relays.models(id)
    models.value = info.models
    model.value = info.models.includes(props.bot.model) ? props.bot.model : (info.default ?? info.models[0] ?? '')
  } catch (e) {
    models.value = []
    model.value = ''
    fail(e)
  }
}

const sleep = (ms: number) => new Promise(resolve => setTimeout(resolve, ms))

/** 轮询后台切换作业直到结束；网络抖动时继续等，对话框关掉就不再等（作业照常在后台完成）。 */
async function waitJob(id: number): Promise<SwitchJobOut | null> {
  for (;;) {
    await sleep(1000)
    if (unmounted) return null
    try {
      const job = await bots.switchJob(props.bot.id, id)
      now.value = Date.now()
      if (['succeeded', 'failed', 'cancelled'].includes(job.status)) return job
      track(job.phase)
    } catch { /* 下一秒再查 */ }
  }
}

async function cancelJob(): Promise<void> {
  if (jobId.value === null) return
  try {
    await bots.cancelSwitch(props.bot.id, jobId.value)
    ElMessage.info(t('bots.switch.cancelRequested'))
  } catch (e) { fail(e) }
}

async function confirm(): Promise<void> {
  if (!targetId.value || !model.value || unchanged.value || targetBlocked.value || (targetId.value !== props.bot.relay_server_id && !!target.value && relayUnavailable(target.value))) return
  saving.value = true
  steps.value = [{ phase: t('workspaceFiles.starting'), at: Date.now() }]
  progressTimer = setInterval(() => { now.value = Date.now() }, 1000)
  try {
    if (!moving.value) {
      // 只换模型：当场完成。
      const result = await bots.switchRelay(props.bot.id, { relay_server_id: targetId.value, model: model.value }, version.value)
      ElMessage.success(t('bots.switch.done'))
      emit('switched', result)
      emit('update:visible', false)
      return
    }
    const { task_id: id } = await bots.startSwitch(props.bot.id, { relay_server_id: targetId.value, model: model.value, workspace_mode: workspaceMode.value, target_directory: targetDirectory.value, allow_stored_memory: allowStoredMemory.value }, version.value)
    jobId.value = id
    const job = await waitJob(id)
    if (job === null) return
    const result = job.result
    if (job.status === 'succeeded' && result?.ok && job.bot) {
      ElMessage.success(t('bots.switch.done'))
      emit('switched', { old_relay_id: result.old_relay_id ?? null, new_relay_id: result.new_relay_id ?? '', old_model: result.old_model ?? '', new_model: result.new_model ?? '', bot: job.bot })
      emit('update:visible', false)
    } else {
      ElMessage.error(result?.message || job.error || t('bots.switch.failed'))
    }
  } catch (e) {
    if (isVersionConflict(e)) await reloadVersion()
    else fail(e)
  } finally {
    saving.value = false
    jobId.value = null
    clearInterval(progressTimer)
  }
}

onMounted(async () => {
  loading.value = true
  try {
    let { items } = await relays.list({ is_active: true, per_page: 200 })
    // 只有个人助理锁定自动切换策略。普通员工不能使用助理池或沙箱节点上的任何后端。
    if (!props.bot.auto_switch_locked) {
      const assistantRelays = items.filter(r => r.assistant_pool || r.assistant_sandbox)
      const assistantNodes = new Set(assistantRelays.map(r => r.runtime_node_id).filter(Boolean))
      items = items.filter(r => !r.assistant_pool && !r.assistant_sandbox && !assistantNodes.has(r.runtime_node_id))
    }
    relayList.value = selectableRelays(items, props.bot.relay_server_id)
  } catch (e) {
    fail(e)
  } finally {
    loading.value = false
  }
  // 默认选中当前这台：换到自己是允许的（后端不校验团队），这个对话框同时也是「只换模型」的入口。
  const cur = props.bot.relay_server_id
  if (cur && relayList.value.some((r) => r.id === cur)) await pick(cur)
})

defineExpose({ pick, confirm, checkTarget })
</script>

<template>
  <el-dialog
    :close-on-click-modal="false"
    :model-value="visible"
    :title="t('bots.switch.title')"
    width="1200px"
    class="workspace-switch-dialog"
    :close-on-press-escape="!saving"
    :show-close="!saving"
    @update:model-value="emit('update:visible', $event)"
  >
    <div class="switch-filter">
      <el-radio-group
        v-model="typeFilter"
        size="small"
        data-test="type-filter"
      >
        <el-radio-button value="">
          {{ t('bots.switch.allTypes') }} {{ relayList.length }}
        </el-radio-button>
        <el-radio-button
          v-for="o in typeOptions"
          :key="o.value"
          :value="o.value"
          :data-test="'type-' + o.value"
        >
          <span class="type-option">
            <img
              :src="providerIcon(o.value)"
              alt=""
              width="14"
              height="14"
            >{{ providerLabel(o.value) }} {{ o.count }}
          </span>
        </el-radio-button>
      </el-radio-group>
      <el-checkbox
        v-model="onlyAmple"
        data-test="only-ample"
      >
        {{ t('bots.switch.onlyAmple') }}
      </el-checkbox>
      <span class="muted">{{ t('bots.switch.onlyAmpleHint') }}</span>
    </div>
    <el-table
      v-loading="loading"
      :data="shownRelays"
      row-key="id"
      :empty-text="onlyAmple ? t('bots.switch.noAmple') : undefined"
      class="relay-table"
      max-height="420"
    >
      <el-table-column width="52">
        <template #default="{ row }: { row: RelayOut }">
          <el-radio
            :model-value="targetId"
            :disabled="saving || (row.id !== bot.relay_server_id && relayUnavailable(row))"
            :value="row.id"
            :data-test="'pick-' + row.id"
            @change="pick(row.id)"
          >
            <span />
          </el-radio>
        </template>
      </el-table-column>
      <!-- 名称就是「节点 / 提供方」，与提供方列重复：合成一列，图标表明是 Claude 还是 Codex。 -->
      <el-table-column
        min-width="240"
        :label="t('bots.switch.runtime')"
      >
        <template #default="{ row }: { row: RelayOut }">
          <div class="relay-cell">
            <img
              :src="providerIcon(row.model_provider)"
              :alt="providerLabel(row.model_provider)"
              :title="providerLabel(row.model_provider)"
              width="20"
              height="20"
            >
            <span class="relay-title">{{ row.runtime_name ?? row.name }}</span>
            <span class="muted relay-provider">{{ providerLabel(row.model_provider) }}</span>
            <el-tag
              v-if="row.id === bot.relay_server_id"
              size="small"
              type="primary"
            >
              {{ t('bots.switch.current') }}
            </el-tag>
            <span
              v-if="relayUnavailable(row)"
              class="muted"
            >
              {{ t('runtimeNodes.unavailable.' + (row.unavailable_reason ?? 'unknown')) }}
            </span>
          </div>
        </template>
      </el-table-column>
      <el-table-column
        :label="t('relays.rate5h')"
        width="250"
      >
        <template #default="{ row }: { row: RelayOut }">
          <QuotaBar
            v-if="hasQuota(row) && pctNum(row.rate_limit_5h_used_pct) !== null"
            label="5h"
            hide-label
            :pct="row.rate_limit_5h_used_pct"
            :resets-at="row.rate_limit_5h_resets_at"
            inline
          />
          <span v-else>—</span>
        </template>
      </el-table-column>
      <el-table-column
        :label="t('relays.rate7d')"
        width="250"
      >
        <template #default="{ row }: { row: RelayOut }">
          <QuotaBar
            v-if="hasQuota(row) && pctNum(row.rate_limit_7d_used_pct) !== null"
            label="7d"
            hide-label
            :pct="row.rate_limit_7d_used_pct"
            :resets-at="row.rate_limit_7d_resets_at"
            inline
          />
          <span v-else>—</span>
        </template>
      </el-table-column>
      <el-table-column
        :label="t('relays.healthTitle')"
        width="100"
      >
        <template #default="{ row }: { row: RelayOut }">
          <el-tag
            :type="runtimeState(row).type"
            size="small"
          >
            {{ runtimeState(row).label }}
          </el-tag>
        </template>
      </el-table-column>
      <el-table-column
        :label="t('relays.team')"
        width="120"
      >
        <template #default="{ row }: { row: RelayOut }">
          {{ row.team_name ?? t('relays.publicPool') }}
        </template>
      </el-table-column>
    </el-table>

    <el-form
      class="switch-form"
      label-width="96px"
      @submit.prevent
    >
      <!-- 两行共用一套三列网格、标签同宽，上下对齐：目标、模型、处理方式一行，两个目录一行（目标目录占两列）。 -->
      <div class="form-row">
        <el-form-item :label="t('bots.switch.target')">
          <span
            class="ellipsis"
            data-test="switch-target"
          >{{ target ? target.name : '—' }}</span>
        </el-form-item>
        <el-form-item
          :label="t('bots.switch.model')"
          data-test="switch-model"
        >
          <el-select
            v-model="model"
            filterable
            :disabled="!target || saving"
          >
            <el-option
              v-for="m in models"
              :key="m"
              :label="m"
              :value="m"
            />
          </el-select>
        </el-form-item>
        <el-form-item
          v-if="target && !preview?.shared"
          :label="t('workspaceFiles.mode')"
        >
          <el-select
            v-model="workspaceMode"
            :disabled="saving"
          >
            <el-option
              value="copy"
              :label="t('workspaceFiles.copy')"
            /><el-option
              value="existing"
              :label="t('workspaceFiles.existing')"
            />
          </el-select>
        </el-form-item>
      </div>
      <template v-if="target">
        <div class="form-row">
          <el-form-item :label="t('workspaceFiles.source')">
            <span
              class="ellipsis"
              :title="bot.working_dir"
            >{{ bot.working_dir }}</span>
          </el-form-item>
          <el-form-item
            class="span-2"
            :label="t('workspaceFiles.target')"
          >
            <el-input
              v-model="targetDirectory"
              :disabled="saving"
            />
          </el-form-item>
        </div>
        <p
          v-if="moving && checking"
          class="muted"
          data-test="checking-workspace"
        >
          {{ t('workspaceFiles.checking') }}
        </p>
        <el-alert
          v-else-if="moving && checkError && !preview"
          type="error"
          :closable="false"
          data-test="check-workspace-error"
        >
          <template #title>
            <span>{{ t('workspaceFiles.checkFailed', { detail: checkError }) }}</span>
            <el-button
              link
              type="primary"
              size="small"
              data-test="retry-check-workspace"
              @click="checkTarget"
            >
              {{ t('workspaceFiles.retryCheck') }}
            </el-button>
          </template>
        </el-alert>
        <template v-if="preview">
          <el-alert
            v-if="activeTasks && !preview.rebind"
            :title="t('bots.switch.waitTasks', { tasks: activeTasks })"
            type="info"
            :closable="false"
            data-test="switch-wait-tasks"
          />
          <el-alert
            v-if="targetUnhealthy"
            :title="t('bots.switch.targetUnhealthy', { detail: preview.target_health_detail || preview.target_health })"
            type="warning"
            :closable="false"
            data-test="switch-target-unhealthy"
          />
          <el-alert
            v-if="reauthorize"
            :title="t(preview.reauthorize_console === false ? 'workspaceFiles.reauthorizeNode' : 'workspaceFiles.reauthorize', { names: reauthorize })"
            type="warning"
            :closable="false"
            data-test="switch-reauthorize"
          />
          <el-alert
            v-if="(preview.env === 'carry' || preview.env === 'reinstall') && workspaceMode !== 'existing'"
            :title="t(preview.env === 'carry' ? 'workspaceFiles.envCarry' : 'workspaceFiles.envReinstall')"
            type="info"
            :closable="false"
            data-test="switch-env"
          />
          <el-alert
            v-if="tierNote"
            :title="tierNote"
            :description="sessionsNote || undefined"
            type="info"
            :closable="false"
            data-test="switch-outlook"
          />
          <el-alert
            v-if="preview.rebind"
            :title="t('workspaceFiles.rebind')"
            type="success"
            :closable="false"
            data-test="workspace-rebind"
          />
          <el-alert
            v-else-if="preview.shared"
            :title="t('workspaceFiles.shared')"
            type="info"
            :closable="false"
            data-test="workspace-shared"
          />
          <el-alert
            v-if="preview.exists && !preview.empty && workspaceMode !== 'existing' && !unclaimable && !preview.shared"
            :title="bot.relay_server_id ? t('workspaceFiles.replace') : t('workspaceFiles.occupied')"
            type="warning"
            :closable="false"
            data-test="workspace-replace"
          />
          <el-alert
            v-if="unclaimable"
            :title="t('workspaceFiles.unclaimable')"
            type="warning"
            :closable="false"
            data-test="workspace-unclaimable"
          />
          <el-alert
            v-if="takeover"
            :title="t('workspaceFiles.takeover')"
            type="info"
            :closable="false"
            data-test="workspace-takeover"
          />
          <template v-if="bot.relay_server_id && !preview.source_online">
            <el-alert
              :title="t('workspaceFiles.offline')"
              type="warning"
              :closable="false"
            /><p>{{ t('workspaceFiles.snapshot') }}: {{ preview.memory_snapshot_at || '—' }}</p><el-checkbox
              v-model="allowStoredMemory"
              :disabled="!preview.memory_snapshot_at || saving"
            >
              {{ t('workspaceFiles.consent') }}
            </el-checkbox>
          </template>
        </template>
      </template>
    </el-form>
    <div
      v-if="saving"
      class="switch-steps"
      data-test="switch-steps"
    >
      <p class="muted">
        {{ t('workspaceFiles.progress') }}
      </p>
      <ol>
        <li
          v-for="(step, i) in steps"
          :key="i"
          :class="{ current: i === steps.length - 1 }"
        >
          <span>{{ i === steps.length - 1 ? '…' : '✓' }}</span>
          {{ step.phase }}
          <span class="muted">{{ seconds(step.at, steps[i + 1]?.at ?? now) }}s</span>
        </li>
      </ol>
    </div>

    <el-alert
      :title="t('bots.switch.warnings')"
      type="warning"
      :closable="false"
      show-icon
    />
    <el-alert
      v-if="backendChanged"
      class="backend-change"
      :title="t('bots.switch.backendChange')"
      type="error"
      :closable="false"
      show-icon
    />

    <template #footer>
      <el-button
        v-if="saving && jobId !== null"
        data-test="switch-cancel-job"
        @click="cancelJob"
      >
        {{ t('bots.switch.cancelJob') }}
      </el-button>
      <el-button
        v-else
        data-test="switch-cancel"
        :disabled="saving"
        @click="emit('update:visible', false)"
      >
        {{ t('common.cancel') }}
      </el-button>
      <el-button
        type="primary"
        :loading="saving"
        :disabled="!target || !model || unchanged || targetBlocked || (targetId !== bot.relay_server_id && relayUnavailable(target))"
        data-test="switch-confirm"
        @click="confirm"
      >
        {{ t('bots.switch.confirm') }}
      </el-button>
    </template>
  </el-dialog>
</template>

<style scoped>
.switch-form { margin-top: 12px; }
.form-row { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); column-gap: 24px; }
.form-row .span-2 { grid-column: span 2; }
.form-row :deep(.el-form-item) { margin-bottom: 12px; min-width: 0; }
.form-row :deep(.el-form-item__content) { min-width: 0; flex-wrap: nowrap; }
.ellipsis { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.switch-filter { display: flex; align-items: center; gap: 12px; margin-bottom: 8px; }
.switch-filter { flex-wrap: wrap; }
.type-option { display: inline-flex; align-items: center; gap: 4px; }
.relay-cell { display: flex; align-items: center; gap: 8px; white-space: nowrap; }
.relay-cell img { flex-shrink: 0; }
.relay-title { font-weight: 600; }
.relay-provider { font-size: 12px; }
/* 行高压到一行文字：全局表格内边距 14px 太松，弹框里要一屏多看几台。 */
.relay-table :deep(td.el-table__cell) { padding: 6px 0; }
.relay-table :deep(th.el-table__cell) { padding: 8px 0; }
.relay-table :deep(.el-radio) { height: 20px; }
.relay-table :deep(.quota-bar) { flex-wrap: nowrap; white-space: nowrap; }
.backend-change { margin-top: 8px; }
.switch-steps { margin: 8px 0; }
.switch-steps ol { list-style: none; padding: 0; margin: 4px 0 0; }
.switch-steps li { padding: 2px 0; }
.switch-steps li.current { font-weight: 600; }
</style>

<style>
.workspace-switch-dialog {max-width:calc(100vw - 24px);display:flex;flex-direction:column;max-height:90vh;margin-top:5vh!important}.workspace-switch-dialog .el-dialog__body{overflow:auto;min-height:0}.workspace-switch-dialog .el-dialog__footer{flex-shrink:0}.workspace-switch-dialog code{overflow-wrap:anywhere}.workspace-switch-dialog .el-select{max-width:100%}
</style>
