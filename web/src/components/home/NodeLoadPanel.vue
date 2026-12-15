<script setup lang="ts">
import { computed } from 'vue'
import { useI18n } from 'vue-i18n'
import type { RuntimeNode } from '@/api/runtimeNodes'
import { formatBytes } from '@/utils/format'
import { providerIcon, providerLabel } from '@/utils/models'

/** 首页的节点负载：每台启用的节点此刻的并发和磁盘剩余（磁盘只有平台管理员拿得到，按节点名对上）。 */
const props = defineProps<{ nodes: RuntimeNode[]; disks: Record<string, { free: number; total: number }> }>()
const { t } = useI18n()
const rows = computed(() => props.nodes.filter(node => node.is_active).map(node => {
  const max = node.max_concurrent ?? 0, calls = node.active_calls ?? 0
  const disk = props.disks[node.name]
  return {
    node, calls, max, load: max ? Math.min(100, Math.round(calls / max * 100)) : 0,
    providers: Object.entries(node.capabilities).filter(([, cap]) => cap.installed).map(([provider]) => provider),
    disk, diskFree: disk?.total ? Math.round(disk.free / disk.total * 100) : null,
  }
}).sort((a, b) => Number(b.node.online) - Number(a.node.online) || b.load - a.load || b.calls - a.calls))
const color = (pct: number) => pct >= 90 ? 'var(--el-color-danger)' : pct >= 70 ? 'var(--el-color-warning)' : 'var(--el-color-primary)'
</script>
<template>
  <section
    class="cm-panel"
    data-test="home-node-load"
  >
    <div class="panel-heading">
      <h3>{{ t('home.load.title') }}</h3>
      <router-link to="/runtimes">
        {{ t('workspace.viewAll') }} →
      </router-link>
    </div>
    <p
      v-if="!rows.length"
      class="muted"
    >
      {{ t('home.load.empty') }}
    </p>
    <div
      v-for="row in rows"
      :key="row.node.id"
      class="node-row"
      :class="{ offline: !row.node.online }"
    >
      <div class="node-name">
        <i
          class="dot"
          :class="{ on: row.node.online }"
        /><strong>{{ row.node.name }}</strong>
        <img
          v-for="p in row.providers"
          :key="p"
          :src="providerIcon(p)"
          :alt="providerLabel(p)"
          :title="providerLabel(p)"
        >
        <el-tag
          v-if="!row.node.online"
          size="small"
          type="danger"
        >
          {{ t('home.load.offline') }}
        </el-tag>
        <el-tag
          v-else-if="row.node.draining"
          size="small"
          type="warning"
        >
          {{ t('home.load.draining') }}
        </el-tag>
      </div>
      <div class="metric">
        <span>{{ t('home.load.calls') }}</span>
        <el-progress
          :percentage="row.load"
          :color="color(row.load)"
          :show-text="false"
          :stroke-width="6"
        />
        <b>{{ row.calls }} / {{ row.max || '—' }}</b>
      </div>
      <div
        v-if="row.disk"
        class="metric"
      >
        <span>{{ t('home.load.disk') }}</span>
        <el-progress
          :percentage="100 - (row.diskFree ?? 0)"
          :color="color(100 - (row.diskFree ?? 0))"
          :show-text="false"
          :stroke-width="6"
        />
        <b :title="`${formatBytes(row.disk.free)} / ${formatBytes(row.disk.total)}`">{{ row.diskFree }}% · {{ formatBytes(row.disk.free) }}</b>
      </div>
    </div>
  </section>
</template>
<style scoped>
.panel-heading { display: flex; justify-content: space-between; gap: 12px; margin-bottom: 8px; } .panel-heading h3 { margin: 0; }
.muted { color: var(--cm-muted); font-size: 12px; }
.node-row { padding: 10px 0; border-top: 1px solid var(--cm-border); font-size: 13px; } .node-row.offline { opacity: .7; }
.node-name { display: flex; align-items: center; gap: 6px; margin-bottom: 6px; min-width: 0; } .node-name img { width: 14px; height: 14px; flex-shrink: 0; }
.node-name strong { margin-right: 4px; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; } .node-name .el-tag { flex-shrink: 0; }
.dot { width: 8px; height: 8px; border-radius: 50%; background: var(--el-color-danger); flex-shrink: 0; } .dot.on { background: var(--el-color-success); }
.metric { display: grid; grid-template-columns: 64px minmax(0, 1fr) 120px; gap: 10px; align-items: center; color: var(--cm-muted); font-size: 12px; margin-top: 4px; }
.metric b { color: var(--cm-text); font-weight: 500; text-align: right; font-variant-numeric: tabular-nums; white-space: nowrap; }
@media (max-width: 767px) { .metric { grid-template-columns: 48px minmax(0, 1fr) auto; } }
</style>
