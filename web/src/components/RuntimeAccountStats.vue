<script setup lang="ts">
import { computed } from 'vue'
import { useI18n } from 'vue-i18n'
import type { RuntimeNode } from '@/api/runtimeNodes'
import { BACKENDS, providerIcon, providerLabel } from '@/utils/models'

/** 运行时页抬头右侧的账号统计：各底座有几个账号、按月费估算总费用。 */
const props = defineProps<{ nodes: RuntimeNode[] }>()
const { t } = useI18n()

/** 每个账号的月费（美元）。 */
const MONTHLY_USD: Record<string, number> = { claude: 200, antigravity: 200, codex: 200, opencode: 10 }

/** 同一账号登录在几台节点、几个席位上只算一个；读不到账号的长期令牌席位按席位名算。 */
function accountKeys(provider: string) {
  const keys = new Set<string>()
  for (const node of props.nodes) {
    const cap = node.capabilities[provider]
    if (!cap?.installed) continue
    if (cap.seats?.length) {
      for (const seat of cap.seats) {
        if (seat.account) keys.add(seat.account.toLowerCase())
        else if (seat.login === 'ready') keys.add(`seat:${node.id}:${seat.id}`)
      }
    } else if (cap.account) {
      keys.add(cap.account.toLowerCase())
    } else if (cap.login === 'ready') {
      keys.add(`node:${node.id}`)
    }
  }
  return keys.size
}

const rows = computed(() => BACKENDS.map(provider => ({ provider, count: accountKeys(provider), price: MONTHLY_USD[provider] ?? 0 })))
const total = computed(() => rows.value.reduce((sum, r) => sum + r.count, 0))
const cost = computed(() => rows.value.reduce((sum, r) => sum + r.count * r.price, 0))
const usd = (n: number) => `$${n.toLocaleString('en-US')}`
</script>
<template>
  <div
    class="account-stats"
    data-test="runtime-account-stats"
  >
    <div class="stat total">
      <span class="label">{{ t('runtimeAccountStats.accounts') }}</span>
      <span class="value">{{ total }}</span>
    </div>
    <div
      v-for="row in rows"
      :key="row.provider"
      class="stat"
      :title="t('runtimeAccountStats.priceHint', { name: providerLabel(row.provider), price: usd(row.price) })"
      :data-test="`account-count-${row.provider}`"
    >
      <span class="label">
        <img
          :src="providerIcon(row.provider)"
          alt=""
          width="16"
          height="16"
        >{{ providerLabel(row.provider) }}
      </span>
      <span class="value">{{ row.count }}</span>
    </div>
    <div
      class="stat cost"
      :title="t('runtimeAccountStats.costHint')"
    >
      <span class="label">{{ t('runtimeAccountStats.monthlyCost') }}</span>
      <span
        class="value"
        data-test="account-monthly-cost"
      >{{ usd(cost) }}</span>
    </div>
  </div>
</template>
<style scoped>
.account-stats { display: flex; flex-wrap: wrap; align-items: stretch; border: 1px solid var(--el-border-color-lighter); border-radius: 8px; background: var(--el-bg-color); }
.stat { display: flex; flex-direction: column; justify-content: center; gap: 2px; padding: 6px 14px; min-width: 0; }
.stat + .stat { border-left: 1px solid var(--el-border-color-lighter); }
.label { display: inline-flex; align-items: center; gap: 5px; font-size: 12px; color: var(--el-text-color-secondary); white-space: nowrap; }
.value { font-size: 18px; font-weight: 600; line-height: 1.3; font-variant-numeric: tabular-nums; }
.cost .value { color: var(--el-color-primary); }
@media (max-width: 640px) { .stat + .stat { border-left: 0; } }
</style>
