<script setup lang="ts">
import { computed, nextTick, ref, watch } from 'vue'
import { ElMessage, ElMessageBox, type TableInstance } from 'element-plus'
import { Right } from '@element-plus/icons-vue'
import { useI18n } from 'vue-i18n'
import { runtimeRebalance, type RebalanceItem, type RebalancePlan, type RebalancePool, type RebalanceSide } from '@/api/runtimeNodes'
import { errorMessage } from '@/utils/errors'
import { formatDateTime } from '@/utils/format'
import { providerIcon, providerLabel } from '@/utils/models'

/**
 * 按各账号剩余额度与员工用量重新分配运行时：打开就算一次方案（只读），要换的员工默认勾上
 * （只是为了换到更优先的 AI 的不勾：那不是非挪不可，又要换 AI），人可以去掉不想动的、勾上
 * 想换的，点保存给勾选的员工各排一个切换作业。只给平台管理员与 AI 委员会。
 */
const props = defineProps<{ visible: boolean }>()
const emit = defineEmits<{ 'update:visible': [boolean]; changed: [] }>()
const { t, locale } = useI18n()

const plan = ref<RebalancePlan | null>(null)
const loading = ref(false)
const saving = ref(false)
const error = ref('')
const changedOnly = ref(true)
const selected = ref<RebalanceItem[]>([])
const table = ref<TableInstance>()
let seq = 0

const changes = computed(() => plan.value?.items.filter(i => i.changed) ?? [])
const rows = computed(() => (changedOnly.value ? changes.value : plan.value?.items ?? []))

async function compute() {
  const mine = ++seq
  loading.value = true
  error.value = ''
  try {
    const data = await runtimeRebalance.plan()
    if (mine !== seq) return
    clearPicked()
    plan.value = data
    await nextTick()
    selectAllChanges()
  } catch (e) {
    if (mine === seq) { clearPicked(); plan.value = null; error.value = errorMessage(e) }
  } finally {
    if (mine === seq) loading.value = false
  }
}
/** 换方案前先清掉勾选：表格会留住旧方案的行，不清就按旧方案计数和提交。 */
function clearPicked() {
  table.value?.clearSelection()
  selected.value = []
}
/** 要换的员工默认选上，只是为了换到更优先的 AI 的除外；切换「只看要换的」后表格重建，按之前的勾选恢复。 */
function selectAllChanges(keep?: Set<string>) {
  const tbl = table.value
  if (!tbl) return
  for (const row of rows.value) {
    if (row.changed) tbl.toggleRowSelection(row, keep ? keep.has(row.bot_id) : row.reason !== 'priority')
  }
}
watch(() => props.visible, v => { if (v) { changedOnly.value = true; void compute() } }, { immediate: true })
watch(changedOnly, async () => {
  const keep = new Set(selected.value.map(r => r.bot_id))
  await nextTick()
  selectAllChanges(keep)
})

async function save() {
  const picked = selected.value.filter(r => r.changed)
  if (!picked.length || saving.value) return
  try {
    await ElMessageBox.confirm(t('runtimeRebalance.confirm', { n: picked.length }), t('runtimeRebalance.title'), {
      type: 'warning', confirmButtonText: t('common.confirm'), cancelButtonText: t('common.cancel'),
    })
  } catch {
    return
  }
  saving.value = true
  try {
    const result = await runtimeRebalance.apply(picked.map(r => ({
      bot_id: r.bot_id, from_relay_id: r.from.relay_id, to_relay_id: r.to.relay_id, model: r.to.model,
    })))
    const names = new Map(picked.map(r => [r.bot_id, r.name]))
    const queued = result.counts.queued ?? 0
    const missed = result.items.filter(i => i.status !== 'queued')
    if (queued) ElMessage.success(t('runtimeRebalance.queued', { n: queued }))
    if (missed.length) {
      const lines = missed.map(i => `${names.get(i.bot_id) ?? i.bot_id}：${i.reason ?? i.status}`)
      await ElMessageBox.alert([t('runtimeRebalance.partial', { n: missed.length }), ...lines].join('\n'), t('runtimeRebalance.title'), {
        type: 'warning', customStyle: { whiteSpace: 'pre-line' },
      }).catch(() => undefined)
    }
    emit('changed')
    if (!missed.length) emit('update:visible', false)
    else void compute()
  } catch (e) {
    ElMessage.error(errorMessage(e))
  } finally {
    saving.value = false
  }
}

const compact = (value: number) => new Intl.NumberFormat(locale.value, { notation: 'compact', maximumFractionDigits: 0 }).format(value)
const pct = (value: number | null) => (value == null ? '—' : `${Math.round(value)}%`)
/** 用量条的颜色：到 7 天计划上限算紧张，到 100% 算超出。 */
function level(value: number | null): 'ok' | 'warn' | 'over' {
  if (value == null) return 'ok'
  if (value >= 100) return 'over'
  return value > (plan.value?.target_pct ?? 90) ? 'warn' : 'ok'
}
const barWidth = (value: number | null) => `${Math.min(100, Math.max(0, value ?? 0))}%`
const reasonType = (row: RebalanceItem) => (!row.movable ? 'info' : row.changed ? 'warning' : 'success')
function sideTitle(side: RebalanceSide) {
  return `${providerLabel(side.provider)} · ${side.runtime} · ${side.model ?? '—'}`
}
function poolTitle(pool: RebalancePool) {
  const capacity = pool.capacity_tokens == null ? '' : `${t('runtimeRebalance.capacity')} ${compact(pool.capacity_tokens)} · `
  return capacity + t(`runtimeRebalance.capacitySource.${pool.capacity_source}`)
}
const selectable = (row: RebalanceItem) => row.changed
const rowClass = ({ row }: { row: RebalanceItem }) => (row.changed ? 'changed-row' : '')
const pickedCount = computed(() => selected.value.filter(r => r.changed).length)
</script>

<template>
  <el-dialog
    :model-value="visible"
    :title="t('runtimeRebalance.title')"
    width="min(1440px, 96vw)"
    align-center
    data-test="runtime-rebalance-dialog"
    @update:model-value="emit('update:visible', $event)"
  >
    <p class="muted intro">
      {{ t('runtimeRebalance.intro', { pct: plan?.target_pct ?? 90, fill: plan?.fill_pct ?? 70 }) }}
    </p>
    <el-alert
      v-if="error"
      type="error"
      :closable="false"
      :title="error"
    />
    <div
      v-else
      v-loading="loading"
      class="body"
    >
      <template v-if="plan">
        <h4>{{ t('runtimeRebalance.pools') }}</h4>
        <el-table
          :data="plan.pools"
          size="small"
          data-test="rebalance-pools"
        >
          <el-table-column
            :label="t('runtimeRebalance.account')"
            min-width="260"
          >
            <template #default="{ row }: { row: RebalancePool }">
              <div
                class="side"
                :title="poolTitle(row)"
              >
                <img
                  :src="providerIcon(row.provider)"
                  alt=""
                  width="18"
                  height="18"
                >
                <span class="ellipsis">{{ row.account }}</span>
              </div>
            </template>
          </el-table-column>
          <el-table-column
            :label="t('runtimeRebalance.runtimes')"
            min-width="200"
          >
            <template #default="{ row }: { row: RebalancePool }">
              <span class="ellipsis">{{ row.runtimes.map(r => r.name.split(' / ')[0]).join('、') }}</span>
            </template>
          </el-table-column>
          <el-table-column
            :label="t('runtimeRebalance.used7d')"
            width="150"
            align="right"
          >
            <template #default="{ row }: { row: RebalancePool }">
              <span :title="row.resets_7d ? t('runtimeRebalance.resets', { time: formatDateTime(row.resets_7d) }) : ''">{{ pct(row.used_7d) }}</span>
            </template>
          </el-table-column>
          <el-table-column
            :label="t('runtimeRebalance.used5h')"
            width="150"
            align="right"
          >
            <template #default="{ row }: { row: RebalancePool }">
              <span :title="row.resets_5h ? t('runtimeRebalance.resets', { time: formatDateTime(row.resets_5h) }) : ''">{{ pct(row.used_5h) }}</span>
            </template>
          </el-table-column>
          <el-table-column
            :label="t('runtimeRebalance.projected')"
            min-width="320"
          >
            <template #default="{ row }: { row: RebalancePool }">
              <div
                class="projection"
                :title="poolTitle(row)"
              >
                <div class="track">
                  <div
                    class="bar before"
                    :style="{ width: barWidth(row.projected_before) }"
                  />
                  <div
                    class="bar after"
                    :class="level(row.projected_after)"
                    data-test="rebalance-after-bar"
                    :style="{ width: barWidth(row.projected_after) }"
                  />
                </div>
                <span class="nums">
                  {{ pct(row.projected_before) }}
                  <el-icon><Right /></el-icon>
                  <strong :class="level(row.projected_after)">{{ pct(row.projected_after) }}</strong>
                </span>
              </div>
            </template>
          </el-table-column>
          <el-table-column
            :label="t('runtimeRebalance.week')"
            width="170"
            align="right"
          >
            <template #default="{ row }: { row: RebalancePool }">
              <span
                class="nums"
                :title="t('runtimeRebalance.weekHint')"
                data-test="rebalance-week"
              >
                {{ pct(row.week_before) }}
                <el-icon><Right /></el-icon>
                <strong :class="level(row.week_after)">{{ pct(row.week_after) }}</strong>
              </span>
            </template>
          </el-table-column>
          <el-table-column
            :label="t('runtimeRebalance.peak')"
            width="170"
            align="right"
          >
            <template #default="{ row }: { row: RebalancePool }">
              <span
                class="nums"
                :title="t('runtimeRebalance.peakHint')"
                data-test="rebalance-peak"
              >
                {{ pct(row.peak_before) }}
                <el-icon><Right /></el-icon>
                <strong :class="level(row.peak_after)">{{ pct(row.peak_after) }}</strong>
              </span>
            </template>
          </el-table-column>
          <el-table-column
            :label="t('runtimeRebalance.bots')"
            width="160"
            align="center"
          >
            <template #default="{ row }: { row: RebalancePool }">
              {{ row.bots_before }} → <strong>{{ row.bots_after }}</strong>
            </template>
          </el-table-column>
        </el-table>

        <div class="head">
          <h4>
            {{ changes.length ? t('runtimeRebalance.changes', { n: changes.length }) : t('runtimeRebalance.noChanges') }}
          </h4>
          <el-switch
            v-model="changedOnly"
            :active-text="t('runtimeRebalance.changedOnly')"
          />
          <small class="muted">{{ t('runtimeRebalance.computedAt', { time: formatDateTime(plan.computed_at) }) }}</small>
          <small
            v-if="plan.assistants"
            class="muted"
          >{{ t('runtimeRebalance.assistants', { n: plan.assistants }) }}</small>
        </div>
        <el-table
          ref="table"
          :data="rows"
          row-key="bot_id"
          size="small"
          max-height="calc(100vh - 460px)"
          :row-class-name="rowClass"
          :empty-text="t('runtimeRebalance.noChanges')"
          data-test="rebalance-items"
          @selection-change="selected = $event"
        >
          <el-table-column
            type="selection"
            width="44"
            :selectable="selectable"
            reserve-selection
          />
          <el-table-column
            :label="t('runtimeRebalance.employees')"
            min-width="200"
          >
            <template #default="{ row }: { row: RebalanceItem }">
              <div class="side">
                <el-avatar
                  :size="22"
                  :src="row.avatar_url ?? undefined"
                >
                  {{ row.name.slice(0, 1) }}
                </el-avatar>
                <router-link
                  class="ellipsis"
                  :to="{ name: 'bot-detail', params: { id: row.bot_id } }"
                  :title="row.bot_key"
                >
                  {{ row.name }}
                </router-link>
                <el-tag
                  v-if="row.model_pinned"
                  size="small"
                  type="info"
                >
                  {{ t('runtimeRebalance.pinned') }}
                </el-tag>
              </div>
            </template>
          </el-table-column>
          <el-table-column
            :label="t('runtimeRebalance.weekly')"
            width="130"
            align="right"
          >
            <template #default="{ row }: { row: RebalanceItem }">
              <span :title="row.weekly_tokens.toLocaleString()">{{ compact(row.weekly_tokens) }}</span>
            </template>
          </el-table-column>
          <el-table-column
            :label="t('runtimeRebalance.from')"
            min-width="300"
          >
            <template #default="{ row }: { row: RebalanceItem }">
              <div
                class="side"
                :title="sideTitle(row.from)"
              >
                <img
                  :src="providerIcon(row.from.provider)"
                  alt=""
                  width="18"
                  height="18"
                >
                <span>{{ row.from.runtime.split(' / ')[0] }}</span>
                <span class="model ellipsis">{{ row.from.model }}</span>
              </div>
            </template>
          </el-table-column>
          <el-table-column
            :label="t('runtimeRebalance.to')"
            min-width="340"
          >
            <template #default="{ row }: { row: RebalanceItem }">
              <div
                v-if="row.changed"
                class="side to"
                :title="sideTitle(row.to)"
                data-test="rebalance-target"
              >
                <el-icon class="arrow">
                  <Right />
                </el-icon>
                <img
                  :src="providerIcon(row.to.provider)"
                  alt=""
                  width="18"
                  height="18"
                >
                <strong>{{ row.to.runtime.split(' / ')[0] }}</strong>
                <span
                  class="model ellipsis"
                  :class="{ diff: row.to.model !== row.from.model }"
                >{{ row.to.model }}</span>
                <el-tag
                  v-if="row.lossy"
                  size="small"
                  type="danger"
                >
                  {{ t('runtimeRebalance.lossy') }}
                </el-tag>
              </div>
              <span
                v-else
                class="muted"
              >{{ t('runtimeRebalance.stay') }}</span>
            </template>
          </el-table-column>
          <el-table-column
            :label="t('runtimeRebalance.reason')"
            min-width="200"
          >
            <template #default="{ row }: { row: RebalanceItem }">
              <el-tag
                v-if="row.reason"
                size="small"
                :type="reasonType(row)"
              >
                {{ t(`runtimeRebalance.reasons.${row.reason}`) }}
              </el-tag>
            </template>
          </el-table-column>
        </el-table>
      </template>
    </div>
    <template #footer>
      <el-button
        :loading="loading"
        @click="compute()"
      >
        {{ t('runtimeRebalance.recompute') }}
      </el-button>
      <el-button @click="emit('update:visible', false)">
        {{ t('common.cancel') }}
      </el-button>
      <el-button
        type="primary"
        :disabled="!pickedCount || loading"
        :loading="saving"
        data-test="rebalance-save"
        @click="save()"
      >
        {{ t('runtimeRebalance.save', { n: pickedCount }) }}
      </el-button>
    </template>
  </el-dialog>
</template>

<style scoped>
.intro { margin: 0 0 12px; }
.muted { color: var(--el-text-color-secondary); }
.body { min-height: 120px; }
h4 { margin: 8px 0; }
.head { display: flex; align-items: center; gap: 16px; flex-wrap: wrap; margin: 16px 0 8px; }
.side { display: flex; align-items: center; gap: 6px; min-width: 0; }
.side.to strong { color: var(--el-color-primary); }
.arrow { color: var(--el-color-warning); }
.model { color: var(--el-text-color-secondary); }
.model.diff { color: var(--el-color-danger); font-weight: 600; }
.projection { display: flex; align-items: center; gap: 10px; }
.track { position: relative; flex: 1; height: 10px; border-radius: 5px; background: var(--el-fill-color); overflow: hidden; }
.bar { position: absolute; left: 0; top: 0; height: 100%; border-radius: 5px; }
.bar.before { background: var(--el-fill-color-darker); }
.bar.after { height: 50%; top: 25%; }
.bar.after.ok { background-color: var(--el-color-success); }
.bar.after.warn { background-color: var(--el-color-warning); }
.bar.after.over { background-color: var(--el-color-danger); }
strong.ok { color: var(--el-color-success); }
strong.warn { color: var(--el-color-warning); }
strong.over { color: var(--el-color-danger); }
.nums { display: inline-flex; align-items: center; gap: 4px; min-width: 110px; justify-content: flex-end; }
:deep(.el-table .cell) { white-space: nowrap; }
:deep(.changed-row) { --el-table-tr-bg-color: var(--el-color-warning-light-9); }
.ellipsis { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
</style>
