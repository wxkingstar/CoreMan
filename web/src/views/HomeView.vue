<script setup lang="ts">
import HomeFilms from '@/components/HomeFilms.vue'
import ActiveTasksPanel from '@/components/home/ActiveTasksPanel.vue'
import NodeLoadPanel from '@/components/home/NodeLoadPanel.vue'
import RuntimeQuotaPanel from '@/components/home/RuntimeQuotaPanel.vue'
import UsageTrend from '@/components/home/UsageTrend.vue'
import WorkspaceSpacePanel from '@/components/home/WorkspaceSpacePanel.vue'
import { accountRows } from '@/components/home/runtimeLevels'
import { Opportunity } from '@element-plus/icons-vue'
import { computed, onMounted, reactive, ref, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import { runtime } from '@/api/admin'
import { onboarding, type OnboardingStatus } from '@/api/onboarding'
import { runtimeNodes, type RuntimeNode } from '@/api/runtimeNodes'
import { statistics, type Statistics } from '@/api/statistics'
import type { RuntimeQueue, RuntimeTask } from '@/api/types'
import { workspaceFleet, type FleetUsageItem } from '@/api/workspace'
import { useAuthStore } from '@/stores/auth'
import { FEEDBACK_MS, useSeatFeedback } from '@/stores/seatFeedback'
const { t } = useI18n()
const auth = useAuthStore()
const role = computed(() => auth.user?.role ?? '')
// 运行状态接口（队列、进行中的任务）给组长以上；工作目录占用只给平台管理员。
const operator = computed(() => ['team_lead', 'ai_committee', 'platform_admin'].includes(role.value))
const admin = computed(() => role.value === 'platform_admin')
const nodes = ref<RuntimeNode[] | null>(null), usage = ref<Statistics | null>(null)
const queue = ref<RuntimeQueue | null>(null), tasks = ref<RuntimeTask[] | null>(null), space = ref<FleetUsageItem[] | null>(null)
const onboardingStatus = ref<OnboardingStatus | null>(null)
const showOnboardingBanner = computed(() => admin.value && onboardingStatus.value !== null && !onboardingStatus.value.completed_at)
const busy = ref(false), updatedAt = ref(''), now = ref(Date.now())
const errors = reactive({ nodes: '', usage: '' })
const message = (reason: unknown) => reason instanceof Error ? reason.message : t('workspace.failedHint')
async function load() {
  if (busy.value) return
  busy.value = true
  Object.assign(errors, { nodes: '', usage: '' })
  if (admin.value) onboarding.status().then((s) => { onboardingStatus.value = s }, () => { onboardingStatus.value = null })
  // 每个接口各按自己的权限范围返回；没权限的不请求，失败的只影响自己那一块。
  const [n, u, q, tk, sp] = await Promise.allSettled([
    runtimeNodes.list(), statistics.get({ timezone: 'Asia/Shanghai' }),
    operator.value ? runtime.queue() : Promise.resolve(null),
    operator.value ? runtime.tasks({ status: 'active', limit: 200 }) : Promise.resolve(null),
    admin.value ? workspaceFleet.usage() : Promise.resolve(null),
  ])
  nodes.value = n.status === 'fulfilled' ? n.value : null; if (n.status === 'rejected') errors.nodes = message(n.reason)
  usage.value = u.status === 'fulfilled' ? u.value : null; if (u.status === 'rejected') errors.usage = message(u.reason)
  queue.value = q.status === 'fulfilled' ? q.value : null
  tasks.value = tk.status === 'fulfilled' ? tk.value : null
  space.value = sp.status === 'fulfilled' ? sp.value?.items ?? null : null
  now.value = Date.now()
  updatedAt.value = new Date().toLocaleTimeString()
  busy.value = false
}
const feedback = useSeatFeedback()
const rows = computed(() => nodes.value ? accountRows(nodes.value, now.value,
  admin.value || role.value === 'ai_committee' ? feedback.notices : undefined) : [])
const accounts = computed(() => rows.value.filter(row => !row.pending || row.pending === 'waitingAccount'))
// 只在等运行时确认时短暂刷新节点。手动刷新或离开首页时丢弃在途结果。
watch(() => !busy.value && rows.value.some(row => row.pending && row.pending !== 'pendingLogin'), (waiting, _, cleanup) => {
  if (!waiting) return
  const until = Date.now() + FEEDBACK_MS
  let stopped = false
  let timer = setTimeout(refreshNodes, 10000)
  cleanup(() => { stopped = true; clearTimeout(timer) })
  async function refreshNodes() {
    const next = await runtimeNodes.list().catch(() => null)
    if (stopped) return
    if (next) nodes.value = next
    now.value = Date.now()
    if (now.value < until) timer = setTimeout(refreshNodes, 10000)
  }
})
const activeNodes = computed(() => (nodes.value ?? []).filter(node => node.is_active))
const calls = computed(() => activeNodes.value.filter(node => node.online).reduce((s, node) => ({ calls: s.calls + (node.active_calls ?? 0), max: s.max + (node.max_concurrent ?? 0) }), { calls: 0, max: 0 }))
const pressed = computed(() => accounts.value.filter(row => row.level === 'tight' || row.level === 'exhausted').length)
const exhausted = computed(() => accounts.value.filter(row => row.level === 'exhausted').length)
/** 每台节点最近一次量到的磁盘：员工占用记录里带着它所在节点的磁盘读数，relay_name 是「节点名 / 底座」。 */
const disks = computed(() => {
  const latest: Record<string, { free: number; total: number; at: string }> = {}
  for (const item of space.value ?? []) {
    const { total, free } = item.usage.disk ?? {}
    if (!total || free == null) continue
    const name = item.relay_name.split(' / ')[0]
    if (!latest[name] || latest[name].at < item.measured_at) latest[name] = { free, total, at: item.measured_at }
  }
  return latest
})
const dash = (value: string | number | null | undefined) => busy.value || value == null ? '—' : value.toLocaleString()
onMounted(load)
</script>
<template>
  <section class="home-view">
    <div class="page-header">
      <div>
        <div class="eyebrow">
          COREMAN / {{ t('workspace.workspace') }}
        </div><h2>{{ t('workspace.greeting', { name: auth.user?.display_name ?? '' }) }}</h2>
      </div><div class="header-actions">
        <router-link
          class="advice-link"
          data-test="home-advice"
          :to="{ name: 'my-advice' }"
        >
          <el-icon><Opportunity /></el-icon>{{ t('menu.myAdvice') }}
        </router-link>
        <el-button
          :loading="busy"
          @click="load"
        >
          {{ t('common.refresh') }}
        </el-button>
      </div>
    </div>
    <el-alert
      v-if="showOnboardingBanner"
      data-test="onboarding-banner"
      type="info"
      :closable="false"
      show-icon
    >
      <template #title>
        {{ t('onboarding.banner') }}
        <router-link :to="{ name: 'setup' }">
          {{ t('onboarding.bannerAction') }}
        </router-link>
      </template>
    </el-alert>
    <p class="cm-page-intro">
      {{ t('home.hint') }}
    </p>
    <div
      class="summary-grid"
      :aria-busy="busy"
    >
      <el-card data-test="kpi-running">
        <span>{{ t('home.running') }}</span><strong>{{ nodes ? dash(calls.calls) : '—' }}</strong>
        <small>{{ errors.nodes || t('home.runningHint', { max: calls.max || '—' }) }}<template v-if="queue"> · {{ t('home.queued', { n: queue.queued.normal + queue.queued.fast }) }}</template></small>
      </el-card>
      <el-card data-test="kpi-nodes">
        <span>{{ t('home.nodes') }}</span><strong>{{ nodes ? `${dash(activeNodes.filter(node => node.online).length)}` : '—' }}</strong>
        <small>{{ errors.nodes || t('home.nodesHint', { n: activeNodes.length }) }}</small>
      </el-card>
      <el-card
        data-test="kpi-tight"
        :class="{ alarm: pressed > 0 }"
      >
        <span>{{ t('home.tight') }}</span><strong>{{ nodes ? dash(pressed) : '—' }}</strong>
        <small>{{ errors.nodes || t('home.tightHint', { n: accounts.length, exhausted }) }}</small>
      </el-card>
      <el-card data-test="kpi-cost">
        <span>{{ t('statistics.cost') }}</span><strong>{{ busy ? '—' : usage?.total.cost_usd == null ? t('statistics.unknown') : `$${Math.round(usage.total.cost_usd).toLocaleString()}` }}</strong>
        <small>{{ errors.usage || (usage ? t('statistics.coverage', { n: usage.total.cost_usd_measured, total: usage.total.messages }) : t('workspace.unknown')) }}</small>
      </el-card>
    </div>
    <p
      v-if="usage"
      class="period"
    >
      {{ t('workspace.period', usage) }} · {{ t('workspace.costHint') }}
    </p>
    <UsageTrend
      v-if="usage"
      :usage="usage"
    />
    <div
      v-if="nodes"
      class="home-grid"
    >
      <RuntimeQuotaPanel :rows="rows" />
      <NodeLoadPanel
        :nodes="nodes"
        :now="now"
        :disks="disks"
      />
    </div>
    <p
      v-else-if="errors.nodes"
      class="period"
    >
      {{ errors.nodes }}
    </p>
    <div
      v-if="operator || admin"
      class="home-grid even"
    >
      <ActiveTasksPanel
        v-if="tasks"
        :tasks="tasks"
        :now="now"
      />
      <WorkspaceSpacePanel
        v-if="space"
        :items="space"
      />
    </div>
    <HomeFilms />
    <p class="period">
      {{ t('workspace.scopeHint') }} <span v-if="updatedAt">{{ t('workspace.refreshTime', { time: updatedAt }) }}</span>
    </p>
  </section>
</template>
<style scoped>
.page-header { display: flex; justify-content: space-between; align-items: center; }
.header-actions { display: flex; flex-shrink: 0; align-items: center; gap: 12px; }
.advice-link { display: inline-flex; align-items: center; gap: 6px; height: 32px; padding: 0 14px; border: 1px solid var(--el-color-primary); border-radius: var(--el-border-radius-base); color: var(--el-color-primary); font-size: 14px; text-decoration: none; }
.advice-link:hover { background: var(--el-color-primary-light-9); }
.eyebrow { font-size: 11px; letter-spacing: 1.8px; color: var(--el-color-primary); margin-bottom: 10px; font-weight: 600; }
.summary-grid { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 16px; margin: 24px 0 12px; }
.summary-grid span { color: var(--cm-muted); } .summary-grid strong { display: block; font-size: 30px; letter-spacing: -1px; margin: 12px 0; line-height: 1.3; overflow-wrap: anywhere; }
.summary-grid .alarm strong { color: var(--el-color-warning); }
.summary-grid small, .period { color: var(--cm-muted); font-size: 12px; }
.home-grid { display: grid; grid-template-columns: minmax(0, 1.7fr) minmax(0, 1fr); gap: 20px; margin-top: 20px; align-items: start; }
.home-grid.even { grid-template-columns: repeat(2, minmax(0, 1fr)); margin-top: 0; }
.home-grid > .cm-panel { margin-bottom: 0; } .home-grid + .home-grid, .home-grid + .cm-panel { margin-top: 20px; }
.home-grid > :only-child { grid-column: 1 / -1; }
/* 单列时也要写 minmax(0, 1fr)：裸 1fr 的最小宽度是内容宽度，宽表格会把整列和整页撑出横向滚动。 */
@media(max-width:1100px) { .summary-grid { grid-template-columns: repeat(2,minmax(0,1fr)); } .home-grid { grid-template-columns: minmax(0, 1fr); } }
@media(max-width:767px) {
  .page-header { gap: 12px; } .page-header h2 { overflow-wrap: anywhere; }
  .home-grid, .home-grid.even { grid-template-columns: minmax(0, 1fr); gap: 12px; } .home-grid { margin-top: 12px; } .home-grid + .home-grid, .home-grid + .cm-panel { margin-top: 12px; }
  .summary-grid { gap: 10px; margin: 16px 0 10px; } .summary-grid strong { font-size: 25px; margin: 8px 0; }
}
</style>
