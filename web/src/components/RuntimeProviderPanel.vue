<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import type { RuntimeNode } from '@/api/runtimeNodes'
import type { QuotaSource } from '@/utils/runtimeTelemetry'
import { quotaElapsed, quotaWindows, modelHealth } from '@/utils/runtimeTelemetry'
import { BACKENDS, providerIcon, providerLabel } from '@/utils/models'
import { formatDateTime, pctColor } from '@/utils/format'
import { useQuotaNow } from '@/composables/useQuotaNow'
import QuotaTrack from '@/components/QuotaTrack.vue'
import QuotaBar from '@/components/QuotaBar.vue'
import RuntimeBotsDialog from '@/components/RuntimeBotsDialog.vue'

/** 按底座（Claude、Codex/GPT…）看：同一个账号登录在几台节点上只算一行，只列登录正常的账号。 */
const props = defineProps<{ nodes: RuntimeNode[] }>()
const { t } = useI18n()

interface AccountRow {
  key: string; account: string; inUse: boolean; nodes: { name: string; active: boolean }[]
  bots: number; quota: QuotaSource | null; exhaustedUntil: string | null; auth?: 'oauth' | 'token'
  /** 这个账号正在用、有员工绑定的实例，点员工数时按它们查。 */
  relayIds: string[]
  /** [5h, 7d]；没采到额度时为空。 */
  windows: ReturnType<typeof quotaWindows>
}
/** windows：要显示的额度列，1=7 天、0=5 小时；有账号采到 5 小时用量才加 5 小时列。 */
interface ProviderSummary { provider: string; accounts: AccountRow[]; hidden: number; nodeCount: number; bots: number; avg5h: number | null; avg7d: number | null; tight: number; windows: number[] }

function authFailed(node: RuntimeNode, provider: string) {
  const backend = node.backends.find(b => b.model_provider === provider)
  return modelHealth(backend?.model_health) === 'auth_fail' || backend?.health_status === 'auth_fail'
}
function observedAt(quota: QuotaSource | null) {
  const windows = quota?.quota_observation?.windows
  return Date.parse(windows?.five_hour?.observed_at ?? windows?.seven_day?.observed_at ?? quota?.rate_limit_probed_at ?? '') || 0
}
/** 同一账号多处观测时取最新的一次。 */
function newer(a: QuotaSource | null, b: QuotaSource | null) {
  return observedAt(b) > observedAt(a) ? b : a
}

function summarize(provider: string): ProviderSummary {
  const rows = new Map<string, AccountRow>()
  let hidden = 0
  const add = (key: string, account: string, node: RuntimeNode, active: boolean, bots: number, quota: QuotaSource | null, exhaustedUntil: string | null, auth?: 'oauth' | 'token', relayId?: string) => {
    const row = rows.get(key) ?? { key, account, inUse: false, nodes: [], bots: 0, quota: null, exhaustedUntil: null, auth, windows: [], relayIds: [] }
    row.inUse ||= active
    row.nodes.push({ name: node.name, active })
    row.bots += bots
    if (bots && relayId) row.relayIds.push(relayId)
    row.quota = newer(row.quota, quota)
    if (exhaustedUntil && (!row.exhaustedUntil || exhaustedUntil > row.exhaustedUntil)) row.exhaustedUntil = exhaustedUntil
    rows.set(key, row)
  }
  for (const node of props.nodes) {
    const cap = node.capabilities[provider]
    if (!cap?.installed) continue
    const backend = node.backends.find(b => b.model_provider === provider)
    const nodeOk = node.is_active && node.online
    const bots = backend?.bot_count ?? 0
    if (cap.seats?.length) {
      for (const seat of cap.seats) {
        // 正在用的席位：节点在线、登录正常且推理检查没被拒；备用席位只看登录状态。
        const ok = nodeOk && seat.login === 'ready' && !(seat.active && authFailed(node, provider))
        if (!ok) { hidden++; continue }
        const account = seat.account || seat.label
        add(account.toLowerCase(), account, node, seat.active, seat.active ? bots : 0, seat.quota ?? (seat.active ? backend ?? null : null), seat.quota?.exhausted_until ?? null, seat.auth, backend?.id)
      }
    } else {
      if (!nodeOk || cap.login !== 'ready' || authFailed(node, provider)) { hidden++; continue }
      const account = cap.account || t('runtimeProviders.unknownAccount', { node: node.name })
      add(cap.account ? cap.account.toLowerCase() : `node:${node.id}`, account, node, true, bots, backend ?? null, null, undefined, backend?.id)
    }
  }
  const accounts = [...rows.values()].sort((a, b) => Number(b.inUse) - Number(a.inUse) || b.bots - a.bots || a.account.localeCompare(b.account))
  for (const a of accounts) a.windows = a.quota ? quotaWindows(a.quota, provider) : []
  const pcts = (i: number) => accounts.map(a => a.windows[i]?.pct ?? null).filter((p): p is number => typeof p === 'number')
  const avg = (list: number[]) => list.length ? Math.round(list.reduce((s, n) => s + n, 0) / list.length) : null
  const p5 = pcts(0), p7 = pcts(1)
  const tight = accounts.filter((a) => {
    if (a.exhaustedUntil && Date.parse(a.exhaustedUntil) > Date.now()) return true
    return (a.windows[0]?.pct ?? 0) >= 90 || (a.windows[1]?.pct ?? 0) >= 80
  }).length
  return {
    provider, accounts, hidden, tight, windows: p5.length ? [1, 0] : [1],
    nodeCount: new Set(accounts.flatMap(a => a.nodes.map(n => n.name))).size,
    bots: accounts.reduce((s, a) => s + a.bots, 0),
    avg5h: avg(p5), avg7d: avg(p7),
  }
}

const summaries = computed(() => BACKENDS.map(summarize))
const now = useQuotaNow()
function averageBars(summary: ProviderSummary) {
  return (['5h', '7d'] as const).map((label, index) => {
    const windows = summary.accounts.map(a => a.windows[index]).filter(w => w?.pct != null)
    const times = windows.map(w => quotaElapsed(label, w.resetsAt, now.value)).filter(n => n !== null)
    const elapsed = times.length ? times.reduce((sum, n) => sum + n, 0) / times.length : null
    const pct = index ? summary.avg7d : summary.avg5h
    const progress = elapsed === null ? t('runtimeNodes.quotaResetUnknown') : t('runtimeNodes.quotaAverageTime', {
      pct: Math.round(elapsed), count: times.length, total: windows.length,
    })
    return { label, pct, elapsed, progress }
  })
}
const selected = ref<string>('claude')
// 默认选中有正常账号的第一个底座。
watch(summaries, (list) => {
  if (!list.find(s => s.provider === selected.value)?.accounts.length) selected.value = list.find(s => s.accounts.length)?.provider ?? selected.value
}, { immediate: true })
const current = computed(() => summaries.value.find(s => s.provider === selected.value)!)
/** 点「绑定员工」打开的员工与用量弹框。 */
const botsTarget = ref<{ relayIds: string[]; title: string } | null>(null)
function openBots(relayIds: string[], title: string) {
  if (relayIds.length) botsTarget.value = { relayIds, title }
}
</script>

<template>
  <div
    class="provider-panel"
    data-test="runtime-provider-panel"
  >
    <div class="provider-cards">
      <button
        v-for="s in summaries"
        :key="s.provider"
        type="button"
        class="provider-card"
        :class="{ selected: s.provider === selected, empty: !s.accounts.length }"
        :data-test="`provider-card-${s.provider}`"
        @click="selected = s.provider"
      >
        <div class="card-head">
          <img
            :src="providerIcon(s.provider)"
            alt=""
            width="22"
            height="22"
          ><span>{{ providerLabel(s.provider) }}</span>
        </div>
        <div class="card-count">
          <strong>{{ s.accounts.length }}</strong><span>{{ t('runtimeProviders.healthyAccounts') }}</span>
        </div>
        <div class="card-bars">
          <el-tooltip
            v-for="bar in averageBars(s)"
            :key="bar.label"
            :disabled="bar.pct === null"
            placement="top"
            effect="light"
            :show-after="500"
            :hide-after="0"
          >
            <template #content>
              <strong>{{ t('runtimeProviders.avg' + bar.label) }} {{ bar.pct }}%</strong>
              <div>{{ bar.progress }}</div>
            </template>
            <div
              class="mini-bar"
              :aria-label="bar.pct === null ? undefined : `${bar.label} ${bar.pct}% · ${bar.progress}`"
            >
              <span>{{ bar.label }}</span>
              <QuotaTrack
                :pct="bar.pct ?? 0"
                :elapsed="bar.elapsed"
              />
              <span class="mini-pct">{{ bar.pct == null ? '—' : `${bar.pct}%` }}</span>
            </div>
          </el-tooltip>
        </div>
      </button>
    </div>

    <section class="provider-detail">
      <div class="stats">
        <div class="stat">
          <span>{{ t('runtimeProviders.healthyAccounts') }}</span>
          <strong>{{ current.accounts.length }}</strong>
          <small>{{ t('runtimeProviders.inUseStandby', { a: current.accounts.filter(a => a.inUse).length, b: current.accounts.filter(a => !a.inUse).length }) }}</small>
        </div>
        <div class="stat">
          <span>{{ t('runtimeProviders.nodes') }}</span><strong>{{ current.nodeCount }}</strong>
        </div>
        <div class="stat">
          <span>{{ t('runtimeProviders.bots') }}</span><strong><el-button
            link
            type="primary"
            class="stat-link"
            :disabled="!current.bots"
            :title="t('runtimeBots.open')"
            data-test="provider-bots-total"
            @click="openBots(current.accounts.flatMap(a => a.relayIds), providerLabel(current.provider))"
          >{{ current.bots }}</el-button></strong>
        </div>
        <div class="stat">
          <span>{{ t('runtimeProviders.avg5h') }}</span>
          <strong :style="{ color: current.avg5h == null ? undefined : pctColor(current.avg5h) }">{{ current.avg5h == null ? '—' : `${current.avg5h}%` }}</strong>
        </div>
        <div class="stat">
          <span>{{ t('runtimeProviders.avg7d') }}</span>
          <strong :style="{ color: current.avg7d == null ? undefined : pctColor(current.avg7d) }">{{ current.avg7d == null ? '—' : `${current.avg7d}%` }}</strong>
        </div>
        <div class="stat">
          <span>{{ t('runtimeProviders.tight') }}</span>
          <strong :class="{ warn: current.tight }">{{ current.tight }}</strong>
          <small>{{ t('runtimeProviders.tightHint') }}</small>
        </div>
      </div>

      <el-empty
        v-if="!current.accounts.length"
        :description="t('runtimeProviders.empty')"
      />
      <div
        v-else
        class="table-scroll"
      >
        <el-table
          :data="current.accounts"
          row-key="key"
          size="small"
          class="account-table"
        >
          <el-table-column
            :label="t('runtimeProviders.account')"
            min-width="220"
          >
            <template #default="{ row }: { row: AccountRow }">
              <div
                class="account"
                :title="row.account"
              >
                {{ row.account }}
              </div>
              <div class="one-line">
                <el-tag
                  size="small"
                  :type="row.inUse ? 'success' : 'info'"
                >
                  {{ row.inUse ? t('runtimeProviders.inUse') : t('runtimeProviders.standby') }}
                </el-tag>
                <el-tag
                  v-if="row.auth === 'token'"
                  size="small"
                  type="info"
                >
                  {{ t('runtimeProviders.longToken') }}
                </el-tag>
                <el-tag
                  v-if="row.exhaustedUntil && Date.parse(row.exhaustedUntil) > Date.now()"
                  size="small"
                  type="danger"
                >
                  {{ t('runtimeProviders.exhausted', { time: formatDateTime(row.exhaustedUntil) }) }}
                </el-tag>
              </div>
            </template>
          </el-table-column>
          <el-table-column
            v-for="i in current.windows"
            :key="i"
            :label="t(i ? 'relays.rate7d' : 'relays.rate5h')"
            min-width="170"
          >
            <template #default="{ row }: { row: AccountRow }">
              <QuotaBar
                v-if="row.windows[i]?.pct != null"
                :label="row.windows[i].label"
                hide-label
                :pct="row.windows[i].pct"
                :resets-at="row.windows[i].resetsAt"
                :state="row.windows[i].state"
              />
              <span
                v-else
                class="muted"
              >—</span>
            </template>
          </el-table-column>
          <el-table-column
            :label="t('runtimeProviders.nodes')"
            min-width="200"
          >
            <template #default="{ row }: { row: AccountRow }">
              <div
                class="one-line"
                :title="row.nodes.map(n => n.name).join(', ')"
              >
                <el-tag
                  v-for="n in row.nodes.slice(0, 2)"
                  :key="n.name"
                  size="small"
                  :type="n.active ? 'primary' : 'info'"
                  :effect="n.active ? 'light' : 'plain'"
                >
                  {{ n.name }}
                </el-tag>
                <el-tag
                  v-if="row.nodes.length > 2"
                  size="small"
                  type="info"
                  effect="plain"
                >
                  +{{ row.nodes.length - 2 }}
                </el-tag>
              </div>
            </template>
          </el-table-column>
          <el-table-column
            :label="t('runtimeProviders.bots')"
            width="100"
            align="center"
          >
            <template #default="{ row }: { row: AccountRow }">
              <el-button
                v-if="row.bots"
                link
                type="primary"
                :title="t('runtimeBots.open')"
                data-test="provider-account-bots"
                @click="openBots(row.relayIds, row.account)"
              >
                {{ row.bots }}
              </el-button>
              <span v-else>0</span>
            </template>
          </el-table-column>
        </el-table>
      </div>
      <p
        v-if="current.hidden"
        class="muted hidden-note"
      >
        {{ t('runtimeProviders.hidden', { n: current.hidden }) }}
      </p>
    </section>
    <RuntimeBotsDialog
      v-if="botsTarget"
      :visible="!!botsTarget"
      :relay-ids="botsTarget.relayIds"
      :title="botsTarget.title"
      @update:visible="botsTarget = $event ? botsTarget : null"
    />
  </div>
</template>

<style scoped>
.provider-panel { margin-top: 12px; }
.provider-cards { display: grid; grid-template-columns: repeat(auto-fill, minmax(220px, 1fr)); gap: 12px; margin-bottom: 20px; }
.provider-card { display: flex; flex-direction: column; gap: 10px; padding: 14px 16px; border: 1px solid var(--el-border-color); border-radius: 8px; background: var(--el-bg-color); text-align: left; cursor: pointer; font: inherit; color: inherit; transition: border-color .15s, box-shadow .15s; }
.provider-card:hover { border-color: var(--el-color-primary-light-5); }
.provider-card.selected { border-color: var(--el-color-primary); box-shadow: 0 0 0 2px var(--el-color-primary-light-8); }
.provider-card.empty { opacity: .6; }
.card-head { display: flex; align-items: center; gap: 8px; font-weight: 600; }
.card-count { display: flex; align-items: baseline; gap: 6px; }
.card-count strong { font-size: 26px; line-height: 1; }
.card-count span { color: var(--el-text-color-secondary); font-size: 12px; }
.card-bars { display: flex; flex-direction: column; gap: 4px; }
.mini-bar { display: grid; grid-template-columns: 22px 1fr 36px; align-items: center; gap: 6px; font-size: 12px; color: var(--el-text-color-secondary); }
.mini-pct { text-align: right; }
.stats { display: grid; grid-template-columns: repeat(auto-fill, minmax(150px, 1fr)); gap: 12px; margin-bottom: 16px; }
.stat { display: flex; flex-direction: column; gap: 4px; padding: 12px 14px; border-radius: 6px; background: var(--el-fill-color-light); }
.stat span { color: var(--el-text-color-secondary); font-size: 12px; }
.stat strong { font-size: 22px; }
.stat .stat-link { font-size: 22px; font-weight: 700; height: auto; padding: 0; }
.stat strong.warn { color: var(--el-color-danger); }
.muted, small { color: var(--el-text-color-secondary); font-size: 12px; }
/* 每行最多两行：账号一行、标签一行；节点标签只占一行，放不下的用悬停提示看全。 */
.account { font-weight: 600; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.one-line { display: flex; flex-wrap: nowrap; gap: 4px; overflow: hidden; }
.one-line .el-tag { flex-shrink: 0; }
.account-table :deep(.el-table__cell) { padding: 6px 0; vertical-align: middle; }
.account-table :deep(.quota-bar) { line-height: 1.5; }
.table-scroll { overflow-x: auto; }
.hidden-note { margin-top: 12px; }
</style>
