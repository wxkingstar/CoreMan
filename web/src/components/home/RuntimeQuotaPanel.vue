<script setup lang="ts">
import { useI18n } from 'vue-i18n'
import QuotaBar from '@/components/QuotaBar.vue'
import { providerIcon, providerLabel } from '@/utils/models'
import type { RuntimeRow } from './runtimeLevels'

/** 首页的运行时额度表：每个可用的运行时一行，紧张的排在前面。 */
defineProps<{ rows: RuntimeRow[] }>()
const { t } = useI18n()
const tagType = { exhausted: 'danger', tight: 'warning', unknown: 'info', ok: 'success' } as const
</script>
<template>
  <section
    class="cm-panel"
    data-test="home-runtime-quota"
  >
    <div class="panel-heading">
      <h3>{{ t('home.quota.title') }}</h3>
      <router-link to="/runtimes">
        {{ t('workspace.viewAll') }} →
      </router-link>
    </div>
    <p class="muted">
      {{ t('home.quota.sortHint') }}
    </p>
    <p
      v-if="!rows.length"
      class="muted"
    >
      {{ t('home.quota.empty') }}
    </p>
    <div
      v-else
      class="quota-table"
    >
      <div class="quota-row head">
        <span>{{ t('home.quota.runtime') }}</span><span>{{ t('home.quota.account') }}</span><span class="num">{{ t('home.quota.bots') }}</span><span>5h</span><span>7d</span><span>{{ t('home.quota.state') }}</span>
      </div>
      <div
        v-for="row in rows"
        :key="row.backend.id"
        class="quota-row"
        :class="`level-${row.level}`"
      >
        <span class="runtime"><img
          :src="providerIcon(row.backend.model_provider)"
          :alt="providerLabel(row.backend.model_provider)"
          :title="providerLabel(row.backend.model_provider)"
        ><strong :title="row.node.name">{{ row.node.name }}</strong></span>
        <span
          class="account"
          :title="row.backend.account ?? ''"
        >{{ row.backend.account || '—' }}</span>
        <span class="num bots">{{ row.backend.bot_count }}<small class="cell-label">{{ t('home.quota.bots') }}</small></span>
        <span
          v-for="(w, i) in row.windows"
          :key="w.label"
          class="window"
          :class="`window-${i}`"
        >
          <small class="cell-label">{{ w.label }}</small>
          <QuotaBar
            v-if="w.pct !== null && !['not_applicable', 'unsupported'].includes(w.state)"
            :pct="w.pct"
            :resets-at="w.resetsAt"
            inline
          />
          <span
            v-else
            class="muted"
          >—</span>
        </span>
        <span class="state"><el-tag
          size="small"
          :type="tagType[row.level]"
        >{{ t(`home.level.${row.level}`) }}</el-tag></span>
      </div>
    </div>
  </section>
</template>
<style scoped>
.panel-heading { display: flex; justify-content: space-between; gap: 12px; } .panel-heading h3 { margin: 0; }
.muted { color: var(--cm-muted); font-size: 12px; margin: 8px 0 12px; }
.quota-table { overflow-x: auto; }
.quota-row { display: grid; grid-template-columns: minmax(130px, 1.4fr) minmax(90px, 1fr) 36px minmax(120px, 1.3fr) minmax(120px, 1.3fr) 64px; gap: 10px; align-items: center; padding: 9px 0; border-top: 1px solid var(--cm-border); min-width: 640px; font-size: 13px; }
.quota-row.head { color: var(--cm-muted); font-size: 12px; border-top: 0; padding-top: 0; }
.quota-row.level-exhausted { background: color-mix(in srgb, var(--el-color-danger) 5%, transparent); }
.quota-row.level-tight { background: color-mix(in srgb, var(--el-color-warning) 6%, transparent); }
.runtime { display: flex; align-items: center; gap: 8px; min-width: 0; } .runtime img { width: 18px; height: 18px; flex-shrink: 0; }
.runtime strong { white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.account { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; color: var(--cm-muted); }
.num { text-align: right; font-variant-numeric: tabular-nums; }
.window { min-width: 0; } .window > .muted { margin: 0; }
.cell-label { display: none; }
/* 手机上每个运行时一张小卡：名字和状态、账号和员工数、两个额度窗口各占一行，不再横向滚动。 */
@media (max-width: 767px) {
  .quota-table { overflow-x: visible; } .quota-row.head { display: none; }
  .quota-row { min-width: 0; grid-template-columns: minmax(0, 1fr) minmax(0, 1fr); grid-template-areas: "runtime state" "account bots" "w0 w1"; gap: 6px 12px; padding: 10px 8px; margin: 0 -8px; }
  .runtime { grid-area: runtime; } .account { grid-area: account; font-size: 12px; }
  .bots { grid-area: bots; color: var(--cm-muted); font-size: 12px; } .state { grid-area: state; justify-self: end; }
  .window-0 { grid-area: w0; } .window-1 { grid-area: w1; }
  .cell-label { display: inline; color: var(--cm-muted); font-size: 12px; margin-left: 4px; }
  .window .cell-label { display: block; margin: 0 0 2px; }
}
</style>
