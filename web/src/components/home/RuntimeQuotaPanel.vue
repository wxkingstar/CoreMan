<script setup lang="ts">
import { computed } from 'vue'
import { useI18n } from 'vue-i18n'
import QuotaBar from '@/components/QuotaBar.vue'
import { providerIcon } from '@/utils/models'
import { ACCOUNT_TYPES, type AccountRow } from './runtimeLevels'

const props = defineProps<{ rows: AccountRow[] }>()
const { t } = useI18n()
const groups = computed(() => ACCOUNT_TYPES.map(type => ({
  ...type, accounts: props.rows.filter(row => row.provider === type.provider),
})))
const windowLabel = (label: string) => t(label === '7d' ? 'home.quota.sevenDays' : 'home.quota.fiveHours')
const tagType = { exhausted: 'danger', tight: 'warning', unknown: 'info', ok: 'success' } as const
function status(row: AccountRow) {
  if (row.level === 'unknown' && row.pending) return t(`runtimeSeats.${row.pending}`)
  if (row.noQuota) return t('runtimeSeats.noQuota')
  return t(`home.level.${row.level}`)
}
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
    <section
      v-for="group in groups"
      :key="group.provider"
      class="account-group"
    >
      <div class="quota-row head">
        <h4>
          <img
            :src="providerIcon(group.provider)"
            alt=""
            width="18"
            height="18"
          >
          {{ group.name }}
        </h4>
        <template v-if="group.accounts.length">
          <span
            v-for="w in group.accounts[0].windows"
            :key="w.label"
          >{{ windowLabel(w.label) }}</span>
          <span class="state">{{ t('home.quota.state') }}</span>
        </template>
      </div>
      <p
        v-if="!group.accounts.length"
        class="muted"
      >
        {{ t('home.quota.empty') }}
      </p>
      <div
        v-for="row in group.accounts"
        :key="row.key"
        class="quota-row"
        :class="`level-${row.level}`"
      >
        <span class="account">{{ row.name }}</span>
        <div
          v-for="w in row.windows"
          :key="w.label"
          class="window"
        >
          <small class="cell-label">{{ windowLabel(w.label) }}</small>
          <QuotaBar
            v-if="w.pct !== null"
            :label="w.label"
            hide-label
            :pct="w.pct"
            :resets-at="w.resetsAt"
            inline
          />
          <span v-else>—</span>
        </div>
        <el-tag
          class="state"
          size="small"
          :type="tagType[row.level]"
        >
          {{ status(row) }}
        </el-tag>
      </div>
    </section>
  </section>
</template>
<style scoped>
.panel-heading { display: flex; justify-content: space-between; gap: 12px; } .panel-heading h3 { margin: 0; }
.muted { color: var(--cm-muted); font-size: 12px; margin: 8px 0 12px; }
.account-group { container-type: inline-size; }
.account-group + .account-group { margin-top: 16px; }
.quota-row { display: grid; grid-template-columns: minmax(0, 1.4fr) repeat(2, minmax(110px, 1fr)) 100px; gap: 10px; align-items: center; margin: 0 -8px; padding: 9px 8px; font-size: 13px; }
.quota-row:not(.head) + .quota-row { border-top: 1px solid var(--cm-border); }
.head { background: var(--cm-bg); border-radius: 6px; color: var(--cm-muted); font-size: 12px; }
.head h4 { margin: 0; display: flex; align-items: center; gap: 8px; font-size: 14px; color: var(--cm-text); }
.level-exhausted { background: color-mix(in srgb, var(--el-color-danger) 5%, transparent); }
.level-tight { background: color-mix(in srgb, var(--el-color-warning) 6%, transparent); }
.account { overflow-wrap: anywhere; }
.state { justify-self: end; }
.cell-label { display: none; }
@container (max-width: 500px) {
  .quota-row { grid-template-columns: repeat(2, minmax(0, 1fr)); row-gap: 6px; }
  .head h4 { grid-column: 1 / -1; }
  .head span { display: none; }
  .account { grid-column: 1 / -1; grid-row: 1; padding-right: 110px; }
  .state { grid-column: 2; grid-row: 1; }
  .cell-label { display: block; color: var(--cm-muted); font-size: 12px; margin-bottom: 2px; }
}
</style>
