<script setup lang="ts">
import LoadState from '@/components/LoadState.vue'
import { computed, onMounted, ref, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import { bots as botsApi } from '@/api/admin'
import { autoSwitch, type AutoSwitchCandidate, type AutoSwitchEvent, type AutoSwitchGates, type AutoSwitchPending } from '@/api/autoSwitch'
import type { BotOut } from '@/api/types'
import { usePaged } from '@/composables/usePaged'
import { formatDateTime } from '@/utils/format'

/** 自动切换记录：额度用完时平台把员工换到了哪（或「只记录」时会换到哪），以及管理员迁出节点的结果。 */
const { t } = useI18n()

// 与 coreman/core/db/models/relay.py 的 AUTO_SWITCH_OUTCOMES / AUTO_SWITCH_TRIGGERS 一一对应。
const OUTCOMES = ['observed', 'switched', 'waiting', 'failed', 'skipped'] as const
const TRIGGERS = ['pre_turn', 'limit_hit', 'manual_evacuate', 'dispatcher_request', 'seat_paused', 'node_offline'] as const
// 另外三个开关：只能用设置接口或命令行改，这里只显示。
const GATES = ['session_state_mirror', 'workspace_delta_sync', 'workspace_env_carry'] as const

type Filters = { bot_id: string | null; outcome: string; trigger: string; since: string | null; until: string | null }

/** 空筛选项不进 query（同 AuditLogsView）。 */
function clean(q: Record<string, unknown>): Record<string, string | number | boolean> {
  return Object.fromEntries(
    Object.entries(q).filter(([, v]) => v !== '' && v !== null && v !== undefined),
  ) as Record<string, string | number | boolean>
}

const paged = usePaged<AutoSwitchEvent, Filters>((q) => autoSwitch.list(clean(q)), {
  bot_id: null,
  outcome: '',
  trigger: '',
  since: null,
  until: null,
})
const gates = ref<AutoSwitchGates | null>(null)
/** 排队中的切换：作业还没结束，下面的记录里还没有它。null 表示没取到（不显示这一栏）。 */
const pending = ref<AutoSwitchPending[] | null>(null)
const botList = ref<BotOut[]>([])
const modeType = computed(() => ({ on: 'success', observe: 'warning', off: 'info' } as const)[gates.value?.auto_switch_mode ?? 'observe'])
const filtered = computed(() => Object.values(paged.filters).some(v => v !== '' && v !== null))
/** 一条都没有时说明原因：筛选没命中、档位关着（不会有记录）、或者只是还没发生过。 */
const emptyText = computed(() => {
  if (filtered.value) return t('autoSwitch.emptyFiltered')
  return gates.value?.auto_switch_mode === 'off' ? t('autoSwitch.emptyOff') : t('autoSwitch.empty')
})

// el-date-picker 的 v-model 是 Date[]，后端要 ISO 字符串，中间过一层（同 AuditLogsView）。
const range = ref<[Date, Date] | null>(paged.filters.since && paged.filters.until ? [new Date(paged.filters.since), new Date(paged.filters.until)] : null)
watch(() => [paged.filters.since, paged.filters.until], ([since, until]) => {
  const next = since && until && Number.isFinite(Date.parse(since)) && Number.isFinite(Date.parse(until)) ? [new Date(since), new Date(until)] as [Date, Date] : null
  if (JSON.stringify(range.value) !== JSON.stringify(next)) range.value = next
})
watch(range, (v) => {
  paged.filters.since = v?.[0] ? v[0].toISOString() : null
  paged.filters.until = v?.[1] ? v[1].toISOString() : null
})

// el-table-column 会先拿 `{ row: {} }` 空跑一次 default 插槽：列上的翻译一律过这几个守卫。
function triggerLabel(trigger: string | undefined): string {
  return trigger ? t(`autoSwitch.triggers.${trigger}`) : '—'
}
function outcomeLabel(outcome: string | undefined): string {
  return outcome ? t(`autoSwitch.outcomes.${outcome}`) : '—'
}
function tierLabel(tier: number | null | undefined): string {
  return tier ? t(`autoSwitch.tiers.${tier}`) : '—'
}
const OUTCOME_TYPES = { observed: 'info', switched: 'success', waiting: 'warning', failed: 'danger', skipped: 'info' } as const
function outcomeType(outcome: string | undefined) {
  return OUTCOME_TYPES[outcome as keyof typeof OUTCOME_TYPES] ?? 'info'
}
/** 记录里的一头：运行时、席位、账号，有哪样写哪样。 */
function side(runtime: string | null | undefined, seat: string | null | undefined, account: string | null | undefined): string {
  return [runtime, seat ? t('autoSwitch.seat', { id: seat }) : '', account].filter(Boolean).join(' · ') || '—'
}
type Sides = Pick<AutoSwitchEvent, 'from_runtime' | 'from_seat_id' | 'from_account' | 'tier' | 'kind' | 'target_runtime' | 'target_seat_id' | 'target_account'>
function sourceOf(row: Sides): string {
  return side(row.from_runtime, row.from_seat_id, row.from_account)
}
function targetOf(row: Sides): string {
  if (row.tier == null) return t('autoSwitch.noTarget')
  return side(row.target_runtime, row.kind === 'seat' ? row.target_seat_id : null, row.target_account)
}
function durationOf(row: AutoSwitchEvent): string {
  return row.duration_ms == null ? '—' : `${(row.duration_ms / 1000).toFixed(1)}s`
}
/** 说明：失败或跳过的原因；在等额度的写预计恢复时间。 */
function noteOf(row: AutoSwitchEvent): string {
  const parts = [row.error ?? '']
  if (row.resume_at) parts.push(t('autoSwitch.resumeAt', { time: formatDateTime(row.resume_at) }))
  return parts.filter(Boolean).join(' · ') || '—'
}
function planOf(row: AutoSwitchEvent): AutoSwitchCandidate[] {
  return row.detail?.plan ?? []
}
/** 当时排出了几个候选：切换作业的结论不存方案，只记着排作业时的个数。 */
function candidateCount(row: AutoSwitchEvent): number {
  const atDecision = row.detail?.candidates_at_decision
  return typeof atDecision === 'number' ? atDecision : (row.detail?.candidates ?? planOf(row).length)
}
function candidateTarget(c: AutoSwitchCandidate): string {
  return side(`${c.node_name} / ${c.provider}`, c.kind === 'seat' ? c.seat_id : null, c.account)
}
function capacityLabel(c: AutoSwitchCandidate): string {
  const label = t(`autoSwitch.capacity.${c.capacity}`)
  return c.used == null ? label : `${label} · ${Math.round(c.used)}%`
}

async function loadPending() {
  try { pending.value = (await autoSwitch.pending()).items } catch { /* 这一栏不显示，不影响记录 */ }
}
function search() {
  paged.page.value = 1
  paged.load()
  loadPending()
}
function resetFilters() {
  paged.reset()
  range.value = null
  paged.load()
  loadPending()
}
function onPageChange(p: number) {
  paged.page.value = p
  paged.load()
}
function onSizeChange(size: number) {
  paged.perPage.value = size
  paged.page.value = 1
  paged.load()
}

onMounted(async () => {
  paged.load()
  loadPending()
  // 开关与员工下拉各自加载：哪个失败都不影响列表。
  try { gates.value = await autoSwitch.gates() } catch { /* 顶上那一栏不显示 */ }
  try { botList.value = (await botsApi.list({ scope: 'all', per_page: 200 })).items } catch { /* 仍可不按员工筛选 */ }
})

defineExpose({ paged, range })
</script>

<template>
  <div class="auto-switch-view">
    <div class="page-header cm-page-header">
      <h2>{{ t('autoSwitch.title') }}</h2>
      <p class="cm-page-intro">
        {{ t('autoSwitch.intro') }}
      </p>
    </div>

    <section
      v-if="gates"
      class="gates"
      data-test="auto-switch-gates"
    >
      <div class="gate-mode">
        <span>{{ t('autoSwitch.mode') }}</span>
        <el-tag
          :type="modeType"
          size="large"
          effect="dark"
          data-test="auto-switch-current-mode"
        >
          {{ t(`settings.autoSwitchModes.${gates.auto_switch_mode}`) }}
        </el-tag>
        <span class="muted">{{ t(`autoSwitch.modeHint.${gates.auto_switch_mode}`) }}</span>
        <router-link
          to="/settings"
          data-test="auto-switch-settings"
        >
          {{ t('autoSwitch.changeMode') }}
        </router-link>
      </div>
      <div class="gate-others">
        <el-tag
          v-for="key in GATES"
          :key="key"
          :type="gates[key] === 'on' ? 'success' : 'info'"
          :data-test="'gate-' + key"
        >
          {{ t(`autoSwitch.gates.${key}`) }}：{{ t(gates[key] === 'on' ? 'autoSwitch.on' : 'autoSwitch.off') }}
        </el-tag>
        <el-tag
          :type="gates.handoff_summary ? 'success' : 'info'"
          data-test="gate-handoff_summary"
        >
          {{ t('autoSwitch.gates.handoff_summary') }}：{{ t(gates.handoff_summary ? 'autoSwitch.configured' : 'autoSwitch.notConfigured') }}
        </el-tag>
      </div>
      <p class="muted">
        {{ t('autoSwitch.gatesHint') }}
      </p>
    </section>

    <section
      v-if="pending"
      class="pending"
      data-test="auto-switch-pending"
    >
      <h3>{{ t('autoSwitch.pending.title') }}<span class="count">{{ pending.length }}</span></h3>
      <p class="muted">
        {{ t('autoSwitch.pending.hint') }}
      </p>
      <el-table
        v-if="pending.length"
        :data="pending"
        row-key="task_id"
        size="small"
      >
        <el-table-column
          :label="t('autoSwitch.pending.queuedAt')"
          width="170"
        >
          <template #default="{ row }: { row: AutoSwitchPending }">
            {{ row.queued_at ? formatDateTime(row.queued_at) : '—' }}
          </template>
        </el-table-column>
        <el-table-column
          :label="t('autoSwitch.bot')"
          min-width="120"
        >
          <template #default="{ row }: { row: AutoSwitchPending }">
            {{ row.bot_name || row.bot_id }}
          </template>
        </el-table-column>
        <el-table-column
          :label="t('autoSwitch.trigger')"
          width="110"
        >
          <template #default="{ row }: { row: AutoSwitchPending }">
            {{ triggerLabel(row.trigger) }}
          </template>
        </el-table-column>
        <el-table-column
          :label="t('autoSwitch.tier')"
          width="130"
        >
          <template #default="{ row }: { row: AutoSwitchPending }">
            {{ tierLabel(row.tier) }}
          </template>
        </el-table-column>
        <el-table-column
          :label="t('autoSwitch.fromTo')"
          min-width="280"
        >
          <template #default="{ row }: { row: AutoSwitchPending }">
            <div>{{ sourceOf(row) }}</div>
            <div>→ {{ targetOf(row) }}</div>
          </template>
        </el-table-column>
        <el-table-column
          :label="t('autoSwitch.outcome')"
          min-width="200"
        >
          <template #default="{ row }: { row: AutoSwitchPending }">
            <template v-if="row.state">
              <el-tag
                :type="row.state === 'running' ? 'primary' : 'warning'"
                size="small"
                data-test="pending-state"
              >
                {{ t(`autoSwitch.pending.state.${row.state}`) }}
              </el-tag>
              <el-tag
                v-if="row.lossy"
                size="small"
                type="warning"
              >
                {{ t('autoSwitch.lossy') }}
              </el-tag>
              <div class="muted">
                {{ t(`autoSwitch.pending.stateHint.${row.state}`) }}
              </div>
            </template>
          </template>
        </el-table-column>
      </el-table>
      <p
        v-else
        class="muted"
        data-test="auto-switch-pending-empty"
      >
        {{ t('autoSwitch.pending.empty') }}
      </p>
    </section>

    <el-form
      :inline="true"
      @submit.prevent
    >
      <el-form-item
        :label="t('autoSwitch.bot')"
        data-test="filter-bot"
      >
        <el-select
          v-model="paged.filters.bot_id"
          filterable
          clearable
          style="width: 200px"
        >
          <el-option
            v-for="b in botList"
            :key="b.id"
            :label="b.name"
            :value="b.id"
          />
        </el-select>
      </el-form-item>
      <el-form-item
        :label="t('autoSwitch.outcome')"
        data-test="filter-outcome"
      >
        <el-select
          v-model="paged.filters.outcome"
          clearable
          style="width: 150px"
        >
          <el-option
            v-for="o in OUTCOMES"
            :key="o"
            :label="t(`autoSwitch.outcomes.${o}`)"
            :value="o"
          />
        </el-select>
      </el-form-item>
      <el-form-item
        :label="t('autoSwitch.trigger')"
        data-test="filter-trigger"
      >
        <el-select
          v-model="paged.filters.trigger"
          clearable
          style="width: 150px"
        >
          <el-option
            v-for="g in TRIGGERS"
            :key="g"
            :label="t(`autoSwitch.triggers.${g}`)"
            :value="g"
          />
        </el-select>
      </el-form-item>
      <el-form-item
        :label="t('audit.timeRange')"
        data-test="filter-range"
      >
        <el-date-picker
          v-model="range"
          type="datetimerange"
          unlink-panels
          :start-placeholder="t('audit.since')"
          :end-placeholder="t('audit.until')"
        />
      </el-form-item>
      <el-form-item>
        <el-button
          type="primary"
          data-test="search"
          @click="search"
        >
          {{ t('common.search') }}
        </el-button>
        <el-button
          data-test="reset"
          @click="resetFilters"
        >
          {{ t('common.reset') }}
        </el-button>
      </el-form-item>
    </el-form>

    <LoadState
      :error="paged.error.value"
      @retry="paged.load"
    />
    <el-table
      v-loading="paged.loading.value"
      :data="paged.items.value"
      row-key="id"
      :empty-text="emptyText"
    >
      <el-table-column
        type="expand"
        :label="t('autoSwitch.plan')"
        width="80"
      >
        <template #default="{ row }: { row: AutoSwitchEvent }">
          <div
            class="plan"
            data-test="auto-switch-plan"
          >
            <p class="muted">
              {{ t('autoSwitch.planHint', { n: candidateCount(row) }) }}
            </p>
            <table v-if="planOf(row).length">
              <thead>
                <tr>
                  <th>#</th>
                  <th>{{ t('autoSwitch.tier') }}</th>
                  <th>{{ t('autoSwitch.to') }}</th>
                  <th>{{ t('autoSwitch.capacityTitle') }}</th>
                  <th>{{ t('autoSwitch.bound') }}</th>
                  <th>{{ t('autoSwitch.flags') }}</th>
                </tr>
              </thead>
              <tbody>
                <tr
                  v-for="(c, i) in planOf(row)"
                  :key="i"
                  data-test="plan-candidate"
                >
                  <td>{{ i + 1 }}</td>
                  <td>{{ tierLabel(c.tier) }}</td>
                  <td>{{ candidateTarget(c) }}</td>
                  <td>{{ capacityLabel(c) }}</td>
                  <td>{{ c.kind === 'relay' ? (c.bound ?? 0) : '—' }}</td>
                  <td>
                    <el-tag
                      v-if="c.lossy"
                      size="small"
                      type="warning"
                    >
                      {{ t('autoSwitch.lossy') }}
                    </el-tag>
                    <el-tag
                      v-if="c.rebind"
                      size="small"
                      type="success"
                    >
                      {{ t('autoSwitch.rebind') }}
                    </el-tag>
                    <el-tag
                      v-if="c.needs_probe"
                      size="small"
                      type="info"
                    >
                      {{ t('autoSwitch.needsProbe') }}
                    </el-tag>
                  </td>
                </tr>
              </tbody>
            </table>
            <span
              v-else
              class="muted"
            >{{ t('autoSwitch.noPlan') }}</span>
          </div>
        </template>
      </el-table-column>
      <el-table-column
        :label="t('audit.time')"
        width="170"
      >
        <template #default="{ row }: { row: AutoSwitchEvent }">
          {{ formatDateTime(row.created_at) }}
        </template>
      </el-table-column>
      <el-table-column
        :label="t('autoSwitch.bot')"
        min-width="120"
      >
        <template #default="{ row }: { row: AutoSwitchEvent }">
          {{ row.bot_name || row.bot_id }}
        </template>
      </el-table-column>
      <el-table-column
        :label="t('autoSwitch.trigger')"
        width="110"
      >
        <template #default="{ row }: { row: AutoSwitchEvent }">
          {{ triggerLabel(row.trigger) }}
        </template>
      </el-table-column>
      <el-table-column
        :label="t('autoSwitch.tier')"
        width="130"
      >
        <template #default="{ row }: { row: AutoSwitchEvent }">
          {{ tierLabel(row.tier) }}
        </template>
      </el-table-column>
      <el-table-column
        :label="t('autoSwitch.fromTo')"
        min-width="280"
      >
        <template #default="{ row }: { row: AutoSwitchEvent }">
          <div>{{ sourceOf(row) }}</div>
          <div>→ {{ targetOf(row) }}</div>
        </template>
      </el-table-column>
      <el-table-column
        :label="t('autoSwitch.outcome')"
        width="130"
      >
        <template #default="{ row }: { row: AutoSwitchEvent }">
          <el-tag
            :type="outcomeType(row.outcome)"
            size="small"
          >
            {{ outcomeLabel(row.outcome) }}
          </el-tag>
          <el-tag
            v-if="row.lossy"
            size="small"
            type="warning"
          >
            {{ t('autoSwitch.lossy') }}
          </el-tag>
        </template>
      </el-table-column>
      <el-table-column
        :label="t('autoSwitch.duration')"
        width="90"
      >
        <template #default="{ row }: { row: AutoSwitchEvent }">
          {{ durationOf(row) }}
        </template>
      </el-table-column>
      <el-table-column
        :label="t('autoSwitch.note')"
        min-width="200"
      >
        <template #default="{ row }: { row: AutoSwitchEvent }">
          {{ noteOf(row) }}
        </template>
      </el-table-column>
    </el-table>

    <el-pagination
      :total="paged.total.value"
      :current-page="paged.page.value"
      :page-size="paged.perPage.value"
      :page-sizes="[20, 50, 100, 200]"
      layout="total, prev, pager, next, sizes"
      @current-change="onPageChange"
      @size-change="onSizeChange"
    />
  </div>
</template>

<style scoped>
.muted { color: var(--el-text-color-secondary); font-size: 12px; }
.gates { margin-bottom: 16px; padding: 12px 16px; border: 1px solid var(--el-border-color-lighter); border-radius: 6px; }
.gate-mode { display: flex; align-items: center; flex-wrap: wrap; gap: 10px; }
.gate-others { display: flex; flex-wrap: wrap; gap: 8px; margin: 10px 0 6px; }
.gates p { margin: 0; }
.pending { margin-bottom: 16px; }
.pending h3 { margin: 0 0 4px; font-size: 15px; }
.pending .count { margin-left: 6px; color: var(--el-text-color-secondary); font-weight: normal; }
.pending > p { margin: 0 0 8px; }
.plan { padding: 4px 12px 8px; }
.plan table { border-collapse: collapse; font-size: 12px; }
.plan th, .plan td { padding: 4px 12px 4px 0; text-align: left; vertical-align: top; }
.plan p { margin: 0 0 6px; }
</style>
