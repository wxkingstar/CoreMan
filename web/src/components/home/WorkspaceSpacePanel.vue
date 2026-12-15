<script setup lang="ts">
import { computed } from 'vue'
import { useI18n } from 'vue-i18n'
import type { FleetUsageItem } from '@/api/workspace'
import { formatBytes } from '@/utils/format'

/** 首页的工作目录占用：占用最大的几位员工，带上换机会遇到的提醒（平台管理员）。 */
const props = defineProps<{ items: FleetUsageItem[] }>()
const { t } = useI18n()
const SHOWN = 8
const total = computed(() => props.items.reduce((sum, item) => sum + (item.usage.bytes ?? 0), 0))
const peak = computed(() => Math.max(1, ...props.items.map(item => item.usage.bytes ?? 0)))
const warnType = (w: string) => w === 'over_direct' || w === 'over_relay' ? 'danger' : 'warning'
</script>
<template>
  <section
    class="cm-panel"
    data-test="home-workspace-space"
  >
    <div class="panel-heading">
      <h3>{{ t('home.space.title') }}</h3>
      <small v-if="items.length">{{ t('home.space.total', { n: items.length, size: formatBytes(total) }) }}</small>
    </div>
    <p
      v-if="!items.length"
      class="muted"
    >
      {{ t('home.space.empty') }}
    </p>
    <div
      v-for="item in items.slice(0, SHOWN)"
      :key="item.bot_id"
      class="space-row"
    >
      <div class="who">
        <router-link :to="`/bots/${item.bot_id}`">
          {{ item.bot_name }}
        </router-link>
        <small>{{ item.relay_name }}</small>
        <el-tag
          v-for="w in item.warnings"
          :key="w"
          size="small"
          :type="warnType(w)"
        >
          {{ t(`home.space.warnings.${w}`) }}
        </el-tag>
      </div>
      <div class="bar">
        <i :style="{ width: `${(item.usage.bytes ?? 0) / peak * 100}%` }" />
      </div>
      <b>{{ formatBytes(item.usage.bytes ?? 0) }}</b>
    </div>
  </section>
</template>
<style scoped>
.panel-heading { display: flex; justify-content: space-between; align-items: baseline; gap: 12px; margin-bottom: 8px; } .panel-heading h3 { margin: 0; } .panel-heading small { color: var(--cm-muted); }
.muted { color: var(--cm-muted); font-size: 12px; }
.space-row { display: grid; grid-template-columns: minmax(0, 1.6fr) minmax(60px, 1fr) 76px; gap: 12px; align-items: center; padding: 9px 0; border-top: 1px solid var(--cm-border); font-size: 13px; }
.who { display: flex; align-items: center; gap: 6px; flex-wrap: wrap; min-width: 0; } .who small { color: var(--cm-muted); font-size: 12px; }
.bar { height: 6px; border-radius: 3px; background: var(--cm-border); overflow: hidden; } .bar i { display: block; height: 100%; background: var(--el-color-primary); border-radius: 3px; }
b { text-align: right; font-weight: 500; font-variant-numeric: tabular-nums; }
@media (max-width: 767px) { .space-row { grid-template-columns: minmax(0, 1fr) 76px; row-gap: 6px; } .who { grid-column: 1 / -1; } }
</style>
