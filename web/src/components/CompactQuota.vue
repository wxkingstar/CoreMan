<script setup lang="ts">
import { computed } from 'vue'
import { useI18n } from 'vue-i18n'
import { formatDateTime, pctColor, resetCountdown } from '@/utils/format'
import type { quotaWindows } from '@/utils/runtimeTelemetry'

/** 一行放下 7 天、5 小时两个额度窗口；没采到的窗口不占位置，悬停进度条即时显示重置时间和读数状态。 */
const props = defineProps<{ windows: ReturnType<typeof quotaWindows> }>()
const { t } = useI18n()
const shown = computed(() => [...props.windows].reverse().filter(w => w.pct !== null && !['not_applicable', 'unsupported'].includes(w.state)))
type Window = (typeof shown.value)[number]
/** 剩余时长「2 天 23 小时」：只取最大的两个单位，为 0 的不写；已过重置时刻返回 null。 */
function duration(resetsAt: string | null) {
  const left = resetCountdown(resetsAt, Date.now())
  if (left === null || left === 'done') return null
  const parts: [string, number][] = left.d ? [['durationDays', left.d], ['durationHours', left.h]]
    : left.h ? [['durationHours', left.h], ['durationMinutes', left.m]] : [['durationMinutes', left.m]]
  return parts.filter(([, n], i) => i === 0 || n).map(([key, n]) => t(`relays.${key}`, { n })).join(' ')
}
function countdown(resetsAt: string | null) {
  const left = duration(resetsAt)
  return left ? t('relays.resetIn', { time: left }) : t('relays.resetDone')
}
function lines(w: Window) {
  return [
    `${w.label} ${w.pct}%`,
    w.resetsAt ? `${countdown(w.resetsAt)} (${formatDateTime(w.resetsAt)})` : '',
    w.state !== 'fresh' ? t(`runtimeMonitor.quotaState.${w.state}`) : '',
  ].filter(Boolean)
}
</script>

<template>
  <div
    v-if="shown.length"
    class="compact-quota"
    data-test="compact-quota"
  >
    <!-- 停留 0.5 秒才弹出：鼠标划过表格时不会满屏弹卡片。 -->
    <el-tooltip
      v-for="w in shown"
      :key="w.label"
      placement="top"
      effect="light"
      popper-class="compact-quota-popper"
      :show-after="500"
      :hide-after="0"
      :offset="8"
    >
      <template #content>
        <!-- 卡片的主角是重置时间：大字倒计时 + 具体时刻；用量只做一行辅助。 -->
        <div class="tip">
          <template v-if="w.resetsAt">
            <div class="tip-label">
              {{ t('runtimeNodes.quotaResetLabel') }}
            </div>
            <div class="tip-countdown">
              {{ duration(w.resetsAt) ?? t('relays.resetDone') }}
            </div>
            <div class="tip-time">
              {{ t('runtimeNodes.quotaResetAt', { time: formatDateTime(w.resetsAt) }) }}
            </div>
          </template>
          <div
            v-else
            class="tip-label"
          >
            {{ t('runtimeNodes.quotaResetUnknown') }}
          </div>
          <div class="tip-usage">
            <span class="tip-title">{{ t(w.label === '7d' ? 'relays.rate7d' : 'relays.rate5h') }}</span>
            <span class="tip-track"><span
              class="fill"
              :style="{ width: `${Math.min(100, Math.max(0, w.pct ?? 0))}%`, background: pctColor(w.pct) }"
            /></span>
            <span
              class="tip-pct"
              :style="{ color: pctColor(w.pct) }"
            >{{ w.pct }}%</span>
          </div>
          <div
            v-if="w.state !== 'fresh'"
            class="tip-state"
          >
            {{ t(`runtimeMonitor.quotaState.${w.state}`) }}
          </div>
        </div>
      </template>
      <span
        class="window"
        :class="{ stale: w.state !== 'fresh' }"
        :aria-label="lines(w).join(' · ')"
      >
        <span class="label">{{ w.label }}</span>
        <span class="track"><span
          class="fill"
          :style="{ width: `${Math.min(100, Math.max(0, w.pct ?? 0))}%`, background: pctColor(w.pct) }"
        /></span>
        <span class="pct">{{ w.pct }}%</span>
      </span>
    </el-tooltip>
  </div>
</template>

<style scoped>
/* 进度条随列宽伸缩：窄时 28px，屏幕宽时最多 120px。 */
.compact-quota { display: flex; gap: 10px; max-width: 360px; font-size: 12px; line-height: 1.6; white-space: nowrap; }
.window { flex: 1 1 0; min-width: 0; display: inline-flex; align-items: center; gap: 4px; padding: 1px 3px; margin: -1px -3px; border-radius: 4px; cursor: default; }
.window:hover { background: var(--el-fill-color); }
.window.stale { opacity: .55; }
.label { color: var(--el-text-color-secondary); }
.track { flex: 1 1 auto; min-width: 28px; max-width: 120px; height: 5px; border-radius: 3px; background: var(--el-fill-color-dark); overflow: hidden; }
.fill { display: block; height: 100%; border-radius: 3px; }
.tip { width: 210px; display: flex; flex-direction: column; font-size: 12px; line-height: 1.4; }
.tip-label { color: var(--el-text-color-secondary); }
.tip-countdown { margin-top: 2px; font-size: 22px; font-weight: 600; line-height: 1.3; color: var(--el-text-color-primary); font-variant-numeric: tabular-nums; }
.tip-time { margin-top: 2px; color: var(--el-text-color-regular); font-variant-numeric: tabular-nums; white-space: nowrap; }
.tip-usage { display: flex; align-items: center; gap: 6px; margin-top: 10px; padding-top: 8px; border-top: 1px solid var(--el-border-color-lighter); color: var(--el-text-color-secondary); }
.tip-title { flex: none; }
.tip-track { flex: 1; height: 4px; border-radius: 2px; background: var(--el-fill-color-dark); overflow: hidden; }
.tip-pct { flex: none; font-weight: 600; font-variant-numeric: tabular-nums; }
.tip-state { margin-top: 6px; color: var(--el-color-warning); }
.pct { font-variant-numeric: tabular-nums; }
</style>

<style>
/* 弹层挂在 body 上，容器样式不能写在 scoped 里。 */
.el-popper.compact-quota-popper { padding: 12px 14px; border-radius: 8px; box-shadow: var(--el-box-shadow-light); }
</style>
