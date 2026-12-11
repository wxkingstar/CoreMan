<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import { runtimeBotUsage, type RuntimeBotUsage } from '@/api/runtimeNodes'
import { tokenKeys, totalTokens } from '@/api/statistics'
import { errorMessage } from '@/utils/errors'

/** 绑定在一个或几个运行时实例上的 AI 员工，以及每人最近几天在这些实例上的 Token 用量与估算费用。 */
const props = defineProps<{ visible: boolean; relayIds: string[]; title: string }>()
const emit = defineEmits<{ 'update:visible': [boolean] }>()
const { t, locale } = useI18n()

const DAY_OPTIONS = [1, 7, 30]
const days = ref(7)
const items = ref<RuntimeBotUsage[]>([])
const loading = ref(false)
const error = ref('')
/** 多个实例（同一账号登录在几台节点上）时多一列运行时。 */
const multi = computed(() => new Set(items.value.map(i => i.relay_id)).size > 1)
let seq = 0

async function load() {
  if (!props.visible || !props.relayIds.length) return
  const mine = ++seq
  loading.value = true
  error.value = ''
  try {
    const data = await runtimeBotUsage(props.relayIds, days.value)
    if (mine === seq) items.value = data.items
  } catch (e) {
    if (mine === seq) { items.value = []; error.value = errorMessage(e) }
  } finally {
    if (mine === seq) loading.value = false
  }
}
watch(() => [props.visible, props.relayIds.join(','), days.value] as const, () => { void load() }, { immediate: true })

const total = (row: RuntimeBotUsage) => totalTokens(row)
/** 默认按 Token 合计倒序，用量最大的员工排在最前。 */
const rows = computed(() => [...items.value].sort((a, b) => total(b) - total(a) || b.messages - a.messages || a.name.localeCompare(b.name)))
const compact = (value: number) => new Intl.NumberFormat(locale.value, { notation: 'compact', maximumFractionDigits: 1 }).format(value)
const tokens = (value: number | null) => value == null ? '—' : compact(value)
const money = (value: number | null) => value == null ? '—' : `$${value.toFixed(2)}`
const full = (value: number | null) => value == null ? t('runtimeBots.unmeasured') : value.toLocaleString()

const sum = computed(() => {
  const list = items.value
  const add = (pick: (r: RuntimeBotUsage) => number | null) => list.reduce((s, r) => s + (pick(r) ?? 0), 0)
  return {
    messages: add(r => r.messages),
    tokens: Object.fromEntries(tokenKeys.map(k => [k, add(r => r[k])])) as Record<typeof tokenKeys[number], number>,
    total: add(total),
    cost: list.some(r => r.cost_usd != null) ? add(r => r.cost_usd) : null,
  }
})
function summary() {
  const cells = [t('runtimeBots.sum'), ...(multi.value ? [''] : []), '', String(sum.value.messages)]
  cells.push(...tokenKeys.map(k => compact(sum.value.tokens[k])), compact(sum.value.total), money(sum.value.cost))
  return cells
}
const sortBy = (pick: (r: RuntimeBotUsage) => number | null) => (a: RuntimeBotUsage, b: RuntimeBotUsage) => (pick(a) ?? -1) - (pick(b) ?? -1)
</script>

<template>
  <el-dialog
    :model-value="visible"
    :title="t('runtimeBots.title', { name: title })"
    width="1100px"
    data-test="runtime-bots-dialog"
    @update:model-value="emit('update:visible', $event)"
  >
    <div class="head">
      <el-radio-group
        v-model="days"
        size="small"
      >
        <el-radio-button
          v-for="n in DAY_OPTIONS"
          :key="n"
          :value="n"
        >
          {{ t('runtimeBots.days', { n }) }}
        </el-radio-button>
      </el-radio-group>
      <small class="muted">{{ t('runtimeBots.hint') }}</small>
    </div>
    <el-alert
      v-if="error"
      type="error"
      :closable="false"
      :title="error"
    />
    <el-table
      v-else
      v-loading="loading"
      :data="rows"
      row-key="bot_id"
      size="small"
      max-height="560"
      show-summary
      :summary-method="summary"
      :empty-text="t('runtimeBots.empty')"
    >
      <el-table-column
        :label="t('runtimeBots.bot')"
        min-width="180"
        fixed
      >
        <template #default="{ row }: { row: RuntimeBotUsage }">
          <div class="bot-cell">
            <el-avatar
              :size="22"
              :src="row.avatar_url ?? undefined"
            >
              {{ row.name.slice(0, 1) }}
            </el-avatar>
            <router-link
              class="ellipsis"
              :to="{ name: 'bot-detail', params: { id: row.bot_id } }"
              :title="row.bot_key"
            >
              {{ row.name }}
            </router-link>
            <el-tag
              v-if="row.kind === 'assistant'"
              size="small"
              type="info"
            >
              {{ t('runtimeBots.assistant') }}
            </el-tag>
            <el-tag
              v-if="!row.enabled"
              size="small"
              type="warning"
            >
              {{ t('runtimeBots.disabled') }}
            </el-tag>
          </div>
        </template>
      </el-table-column>
      <el-table-column
        v-if="multi"
        prop="runtime_name"
        :label="t('runtimeBots.runtime')"
        min-width="110"
        sortable
      />
      <el-table-column
        prop="model"
        :label="t('runtimeBots.model')"
        min-width="150"
        show-overflow-tooltip
      />
      <el-table-column
        prop="messages"
        :label="t('runtimeBots.messages')"
        width="90"
        align="right"
        sortable
      />
      <el-table-column
        v-for="key in tokenKeys"
        :key="key"
        :label="t(`statistics.${key}`)"
        width="118"
        align="right"
        sortable
        :sort-method="sortBy(r => r[key])"
      >
        <template #default="{ row }: { row: RuntimeBotUsage }">
          <span :title="full(row[key])">{{ tokens(row[key]) }}</span>
        </template>
      </el-table-column>
      <el-table-column
        :label="t('statistics.tokens')"
        width="110"
        align="right"
        sortable
        :sort-method="sortBy(total)"
      >
        <template #default="{ row }: { row: RuntimeBotUsage }">
          <strong :title="full(total(row))">{{ compact(total(row)) }}</strong>
        </template>
      </el-table-column>
      <el-table-column
        :label="t('runtimeBots.cost')"
        width="110"
        align="right"
        sortable
        :sort-method="sortBy(r => r.cost_usd)"
      >
        <template #default="{ row }: { row: RuntimeBotUsage }">
          <span :title="t('statistics.coverage', { n: row.cost_measured, total: row.messages })">{{ money(row.cost_usd) }}</span>
        </template>
      </el-table-column>
    </el-table>
  </el-dialog>
</template>

<style scoped>
.head { display: flex; align-items: center; gap: 12px; flex-wrap: wrap; margin-bottom: 12px; }
.muted { color: var(--el-text-color-secondary); }
.bot-cell { display: flex; align-items: center; gap: 6px; min-width: 0; }
.ellipsis { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
</style>
