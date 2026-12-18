<script setup lang="ts">
import { computed } from 'vue'
import { useI18n } from 'vue-i18n'
import type { Pct } from '@/api/types'
import { useQuotaNow } from '@/composables/useQuotaNow'
import { formatDateTime, pctColor, pctNum, resetCountdown } from '@/utils/format'
import { quotaElapsed, type QuotaPeriod } from '@/utils/runtimeTelemetry'
import QuotaTrack from './QuotaTrack.vue'

const props = defineProps<{
  pct: Pct
  resetsAt: string | null
  label: QuotaPeriod
  hideLabel?: boolean
  inline?: boolean
  compact?: boolean
  state?: string
  observedAt?: string | null
}>()

const { t } = useI18n()
const now = useQuotaNow()
const value = computed(() => ['not_applicable', 'unsupported'].includes(props.state ?? '') ? null : pctNum(props.pct))
const elapsed = computed(() => quotaElapsed(props.label, props.resetsAt, now.value))
const progress = computed(() => {
  if (elapsed.value === null) return ''
  const days = props.label === '7d'
  return t(days ? 'runtimeNodes.quotaDay' : 'runtimeNodes.quotaHour', {
    n: Math.floor(elapsed.value * (days ? 7 : 5) / 100) + 1,
    pct: Math.round(elapsed.value),
  })
})
const remaining = computed(() => {
  const left = resetCountdown(props.resetsAt, now.value)
  if (left === null || left === 'done') return left
  // 只取最大的两个单位，为 0 的不写：「4 天」而不是「4 天 0 小时」。
  const parts: [string, number][] = left.d ? [['durationDays', left.d], ['durationHours', left.h]]
    : left.h ? [['durationHours', left.h], ['durationMinutes', left.m]] : [['durationMinutes', left.m]]
  return parts.filter(([, n], i) => i === 0 || n).map(([key, n]) => t(`relays.${key}`, { n })).join(' ')
})
const reset = computed(() => {
  if (remaining.value === null) return ''
  if (remaining.value === 'done') return t('relays.resetDone')
  return t('relays.resetIn', { time: remaining.value })
})
const status = computed(() => props.state && props.state !== 'fresh' ? t('runtimeMonitor.quotaState.' + props.state) : '')
const description = computed(() => [
  `${props.label} ${value.value}%`, progress.value,
  reset.value ? `${reset.value} (${formatDateTime(props.resetsAt)})` : t('runtimeNodes.quotaResetUnknown'),
  status.value,
].filter(Boolean).join(' · '))
</script>

<template>
  <div
    :class="compact ? ['window', { stale: !!status }] : ['quota-bar', { labeled: !hideLabel, inline }]"
    :data-test="compact ? undefined : 'quota-bar'"
    :aria-label="value !== null ? description : undefined"
  >
    <el-tooltip
      v-if="value !== null"
      placement="top"
      effect="light"
      popper-class="compact-quota-popper"
      :show-after="500"
      :hide-after="0"
      :offset="8"
    >
      <template #content>
        <div class="tip">
          <template v-if="remaining !== null">
            <div
              v-if="remaining !== 'done'"
              class="tip-label"
            >
              {{ t('runtimeNodes.quotaResetLabel') }}
            </div>
            <div class="tip-countdown">
              {{ remaining === 'done' ? reset : remaining }}
            </div>
            <div class="tip-time">
              {{ t('runtimeNodes.quotaResetAt', { time: formatDateTime(resetsAt) }) }}
            </div>
          </template>
          <div
            v-else
            class="tip-label"
          >
            {{ t('runtimeNodes.quotaResetUnknown') }}
          </div>
          <div class="tip-usage">
            <span>{{ t(label === '7d' ? 'relays.rate7d' : 'relays.rate5h') }}</span>
            <QuotaTrack
              :pct="value"
              :elapsed="elapsed"
            />
            <strong :style="{ color: pctColor(value) }">{{ value }}%</strong>
          </div>
          <div
            v-if="progress"
            class="tip-progress"
          >
            {{ progress }}
          </div>
          <div
            v-if="status"
            class="tip-state"
          >
            {{ status }}
          </div>
        </div>
      </template>
      <span
        class="reading"
        role="progressbar"
        :aria-label="t(label === '7d' ? 'relays.rate7d' : 'relays.rate5h')"
        :aria-valuenow="Math.min(100, Math.max(0, value))"
        :aria-valuetext="description"
      >
        <span
          v-if="!hideLabel"
          class="quota-label"
        >{{ label }}</span>
        <QuotaTrack
          :pct="value"
          :elapsed="elapsed"
        />
        <span class="quota-pct">{{ value }}%</span>
      </span>
    </el-tooltip>
    <span
      v-else-if="!hideLabel"
      class="quota-label"
    >{{ label }}</span>
    <template v-if="!compact">
      <small v-if="status">{{ status }}</small>
      <small
        v-if="observedAt"
        class="quota-reset"
      >{{ t('runtimeMonitor.observedAt') }} {{ formatDateTime(observedAt) }}</small>
      <small
        v-if="reset"
        class="quota-reset"
        :title="formatDateTime(resetsAt)"
      >{{ reset }}</small>
    </template>
  </div>
</template>

<style scoped>
.reading { display: inline-flex; align-items: center; gap: 6px; cursor: default; }
.quota-bar { display: flex; flex-wrap: wrap; align-items: center; column-gap: 6px; font-size: 12px; line-height: 1.7; }
.quota-label { min-width: 1.8em; color: var(--el-text-color-secondary); }
.quota-bar .quota-track { width: 64px; height: 6px; }
.quota-bar .quota-pct { min-width: 2.8em; }
.quota-pct { font-variant-numeric: tabular-nums; }
.quota-reset { flex-basis: 100%; color: var(--el-text-color-secondary); font-size: 12px; white-space: nowrap; }
.labeled:not(.inline) .quota-reset { padding-left: calc(1.8em + 6px); }
.inline .quota-reset { flex-basis: auto; }

.window { flex: 1 1 0; min-width: 0; padding: 1px 3px; margin: -1px -3px; border-radius: 4px; }
.window:hover { background: var(--el-fill-color); }
.window.stale { opacity: .55; }
.window .reading { display: flex; gap: 4px; }
.window .quota-label { min-width: 0; }
.window .quota-track { flex: 1; min-width: 28px; max-width: 120px; background: var(--el-fill-color-dark); }

.tip { min-width: 210px; font-size: 12px; line-height: 1.4; font-variant-numeric: tabular-nums; }
.tip-label { color: var(--el-text-color-secondary); }
.tip-countdown { margin-top: 2px; font-size: 22px; font-weight: 600; line-height: 1.3; color: var(--el-text-color-primary); }
.tip-time { margin-top: 2px; color: var(--el-text-color-regular); white-space: nowrap; }
.tip-usage { display: flex; align-items: center; gap: 6px; margin-top: 10px; padding-top: 8px; border-top: 1px solid var(--el-border-color-lighter); color: var(--el-text-color-secondary); }
.tip-usage .quota-track { flex: 1; background: var(--el-fill-color-dark); }
.tip-progress { margin-top: 6px; color: var(--el-text-color-regular); }
.tip-state { margin-top: 6px; color: var(--el-color-warning); }
</style>

<style>
.el-popper.compact-quota-popper { padding: 12px 14px; border-radius: 8px; box-shadow: var(--el-box-shadow-light); }
</style>
