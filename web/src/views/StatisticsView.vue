<script setup lang="ts">
import { displayZone } from '@/utils/displayZone'
import { errorMessage } from '@/utils/errors'
import LoadState from '@/components/LoadState.vue'
import RankMedal from '@/components/RankMedal.vue'
import { useCompactLayout } from '@/composables/useCompactLayout'
import { useListQuery } from '@/composables/useListQuery'
import { computed, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import { ElMessage } from 'element-plus'
import { useI18n } from 'vue-i18n'
import { statistics, tokenKeys, totalTokens, type Statistics, type ModelPrice } from '@/api/statistics'
import { useAuthStore } from '@/stores/auth'
const { t, locale } = useI18n()
const auth = useAuthStore()
// 手机上排行的数字用紧凑写法（如 1.2亿），两行放得下。
const compact = useCompactLayout()
const manager = computed(() => ['ai_committee', 'platform_admin'].includes(auth.user?.role ?? ''))
const data = ref<Statistics | null>(null), prices = ref<ModelPrice[]>([])
const busy = ref(false), editing = ref(false), saving = ref(false)
const range = ref<string[]>([])
const metric = ref<'tokens' | 'messages' | 'users' | 'bots'>('tokens')
const ranking = ref('users')
const today = () => new Date().toISOString().slice(0, 10)
const emptyPrice = (): ModelPrice => ({ provider: 'claude', model: '', effective_from: today(), input_usd: '', output_usd: '', cache_read_usd: '', cache_write_usd: '', version: 0, source: 'custom' })
const price = reactive<ModelPrice>(emptyPrice())
// 调整内置价 = 为同一模型新增一条自定义价格：模型固定，生效日默认今天。
const lockModel = ref(false)
const money = (value: number | null) => value == null ? t('statistics.unknown') : `$${Math.round(value).toLocaleString()}`
const number = (value: number | null) => value == null ? t('statistics.unknown') : value.toLocaleString()
const fail = (e: unknown) => ElMessage.error(errorMessage(e))
// 顶栏所选时区的今天，与后端按时区切日的口径一致。
const todayIn = (zone: string) => new Intl.DateTimeFormat('en-CA', { timeZone: zone, year: 'numeric', month: '2-digit', day: '2-digit' }).format(new Date())
// 只看一天（如「今日使用情况」）时按小时画柱，否则按天。
const hourly = computed(() => !!data.value && data.value.start === data.value.end)
const chart = computed(() => {
  if (!data.value) return []
  const pick = (row: Statistics['total']) => metric.value === 'tokens' ? totalTokens(row) : row[metric.value]
  if (hourly.value) {
    const values = new Map((data.value.hourly ?? []).map(row => [row.hour, pick(row)]))
    return Array.from({ length: 24 }, (_, hour) => { const label = `${String(hour).padStart(2, '0')}:00`; return { key: label, label, title: `${data.value!.start} ${label}`, value: values.get(hour) ?? 0 } })
  }
  const first = Date.parse(data.value.start), last = Date.parse(data.value.end)
  const values = new Map(data.value.daily.map(row => [row.day, pick(row)]))
  return Array.from({ length: Math.round((last - first) / 86400000) + 1 }, (_, index) => { const day = new Date(first + index * 86400000).toISOString().slice(0, 10); return { key: day, label: day.slice(5), title: day, value: values.get(day) ?? 0 } })
})
const peak = computed(() => Math.max(1, ...chart.value.map(row => row.value)))
const chartHost = ref<HTMLElement>()
const chartWidth = ref(800)
let chartObserver: ResizeObserver | undefined
watch(chartHost, (host) => {
  chartObserver?.disconnect()
  if (!host) return
  chartWidth.value = Math.max(240, host.clientWidth)
  chartObserver = new ResizeObserver(([entry]) => { if (entry) chartWidth.value = Math.max(240, entry.contentRect.width) })
  chartObserver.observe(host)
})
onBeforeUnmount(() => chartObserver?.disconnect())
const plotWidth = computed(() => chartWidth.value - 64)
const barStep = computed(() => plotWidth.value / Math.max(1, chart.value.length))
const barWidth = computed(() => Math.min(32, Math.max(1, barStep.value * 0.64)))
const labelEvery = computed(() => Math.max(1, Math.ceil(chart.value.length / Math.max(2, Math.floor(plotWidth.value / 85)))))
// 刻度取 1/2/2.5/5×10^n，Token 量级上亿时纵轴也是整数。
const axisMax = computed(() => {
  const raw = peak.value / 4, magnitude = 10 ** Math.floor(Math.log10(Math.max(1, raw)))
  const step = [1, 2, 2.5, 5, 10].map(m => m * magnitude).find(v => v >= raw && Number.isInteger(v)) ?? 10 * magnitude
  return step * 4
})
const axisLabel = (value: number) => new Intl.NumberFormat(locale.value, { notation: 'compact', maximumFractionDigits: 1 }).format(value)
const loadError = ref('')
const { persist } = useListQuery({ range, metric }, () => { void load() })
async function load() { persist(); loadError.value = ''; if (busy.value) return; busy.value = true; const zone = displayZone.value; try { data.value = await statistics.get({ start: range.value?.[0], end: range.value?.[1], timezone: zone }); range.value = [data.value.start, data.value.end] } catch (e) { loadError.value = errorMessage(e); data.value = null; fail(e) } finally { busy.value = false } if (zone !== displayZone.value) await load() }
// 顶栏切换时区后按新时区重新统计；正在加载时由 load 收尾时补一次。
watch(displayZone, () => { void load() })
// 快捷范围：到 end 天前为止的连续 days 天，日期按顶栏所选时区取；只有一天时趋势图按小时。
const quickRanges = [
  { key: 'today', days: 1, end: 0 },
  { key: 'yesterday', days: 1, end: 1 },
  { key: 'last7', days: 7, end: 0 },
  { key: 'last30', days: 30, end: 0 },
  { key: 'last90', days: 90, end: 0 },
] as const
function loadQuick({ days, end }: (typeof quickRanges)[number]) {
  const today = Date.parse(todayIn(displayZone.value))
  const day = (ago: number) => new Date(today - ago * 86400000).toISOString().slice(0, 10)
  range.value = [day(end + days - 1), day(end)]
  void load()
}
async function loadPrices() { try { prices.value = await statistics.prices() } catch (e) { fail(e) } }
function edit(row?: ModelPrice) { const builtin = row?.source === 'builtin'; Object.assign(price, row ?? emptyPrice(), builtin ? { effective_from: today(), version: 0, source: 'custom' } : {}); lockModel.value = builtin || (row?.version ?? 0) > 0; editing.value = true }
async function save() { saving.value = true; try { await statistics.savePrice(price); editing.value = false; await loadPrices() } catch (e) { fail(e) } finally { saving.value = false } }
onMounted(async () => { await load(); if (manager.value) await loadPrices() })
</script>
<template>
  <section class="statistics-page">
    <header class="cm-page-header">
      <h2>{{ t('menu.statistics') }}</h2>
      <p class="cm-page-intro">
        {{ t('workspace.intro.statistics') }}
      </p>
    </header>
    <div class="statistics-filters">
      <el-date-picker
        v-model="range"
        class="date-range"
        type="daterange"
        value-format="YYYY-MM-DD"
        :start-placeholder="t('statistics.start')"
        :end-placeholder="t('statistics.end')"
      /><el-button
        :loading="busy"
        @click="load"
      >
        {{ t('common.refresh') }}
      </el-button><el-button-group class="quick-days">
        <el-button
          v-for="quick in quickRanges"
          :key="quick.key"
          :disabled="busy"
          :aria-label="t(`statistics.${quick.key}`)"
          @click="loadQuick(quick)"
        >
          <span class="label-full">{{ t(`statistics.${quick.key}`) }}</span><span class="label-short">{{ t(`statistics.${quick.key}Short`) }}</span>
        </el-button>
      </el-button-group>
    </div>
    <el-alert
      :title="t('statistics.hint')"
      type="info"
      :closable="false"
    />
    <LoadState
      :loading="busy"
      :error="loadError"
      @retry="load"
    />
    <template v-if="data">
      <div class="cards">
        <el-card
          v-for="key in ['messages', 'users', 'bots'] as const"
          :key="key"
        >
          <span>{{ t(`statistics.${key}`) }}</span><strong>{{ number(data.total[key]) }}</strong>
        </el-card><el-card><span>{{ t('statistics.cost') }}</span><strong>{{ money(data.total.cost_usd) }}</strong><small>{{ t('statistics.coverage', { n: data.total.cost_usd_measured, total: data.total.messages }) }}</small></el-card>
      </div>
      <div class="cards token-cards">
        <el-card
          v-for="key in tokenKeys"
          :key="key"
        >
          <span>{{ t(`statistics.${key}`) }}</span><strong>{{ number(data.total[key]) }}</strong><small>{{ t('statistics.coverage', { n: data.total[`${key}_measured`], total: data.total.messages }) }}</small>
        </el-card>
      </div>
      <section class="trend-panel">
        <div class="trend-heading">
          <h3>{{ hourly ? t('statistics.hourlyTrend') : t('statistics.trend') }}</h3>
          <el-radio-group
            v-model="metric"
            size="small"
          >
            <el-radio-button value="tokens">
              {{ t('statistics.tokens') }}
            </el-radio-button><el-radio-button value="messages">
              {{ t('statistics.messages') }}
            </el-radio-button><el-radio-button value="users">
              {{ t('statistics.users') }}
            </el-radio-button><el-radio-button value="bots">
              {{ t('statistics.bots') }}
            </el-radio-button>
          </el-radio-group>
        </div>
        <div
          ref="chartHost"
          class="chart"
        >
          <svg
            :viewBox="`0 0 ${chartWidth} 260`"
            role="img"
            :aria-label="hourly ? t('statistics.hourlyTrend') : t('statistics.trend')"
          >
            <g
              v-for="tick in [0, 1, 2, 3, 4]"
              :key="tick"
            >
              <line
                x1="48"
                :x2="chartWidth - 16"
                :y1="218 - tick * 48"
                :y2="218 - tick * 48"
                class="grid-line"
              />
              <text
                x="38"
                :y="222 - tick * 48"
                text-anchor="end"
                class="axis-label"
              >{{ axisLabel(axisMax * tick / 4) }}</text>
            </g>
            <g
              v-for="(row, index) in chart"
              :key="row.key"
            >
              <rect
                :x="48 + (index + .5) * barStep - barWidth / 2"
                :y="218 - row.value / axisMax * 192"
                :width="barWidth"
                :height="row.value / axisMax * 192"
                rx="2"
                fill="var(--el-color-primary)"
              >
                <title>{{ row.title }}: {{ number(row.value) }}</title>
              </rect>
              <text
                v-if="index % labelEvery === 0"
                :x="48 + (index + .5) * barStep"
                y="245"
                text-anchor="middle"
                class="axis-label"
              >{{ row.label }}</text>
            </g>
          </svg>
        </div>
      </section>
      <el-collapse>
        <el-collapse-item :title="t('workspace.dataTable')">
          <el-table :data="data.daily">
            <el-table-column
              min-width="140"
              prop="day"
              :label="t('statistics.start')"
            /><el-table-column
              min-width="140"
              prop="messages"
              :label="t('statistics.messages')"
            /><el-table-column
              min-width="140"
              :label="t('statistics.cost')"
            >
              <template #default="{ row }">
                {{ money(row.cost_usd) }}<small class="coverage">{{ t('statistics.coverage', { n: row.cost_usd_measured, total: row.messages }) }}</small>
              </template>
            </el-table-column>
          </el-table>
        </el-collapse-item>
      </el-collapse>
      <el-tabs
        v-model="ranking"
        class="ranking-tabs"
      >
        <el-tab-pane
          name="users"
          :label="t('statistics.userRanking')"
        >
          <el-table
            class="cm-list cm-list-2 ranking user-ranking"
            :data="data.by_user"
          >
            <el-table-column
              class-name="cm-lead"
              width="64"
              label="#"
            >
              <template #default="{ $index }">
                <RankMedal :rank="$index + 1" />
              </template>
            </el-table-column><el-table-column
              min-width="180"
              class-name="cm-r1 cm-grow ranking-name"
              :label="t('common.name')"
            >
              <template #default="{ row }">
                <div class="user-cell">
                  <el-avatar
                    :size="28"
                    :src="row.avatar_url ?? undefined"
                  >
                    {{ (row.name ?? '?').charAt(0) }}
                  </el-avatar><span>{{ row.name ?? t('statistics.unknown') }}</span>
                </div>
              </template>
            </el-table-column><el-table-column
              min-width="140"
              class-name="cm-r1 cm-end"
              :label="t('statistics.tokens')"
            >
              <template #default="{ row }">
                <strong class="tokens">{{ compact ? `${axisLabel(row.tokens)} Token` : number(row.tokens) }}</strong>
              </template>
            </el-table-column><el-table-column
              min-width="140"
              prop="messages"
              class-name="cm-r2 cm-sub"
              :label="t('statistics.messages')"
            >
              <template #default="{ row }">
                {{ compact ? `${t('statistics.messagesShort')} ${number(row.messages)}` : row.messages }}
              </template>
            </el-table-column><el-table-column
              min-width="140"
              prop="bots"
              class-name="cm-r2 cm-sub cm-dot"
              :label="t('statistics.bots')"
            >
              <template #default="{ row }">
                {{ compact ? `${t('statistics.botsShort')} ${number(row.bots)}` : row.bots }}
              </template>
            </el-table-column><el-table-column
              min-width="140"
              class-name="cm-r2 cm-sub cm-end"
              :label="t('statistics.cost')"
            >
              <template #default="{ row }">
                {{ money(row.cost_usd) }}<small
                  v-if="!compact"
                  class="coverage"
                >{{ t('statistics.coverage', { n: row.cost_usd_measured, total: row.messages }) }}</small>
              </template>
            </el-table-column>
          </el-table>
        </el-tab-pane><el-tab-pane
          name="bots"
          :label="t('statistics.botRanking')"
        >
          <el-table
            class="cm-list cm-list-2 ranking"
            :data="data.by_bot"
          >
            <el-table-column
              class-name="cm-lead"
              width="64"
              label="#"
            >
              <template #default="{ $index }">
                <RankMedal :rank="$index + 1" />
              </template>
            </el-table-column><el-table-column
              min-width="140"
              prop="name"
              class-name="cm-r1 cm-grow ranking-name"
              :label="t('common.name')"
            /><el-table-column
              min-width="140"
              class-name="cm-r1 cm-end"
              :label="t('statistics.tokens')"
            >
              <template #default="{ row }">
                <strong class="tokens">{{ compact ? `${axisLabel(row.tokens)} Token` : number(row.tokens) }}</strong>
              </template>
            </el-table-column><el-table-column
              min-width="140"
              prop="messages"
              class-name="cm-r2 cm-sub"
              :label="t('statistics.messages')"
            >
              <template #default="{ row }">
                {{ compact ? `${t('statistics.messagesShort')} ${number(row.messages)}` : row.messages }}
              </template>
            </el-table-column><el-table-column
              min-width="140"
              prop="users"
              class-name="cm-r2 cm-sub cm-dot"
              :label="t('statistics.users')"
            >
              <template #default="{ row }">
                {{ compact ? `${t('statistics.usersShort')} ${number(row.users)}` : row.users }}
              </template>
            </el-table-column><el-table-column
              min-width="140"
              class-name="cm-r2 cm-sub cm-end"
              :label="t('statistics.cost')"
            >
              <template #default="{ row }">
                {{ money(row.cost_usd) }}<small
                  v-if="!compact"
                  class="coverage"
                >{{ t('statistics.coverage', { n: row.cost_usd_measured, total: row.messages }) }}</small>
              </template>
            </el-table-column>
          </el-table>
        </el-tab-pane>
      </el-tabs>
    </template>
    <el-collapse v-if="manager">
      <el-collapse-item :title="t('statistics.prices')">
        <el-alert
          :title="t('statistics.priceHint')"
          :closable="false"
        /><el-button @click="edit()">
          {{ t('common.create') }}
        </el-button><el-table :data="prices">
          <el-table-column
            min-width="140"
            prop="model"
            :label="t('statistics.model')"
          /><el-table-column
            min-width="140"
            prop="effective_from"
            :label="t('statistics.effective')"
          /><el-table-column
            min-width="100"
            :label="t('statistics.source')"
          >
            <template #default="{ row }">
              <el-tag
                size="small"
                :type="row.source === 'builtin' ? 'info' : 'warning'"
              >
                {{ t(`statistics.source_${row.source}`) }}
              </el-tag>
            </template>
          </el-table-column><el-table-column
            min-width="140"
            prop="input_usd"
            :label="t('statistics.input_tokens')"
          /><el-table-column
            min-width="140"
            prop="output_usd"
            :label="t('statistics.output_tokens')"
          /><el-table-column
            min-width="140"
            prop="cache_read_usd"
            :label="t('statistics.cache_read_tokens')"
          /><el-table-column
            min-width="140"
            prop="cache_write_usd"
            :label="t('statistics.cache_creation_tokens')"
          /><el-table-column min-width="140">
            <template #default="{ row }">
              <el-button @click="edit(row)">
                {{ row.source === 'builtin' ? t('statistics.override') : t('common.edit') }}
              </el-button>
            </template>
          </el-table-column>
        </el-table>
      </el-collapse-item>
    </el-collapse>
    <el-dialog
      v-model="editing"
      :close-on-click-modal="false"
      :title="t('statistics.prices')"
      width="600px"
    >
      <el-form label-position="top">
        <el-form-item :label="t('statistics.provider')">
          <el-radio-group
            v-model="price.provider"
            :disabled="lockModel"
          >
            <el-radio value="claude">
              Claude
            </el-radio><el-radio value="codex">
              Codex
            </el-radio><el-radio value="opencode">
              OpenCode
            </el-radio><el-radio value="antigravity">
              Antigravity
            </el-radio>
          </el-radio-group>
        </el-form-item><el-form-item :label="t('statistics.model')">
          <el-input
            v-model="price.model"
            :disabled="lockModel"
          />
        </el-form-item><el-form-item :label="t('statistics.effective')">
          <el-date-picker
            v-model="price.effective_from"
            value-format="YYYY-MM-DD"
            :disabled="price.version > 0"
          />
        </el-form-item><el-form-item
          v-for="key in ['input_usd', 'output_usd', 'cache_read_usd', 'cache_write_usd'] as const"
          :key="key"
          :label="t(`statistics.${key}`)"
        >
          <el-input
            v-model="price[key]"
            inputmode="decimal"
          />
        </el-form-item>
      </el-form><template #footer>
        <el-button @click="editing = false">
          {{ t('common.cancel') }}
        </el-button>
        <el-button
          type="primary"
          :loading="saving"
          @click="save"
        >
          {{ t('common.save') }}
        </el-button>
      </template>
    </el-dialog>
  </section>
</template>
<style scoped>

.statistics-filters { container-type: inline-size; display: flex; align-items: center; flex-wrap: wrap; gap: 10px; margin: 22px 0 16px; }
.statistics-filters :deep(.date-range) { flex: 0 1 320px; width: 320px; }
.statistics-filters > .el-button, .quick-days { flex: none; white-space: nowrap; }
.quick-days .el-button { padding-inline: 12px; }
.label-short { display: none; }
/* 放不下一行时先把快捷范围缩成短标签，再把日期范围单独放第一行。 */
@container (max-width: 1020px) { .label-full { display: none; } .label-short { display: inline; } }
@container (max-width: 640px) {
  .statistics-filters :deep(.date-range) { flex: 1 1 200px; width: auto; }
}
.cards { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 14px; margin: 16px 0; }
.cards :deep(.el-card__body) { padding: 18px 20px; }
.cards span { color: var(--cm-muted); font-size: 13px; }
.cards strong { display: block; font-size: 28px; line-height: 1.3; font-weight: 650; margin: 10px 0 4px; overflow-wrap: anywhere; font-variant-numeric: tabular-nums; }
.cards small, .coverage { color: var(--cm-muted); font-size: 12px; line-height: 1.5; }
.coverage { display: block; margin-top: 4px; }
.token-cards { margin-bottom: 24px; }
.token-cards :deep(.el-card__body) { padding: 14px 20px; }
.token-cards strong { font-size: 21px; margin-top: 8px; }
.trend-panel { padding: 20px 24px 8px; border: 1px solid var(--cm-border); border-radius: 10px; background: var(--cm-surface); margin-bottom: 16px; }
.trend-heading { display: flex; align-items: center; justify-content: space-between; gap: 12px; flex-wrap: wrap; margin-bottom: 16px; }
.trend-heading h3 { margin: 0; font-size: 15px; }
.chart { width: 100%; min-width: 0; }
.chart svg { display: block; width: 100%; height: 260px; }
.axis-label { fill: var(--cm-muted); font-size: 11px; font-variant-numeric: tabular-nums; }
.grid-line { stroke: var(--cm-border); stroke-width: 1; stroke-dasharray: 3 5; }
.ranking-tabs { margin: 24px 0; }
.user-cell { display: flex; align-items: center; gap: 10px; min-width: 0; }
.user-cell span { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
/* 手机：奖牌、头像跨两行居中，名字与合计一行，其余一行小字。 */
@media (max-width: 767px) {
  .ranking :deep(.el-table__body tr.el-table__row) { padding-left: 54px; }
  .user-ranking :deep(.el-table__body tr.el-table__row) { padding-left: 98px; }
  .ranking :deep(.ranking-name > .cell) { font-weight: 500; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .user-ranking .el-avatar { position: absolute; top: 50%; left: 54px; transform: translateY(-50%); --el-avatar-size: 34px !important; }
}
.tokens { font-weight: 600; font-variant-numeric: tabular-nums; }
@media (max-width: 800px) { .cards { grid-template-columns: repeat(2, minmax(0, 1fr)); } }
@media (max-width: 480px) {
  .cards { gap: 10px; }
  .cards :deep(.el-card__body) { padding: 14px; }
  .cards strong { font-size: 24px; }
  .token-cards strong { font-size: 19px; }
  .trend-panel { padding: 16px 10px 4px; }
}
</style>
