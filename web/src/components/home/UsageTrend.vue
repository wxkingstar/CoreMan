<script setup lang="ts">
import { computed } from 'vue'
import { useI18n } from 'vue-i18n'
import { totalTokens, type Statistics } from '@/api/statistics'

/** 首页的每日 Token 趋势：整行宽、柱子按容器宽度铺满，悬停看当天数字。 */
const props = defineProps<{ usage: Statistics }>()
const { t } = useI18n()
const daily = computed(() => props.usage.daily.map(row => ({ day: row.day, tokens: totalTokens(row) })))
const peak = computed(() => daily.value.reduce((best, row) => row.tokens > best.tokens ? row : best, { day: '', tokens: 0 }))
const step = computed(() => Math.max(1, Math.ceil(daily.value.length / 10)))
const compact = (n: number) => n >= 1e9 ? `${(n / 1e9).toFixed(1)}B` : n >= 1e6 ? `${(n / 1e6).toFixed(1)}M` : n >= 1e3 ? `${(n / 1e3).toFixed(1)}K` : String(n)
</script>
<template>
  <section
    class="cm-panel"
    data-test="home-usage-trend"
  >
    <div class="panel-heading">
      <h3>{{ t('statistics.trend') }}</h3>
      <router-link to="/statistics">
        {{ t('workspace.viewAll') }} →
      </router-link>
    </div>
    <div class="usage-summary">
      <span>{{ t('statistics.tokens') }} <strong>{{ totalTokens(usage.total).toLocaleString() }}</strong></span>
      <span
        v-for="key in ['messages', 'users', 'bots'] as const"
        :key="key"
      >{{ t(`statistics.${key}`) }} <strong>{{ usage.total[key]?.toLocaleString() ?? '—' }}</strong></span>
      <span v-if="peak.tokens">{{ t('home.trend.peak', { day: peak.day.slice(5), n: compact(peak.tokens) }) }}</span>
    </div>
    <p
      v-if="!daily.length"
      class="muted"
    >
      {{ t('workspace.empty') }}
    </p>
    <div
      v-else
      class="chart"
      role="img"
      :aria-label="t('statistics.trend')"
    >
      <div class="axis">
        <span>{{ compact(peak.tokens) }}</span><span>{{ compact(Math.round(peak.tokens / 2)) }}</span><span>0</span>
      </div>
      <div class="plot">
        <div
          v-for="(row, index) in daily"
          :key="row.day"
          class="col"
          :title="`${row.day}: ${row.tokens.toLocaleString()}`"
        >
          <i
            class="bar"
            :style="{ height: `${peak.tokens ? row.tokens / peak.tokens * 100 : 0}%` }"
          />
          <small v-if="index % step === 0">{{ row.day.slice(5) }}</small>
        </div>
      </div>
    </div>
  </section>
</template>
<style scoped>
.panel-heading { display: flex; justify-content: space-between; gap: 12px; } .panel-heading h3 { margin: 0; }
.usage-summary { display: flex; flex-wrap: wrap; gap: 8px 24px; color: var(--cm-muted); margin: 12px 0 8px; font-size: 13px; } .usage-summary strong { margin-left: 6px; color: var(--cm-text); }
.muted { color: var(--cm-muted); font-size: 12px; }
.chart { display: grid; grid-template-columns: 44px minmax(0, 1fr); gap: 8px; height: 240px; margin-top: 12px; }
.axis { display: flex; flex-direction: column; justify-content: space-between; color: var(--cm-muted); font-size: 11px; text-align: right; padding-bottom: 22px; font-variant-numeric: tabular-nums; }
.plot { display: flex; align-items: stretch; gap: 4px; border-bottom: 1px solid var(--cm-border); padding-bottom: 22px; position: relative;
  background: linear-gradient(var(--cm-border) 1px, transparent 1px) 0 0 / 100% calc((100% - 22px) / 2) no-repeat, linear-gradient(var(--cm-border) 1px, transparent 1px) 0 calc((100% - 22px) / 2) / 100% 1px no-repeat; }
.col { flex: 1; min-width: 0; display: flex; flex-direction: column; justify-content: flex-end; position: relative; }
.col:hover .bar { opacity: .75; }
.bar { display: block; width: 100%; max-width: 40px; margin: 0 auto; background: var(--el-color-primary); border-radius: 3px 3px 0 0; min-height: 1px; }
.col small { position: absolute; bottom: -20px; left: 50%; transform: translateX(-50%); color: var(--cm-muted); font-size: 11px; white-space: nowrap; }
</style>
