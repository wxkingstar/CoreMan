<script setup lang="ts">
import { computed } from 'vue'
import { useI18n } from 'vue-i18n'
import type { RuntimeNode } from '@/api/runtimeNodes'
import { BACKENDS, providerIcon, providerLabel } from '@/utils/models'
import { modelHealth } from '@/utils/runtimeTelemetry'

/** 运行时页标签栏右侧的账号摘要：各底座有几个账号、单价，以及按月估算的总费用。 */
const props = defineProps<{ nodes: RuntimeNode[] }>()
const { t } = useI18n()

/** 每个账号的月费（美元）。 */
const MONTHLY_USD: Record<string, number> = { claude: 200, antigravity: 200, codex: 200, opencode: 10 }

/** 登录失效：本地凭据还在，但推理检查被拒（与运行时列表的「登录失效」同一判断）。 */
function authFailed(node: RuntimeNode, provider: string) {
  const backend = node.backends.find(b => b.model_provider === provider)
  return modelHealth(backend?.model_health) === 'auth_fail' || backend?.health_status === 'auth_fail'
}

/**
 * 按账号统计在线节点上能用的账号：同一账号登录在几台节点、几个席位上只算一个。
 * 未登录、登录失效的席位不计入；读不到账号的席位（长期令牌、旧版节点）认不出是哪个号，
 * 可能与已有账号重复，也不计入，只记个数提示。
 */
function accounts(provider: string) {
  const keys = new Set<string>()
  let unknown = 0
  for (const node of props.nodes) {
    // 离线节点不计入：停用、到期停机的机器上残留的登录信息不代表在用的号。
    if (!node.online) continue
    const cap = node.capabilities[provider]
    if (!cap?.installed) continue
    const failed = authFailed(node, provider)
    const seats = cap.seats?.length ? cap.seats : [{ account: cap.account ?? '', login: cap.login, active: true }]
    for (const seat of seats) {
      if (seat.login !== 'ready' || (seat.active && failed)) continue
      if (seat.account) keys.add(seat.account.trim().toLowerCase())
      else unknown++
    }
  }
  return { count: keys.size, unknown }
}

const rows = computed(() => BACKENDS.map(provider => ({ provider, ...accounts(provider), price: MONTHLY_USD[provider] ?? 0 })))
const unknown = computed(() => rows.value.reduce((sum, r) => sum + r.unknown, 0))
const total = computed(() => rows.value.reduce((sum, r) => sum + r.count, 0))
const cost = computed(() => rows.value.reduce((sum, r) => sum + r.count * r.price, 0))
const usd = (n: number) => `$${n.toLocaleString('en-US')}`
</script>
<template>
  <div
    class="account-stats"
    data-test="runtime-account-stats"
  >
    <span
      class="total"
      :title="unknown ? t('runtimeAccountStats.unknownHint', { n: unknown }) : undefined"
    >{{ t('runtimeAccountStats.accounts', { n: total }) }}<sup
      v-if="unknown"
      class="unknown"
      data-test="account-unknown"
    >?</sup></span>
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
.unknown { margin-left: 2px; color: var(--el-color-warning); font-weight: 600; }
.cost { padding-left: 14px; border-left: 1px solid var(--el-border-color); }
.cost b { margin-left: 6px; color: var(--el-text-color-primary); font-size: 15px; font-weight: 600; font-variant-numeric: tabular-nums; }
</style>
