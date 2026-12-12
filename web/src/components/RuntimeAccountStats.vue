<script setup lang="ts">
import { computed } from 'vue'
import { useI18n } from 'vue-i18n'
import type { RuntimeNode } from '@/api/runtimeNodes'
import { BACKENDS, providerIcon, providerLabel } from '@/utils/models'

/** 运行时页标签栏右侧的账号摘要：各底座有几个账号、单价，以及按月估算的总费用。 */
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
    <span class="total">{{ t('runtimeAccountStats.accounts', { n: total }) }}</span>
    <span
      v-for="row in rows"
      :key="row.provider"
      class="item"
      :title="t('runtimeAccountStats.priceHint', { name: providerLabel(row.provider), price: usd(row.price), n: row.count, subtotal: usd(row.count * row.price) })"
      :data-test="`account-count-${row.provider}`"
    >
      <img
        :src="providerIcon(row.provider)"
        :alt="providerLabel(row.provider)"
        width="16"
        height="16"
      ><b class="count">{{ row.count }}</b><span class="price">×{{ usd(row.price) }}</span>
    </span>
    <span
      class="cost"
      :title="t('runtimeAccountStats.costHint')"
    >
      {{ t('runtimeAccountStats.monthlyCost') }}<b data-test="account-monthly-cost">{{ usd(cost) }}</b>
    </span>
  </div>
</template>
<style scoped>
.account-stats { display: flex; align-items: center; flex-wrap: wrap; gap: 4px 14px; font-size: 13px; color: var(--el-text-color-secondary); white-space: nowrap; }
.item { display: inline-flex; align-items: center; gap: 5px; cursor: default; }
.item img { display: block; }
.count { color: var(--el-text-color-primary); font-weight: 600; font-variant-numeric: tabular-nums; }
.price { font-size: 12px; color: var(--el-text-color-placeholder); }
.total, .cost { cursor: default; }
.cost { padding-left: 14px; border-left: 1px solid var(--el-border-color); }
.cost b { margin-left: 6px; color: var(--el-text-color-primary); font-size: 15px; font-weight: 600; font-variant-numeric: tabular-nums; }
</style>
