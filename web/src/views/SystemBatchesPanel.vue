<script setup lang="ts">
import { errorMessage } from '@/utils/errors'
import LoadState from '@/components/LoadState.vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import { systemBatches, type SystemBatch, type SystemBatchPhase } from '@/api/infrastructure'
import { useCompactLayout } from '@/composables/useCompactLayout'
import { formatClock, formatDateTime } from '@/utils/format'
import DurationSeconds from '@/components/DurationSeconds.vue'
import SystemBatchItemsDrawer from '@/views/SystemBatchItemsDrawer.vue'
import BatchAlertDialog from '@/components/BatchAlertDialog.vue'
import { useAuthStore } from '@/stores/auth'

// active：所在的 tab 是否正在显示；切走后不再定时刷新，切回来立即刷新一次。
const props = withDefaults(defineProps<{ active?: boolean }>(), { active: true })
const { t } = useI18n()
// 手机宽度下表格画成紧凑列表（styles/cards.css），时间、耗时用短写法，不能停止的批次不留停止按钮。
const compact = useCompactLayout()
// 大批量提醒的地址和密钥只有平台管理员能设。
const isPlatformAdmin = computed(() => useAuthStore().user?.role === 'platform_admin')
const alertOpen = ref(false)
const PER_PAGE = 20
const REFRESH_MS = 5000
// 这几种状态还会自己往前走，列表要跟着刷新；其余都是终态。
const LIVE: SystemBatchPhase[] = ['awaiting', 'running', 'paused']
const RESULTS = ['ok', 'failed', 'unknown', 'skipped'] as const

const rows = ref<SystemBatch[]>([])
// 页码只放在组件里：外层「业务系统」列表已经把 page 写进地址栏，这里再写会互相覆盖。
const page = ref(1), total = ref(0)
const loading = ref(false), error = ref('')
const stopping = ref<string | null>(null)
const detail = ref<SystemBatch | null>(null), detailOpen = ref(false)
function openItems(row: SystemBatch) { detail.value = row; detailOpen.value = true }
let timer: ReturnType<typeof setTimeout> | undefined
let generation = 0
let alive = true

function schedule() {
  clearTimeout(timer)
  if (alive && props.active && rows.value.some(row => LIVE.includes(row.phase))) timer = setTimeout(() => { void load(true) }, REFRESH_MS)
}
watch(() => props.active, active => { if (active) void load(true); else clearTimeout(timer) })

// quiet：定时刷新不盖加载遮罩，失败也不弹提示（保留上一次的列表，下一轮再试）。
async function load(quiet = false) {
  const request = ++generation
  clearTimeout(timer)
  if (!quiet) { loading.value = true; error.value = '' }
  try {
    const data = await systemBatches.list(page.value, PER_PAGE)
    if (request !== generation) return
    rows.value = data.items; total.value = data.total; error.value = ''
  } catch (e) {
    if (request !== generation || quiet) return
    error.value = errorMessage(e); ElMessage.error(error.value)
  } finally {
    if (request === generation) { loading.value = false; schedule() }
  }
}

const done = (row: SystemBatch) => Math.max(0, row.count - row.pending)
const percent = (row: SystemBatch) => row.count > 0 ? Math.min(100, Math.round(done(row) / row.count * 100)) : 0
const canStop = (row: SystemBatch) => (row.phase === 'running' || row.phase === 'paused') && !row.stopping && row.can_stop !== false
const phaseTag: Partial<Record<SystemBatchPhase, 'primary' | 'warning' | 'success'>> = { running: 'primary', paused: 'warning', finished: 'success' }
const statusTag = (row: SystemBatch) => row.stopping ? 'danger' : phaseTag[row.phase] ?? 'info'
function statusText(row: SystemBatch) {
  if (row.stopping) return t('systemBatches.stopping')
  const label = t(`systemBatches.phase.${row.phase}`)
  return row.phase === 'paused' && row.pause_reason ? `${label} · ${t(`systemBatches.pauseReason.${row.pause_reason}`)}` : label
}
const resultTag = { ok: 'success', failed: 'danger', unknown: 'warning', skipped: 'info' } as const

async function stop(row: SystemBatch) {
  if (stopping.value) return
  try {
    await ElMessageBox.confirm(t('systemBatches.stopConfirm', { n: row.pending }), t('systemBatches.stop'), {
      type: 'warning',
      confirmButtonText: t('common.confirm'),
      cancelButtonText: t('common.cancel'),
    })
  } catch {
    return
  }
  stopping.value = row.id
  try {
    // 确认框开着的时候列表可能已经被定时刷新换过一轮，按 id 换掉当前列表里的那一行。
    const updated = await systemBatches.stop(row.id)
    // 停止前发出的列表请求带回的是旧状态，作废它，免得「停止」按钮又亮回来。
    generation++; loading.value = false
    rows.value = rows.value.map(item => item.id === updated.id ? updated : item)
    ElMessage.success(t('systemBatches.stopRequested'))
    schedule()
  } catch (e) {
    // 409：批次刚好自己结束了，或别人已经点过停止，重取一次让列表对上。
    ElMessage.error(errorMessage(e))
    await load(true)
  } finally {
    stopping.value = null
  }
}

onMounted(() => { void load() })
onBeforeUnmount(() => { alive = false; clearTimeout(timer) })
</script>

<template>
  <div class="batches-panel">
    <div class="panel-header">
      <span class="panel-hint">{{ t('systemBatches.hint') }}</span>
      <div class="panel-actions">
        <el-button
          v-if="isPlatformAdmin"
          data-test="batch-alert"
          @click="alertOpen = true"
        >
          {{ t('batchAlert.title') }}
        </el-button>
        <el-button
          data-test="refresh-batches"
          @click="load()"
        >
          {{ t('common.refresh') }}
        </el-button>
      </div>
    </div>
    <LoadState
      :error="error"
      @retry="load()"
    />
    <el-table
      v-if="!error"
      v-loading="loading"
      class="cm-list batch-list"
      :data="rows"
      :empty-text="t('systemBatches.empty')"
    >
      <el-table-column
        class-name="cm-r3 cm-grow cm-sub batch-meta"
        width="170"
        :label="t('systemBatches.createdAt')"
      >
        <template #default="{ row }: { row: SystemBatch }">
          <span
            v-if="compact"
            :data-test="'batch-meta-' + row.id"
          >{{ formatClock(row.created_at) }} · {{ row.bot_name ?? '—' }} · {{ row.user_name ?? '—' }}<template v-if="row.duration_seconds !== null"> · <DurationSeconds :value="row.duration_seconds" />&nbsp;s</template></span>
          <template v-else>
            {{ formatDateTime(row.created_at) }}
          </template>
        </template>
      </el-table-column>
      <el-table-column
        class-name="cm-off"
        min-width="120"
        :label="t('systemBatches.bot')"
      >
        <template #default="{ row }: { row: SystemBatch }">
          {{ row.bot_name ?? '—' }}
        </template>
      </el-table-column>
      <el-table-column
        class-name="cm-off"
        min-width="100"
        :label="t('systemBatches.requester')"
      >
        <template #default="{ row }: { row: SystemBatch }">
          {{ row.user_name ?? '—' }}
        </template>
      </el-table-column>
      <el-table-column
        class-name="cm-r1 cm-grow batch-operation"
        min-width="200"
        :label="t('systemBatches.operation')"
      >
        <template #default="{ row }: { row: SystemBatch }">
          {{ row.system_name || row.system || '—' }} · {{ row.operation_summary || row.operation_id || '—' }}
        </template>
      </el-table-column>
      <el-table-column
        class-name="cm-r1 cm-end"
        min-width="150"
        :label="t('common.status')"
      >
        <template #default="{ row }: { row: SystemBatch }">
          <el-tag
            :data-test="'batch-status-' + row.id"
            :type="statusTag(row)"
          >
            {{ statusText(row) }}
          </el-tag>
        </template>
      </el-table-column>
      <el-table-column
        class-name="cm-r2 cm-grow batch-progress"
        min-width="170"
        :label="t('systemBatches.progress')"
      >
        <template #default="{ row }: { row: SystemBatch }">
          <div :data-test="'batch-progress-' + row.id">
            <span class="progress-count">{{ done(row) }} / {{ row.count }}</span>
            <el-progress
              :percentage="percent(row)"
              :show-text="false"
              :stroke-width="6"
            />
          </div>
        </template>
      </el-table-column>
      <el-table-column
        class-name="cm-r2 batch-result"
        min-width="220"
        :label="t('systemBatches.result')"
      >
        <template #default="{ row }: { row: SystemBatch }">
          <div
            class="results"
            :data-test="'batch-result-' + row.id"
          >
            <template
              v-for="key in RESULTS"
              :key="key"
            >
              <el-tag
                v-if="row[key] > 0"
                size="small"
                :type="resultTag[key]"
              >
                {{ t(`systemBatches.results.${key}`) }} {{ row[key] }}
              </el-tag>
            </template>
          </div>
        </template>
      </el-table-column>
      <el-table-column
        class-name="cm-off"
        width="110"
        align="right"
        :label="t('systemBatches.duration')"
      >
        <template #default="{ row }: { row: SystemBatch }">
          <DurationSeconds
            :data-test="'batch-duration-' + row.id"
            :value="row.duration_seconds"
          />
        </template>
      </el-table-column>
      <el-table-column
        class-name="cm-r3 cm-end batch-actions"
        width="140"
        :label="t('common.actions')"
        :fixed="compact ? false : 'right'"
      >
        <template #default="{ row }: { row: SystemBatch }">
          <el-button
            link
            :data-test="'batch-items-' + row.id"
            @click="openItems(row)"
          >
            {{ t('systemBatches.items') }}
          </el-button><el-button
            v-if="!compact || canStop(row)"
            link
            type="danger"
            :data-test="'stop-batch-' + row.id"
            :disabled="!canStop(row)"
            :loading="stopping === row.id"
            @click="stop(row)"
          >
            {{ t('systemBatches.stop') }}
          </el-button>
        </template>
      </el-table-column>
    </el-table>
    <el-pagination
      v-model:current-page="page"
      :total="total"
      :page-size="PER_PAGE"
      layout="prev, pager, next"
      hide-on-single-page
      @current-change="load()"
    />
    <SystemBatchItemsDrawer
      v-model="detailOpen"
      :batch="detail"
    />
    <BatchAlertDialog v-model="alertOpen" />
  </div>
</template>

<style scoped>
.panel-header { display: flex; align-items: center; justify-content: space-between; gap: 12px; margin-bottom: 12px; }
.panel-actions { display: flex; flex-shrink: 0; }
.panel-hint { color: var(--el-text-color-secondary); font-size: 13px; }
.results { display: flex; flex-wrap: wrap; gap: 4px; }
/* 手机：操作和状态一行；进度条和各结果数一行，放不下时结果换到下一行；时间、员工、发起人、耗时一行小字，右侧是按钮。 */
@media (max-width: 767px) {
  .panel-hint { display: none; }
  .panel-actions { flex: 1; }
  /* 操作至少占半行：状态文字太长时换到下一行，不把操作挤成一列。 */
  .batch-list :deep(.el-table__body .el-table__row > td.batch-operation) { flex-basis: 50%; font-weight: 600; overflow-wrap: anywhere; }
  .batch-list :deep(.el-table__body .el-table__row > td.batch-meta > .cell) { white-space: normal; overflow-wrap: anywhere; }
  .batch-list :deep(.batch-result) { margin-block: 3px; }
  .batch-list :deep(.batch-result:has(.results:empty)) { display: none; }
  .batch-list :deep(.el-table__body .el-table__row > td.batch-progress) { flex-basis: 130px; }
  .batch-list :deep(.batch-progress .cell > div) { display: flex; align-items: center; gap: 10px; }
  .batch-list :deep(.batch-progress .el-progress) { flex: 1; min-width: 40px; }
  .progress-count { flex: none; font-variant-numeric: tabular-nums; }
  .batch-list :deep(.batch-actions .cell) { display: flex; gap: 4px; }
  /* 按钮的可点区域放大到 40px 高，用负外边距抵消，不撑高这一行。 */
  .batch-list :deep(.batch-actions .el-button) { min-width: 40px; min-height: 40px; margin: -10px 0; padding: 0 6px; justify-content: center; }
  .batch-list :deep(.batch-actions .el-button > span) { white-space: nowrap; }
  .batch-list :deep(.batch-actions .el-button:last-child) { margin-right: -6px; }
}
</style>
