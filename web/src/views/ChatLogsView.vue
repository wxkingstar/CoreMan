<script setup lang="ts">
import { errorMessage } from '@/utils/errors'
import ChatLogDetailDrawer from '@/components/chatLogs/ChatLogDetailDrawer.vue'
import FilterPanel from '@/components/FilterPanel.vue'
import LoadState from '@/components/LoadState.vue'
import { ArrowRight } from '@element-plus/icons-vue'
import { ElMessage } from 'element-plus'
import { computed, onMounted, ref, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import { chatLogs } from '@/api/admin'
import type { BotOut, ChatLogOut, ChatLogStats } from '@/api/types'
import { usePaged } from '@/composables/usePaged'
import { useCompactLayout } from '@/composables/useCompactLayout'
import { allBots } from '@/utils/allBots'
import { latencyOf, statusType, tokensOf, userOf } from '@/utils/chatLogs'
import { formatClock, formatDateTime } from '@/utils/format'

const { t } = useI18n()
// 手机宽度下操作列不固定：固定列会盖住其余列。
const compact = useCompactLayout()

// 与 coreman/core/db/models/logs.py 的 CHAT_LOG_STATUSES / CHAT_TYPES 一一对应。
const STATUSES = ['running', 'success', 'error', 'timeout', 'stopped', 'ask_user', 'failed'] as const
const CHAT_TYPES = ['single', 'group', 'cron'] as const

type ChatFilters = {
  bot_id: string | null
  user: string
  status: string
  chat_type: string
  keyword: string
  token_id: string
  since: string | null
  until: string | null
  /** 按关键词搜索时查全部时间：用户明确选的范围，和别的筛选项一样随地址栏保留。 */
  all_time: boolean
}

/** 空筛选项不进 query（同 AuditLogsView）：`?status=` 发过去没有意义。 */
function clean(q: Record<string, unknown>): Record<string, string | number | boolean> {
  return Object.fromEntries(
    Object.entries(q).filter(([, v]) => v !== '' && v !== null && v !== undefined),
  ) as Record<string, string | number | boolean>
}

// 按关键词搜索又没给时间范围时，接口只查最近若干天，并在应答里写明天数（keyword_window_days）。
// 页面显示的范围一律取自应答，不在前端另算一遍：界面说的必须就是接口实际查的。
const listWindowDays = ref<number | null>(null)
let listRequest = 0

const paged = usePaged<ChatLogOut, ChatFilters>(async (q) => {
  const request = ++listRequest
  let days: number | null = null
  try {
    const res = await chatLogs.list(clean(q))
    days = res.keyword_window_days ?? null
    return res
  } finally {
    // 只认最后一次请求的应答（同 usePaged 对列表的处理）；请求失败时没有结果可言，不留旧提示。
    if (request === listRequest) listWindowDays.value = days
  }
}, {
  bot_id: null,
  user: '',
  status: '',
  chat_type: '',
  keyword: '',
  token_id: '',
  since: null,
  until: null,
  all_time: false,
})

const botList = ref<BotOut[]>([])
const tab = ref<'logs' | 'stats'>('logs')
const stats = ref<ChatLogStats | null>(null)
const statsLoading = ref(false)
const detailDrawer = ref<InstanceType<typeof ChatLogDetailDrawer>>()

/** 当前页签看到的结果被限在最近多少天内；没被限制时是 null。列表与统计各发各的请求，各看各的应答。 */
const windowDays = computed(() => (tab.value === 'stats' ? stats.value?.keyword_window_days : listWindowDays.value) ?? null)
/** 用户选了「全部时间」而且这个选择用得上：给了起止时间就按起止时间，不带关键词本来就不限时间。 */
const searchingAllTime = computed(() => paged.filters.all_time && paged.filters.keyword !== '' && !paged.filters.since && !paged.filters.until)

// el-date-picker 的 v-model 是 Date[]，后端要 ISO 字符串，中间过一层。
const range = ref<[Date, Date] | null>(paged.filters.since && paged.filters.until ? [new Date(paged.filters.since), new Date(paged.filters.until)] : null)
watch(() => [paged.filters.since, paged.filters.until], ([since, until]) => {
  const next = since && until && Number.isFinite(Date.parse(since)) && Number.isFinite(Date.parse(until)) ? [new Date(since), new Date(until)] as [Date, Date] : null
  if (JSON.stringify(range.value) !== JSON.stringify(next)) range.value = next
})
watch(range, (v) => {
  paged.filters.since = v?.[0] ? v[0].toISOString() : null
  paged.filters.until = v?.[1] ? v[1].toISOString() : null
})

function fail(e: unknown) {
  ElMessage.error(errorMessage(e))
}


// el-table-column 会先拿 `{ row: {} }` 空跑一次 default 插槽来探测子列，插槽里直接 t() 动态键
// 会因此收到 undefined 并打印「Not found key」。列上的翻译一律过这两个守卫。
function statusLabel(status: string | undefined): string {
  return status ? t(`chatLogs.statuses.${status}`) : '—'
}

function chatTypeLabel(chatType: string | undefined): string {
  return chatType ? t(`chatLogs.chatTypes.${chatType}`) : '—'
}


let statsRequest = 0
async function loadStats(): Promise<void> {
  const request = ++statsRequest
  statsLoading.value = true
  try {
    const data = await chatLogs.stats(clean(paged.filters))
    if (request === statsRequest) stats.value = data
  } catch (e) {
    if (request === statsRequest) fail(e)
  } finally {
    if (request === statsRequest) statsLoading.value = false
  }
}

/** 统计只在「按机器人统计」页签被激活时才拉，切回列表不重复请求。 */
function onTabChange(name: string | number): void {
  if (name === 'stats') loadStats()
}

async function openDetail(id: number): Promise<void> {
  await detailDrawer.value?.open(id)
}

function onRowClick(row: ChatLogOut): void {
  openDetail(row.id)
}

// 手机上筛选区收起时，按钮上写明用了几个条件；起止时间算一个，查全部时间另有提示，不算。
const filtersOpen = ref(false)
const activeFilters = computed(() => {
  const { since, until, bot_id, user, status, chat_type, keyword, token_id } = paged.filters
  return [bot_id, user, status, chat_type, keyword, token_id, since || until].filter(Boolean).length
})

function search() {
  filtersOpen.value = false
  paged.page.value = 1
  paged.load()
  if (tab.value === 'stats') loadStats()
}

function setAllTime(value: boolean) {
  paged.filters.all_time = value
  search()
}

function resetFilters() {
  paged.reset()
  range.value = null
  paged.load()
  if (tab.value === 'stats') loadStats()
}

function onPageChange(p: number) {
  paged.page.value = p
  paged.load()
}

function onSizeChange(size: number) {
  paged.perPage.value = size
  paged.page.value = 1
  paged.load()
}

onMounted(async () => {
  paged.load()
  try {
    // 对话记录本身已按可见性过滤，下拉里列出用户能看到的全部机器人即可。
    botList.value = await allBots()
  } catch (e) {
    fail(e)
  }
})

defineExpose({ paged, openDetail })
</script>

<template>
  <div class="chat-logs-view">
    <div class="page-header cm-page-header">
      <h2>{{ t('chatLogs.title') }}</h2>
      <p class="cm-page-intro">
        {{ t('workspace.intro.chat-logs') }}
      </p>
    </div>

    <FilterPanel
      v-model:open="filtersOpen"
      :active="activeFilters"
    >
      <el-form
        :inline="true"
        @submit.prevent
      >
        <el-form-item
          :label="t('chatLogs.bot')"
          data-test="filter-bot"
        >
          <el-select
            v-model="paged.filters.bot_id"
            filterable
            clearable
            style="width: 200px"
          >
            <el-option
              v-for="b in botList"
              :key="b.id"
              :label="b.name"
              :value="b.id"
            />
          </el-select>
        </el-form-item>
        <el-form-item
          :label="t('chatLogs.status')"
          data-test="filter-status"
        >
          <el-select
            v-model="paged.filters.status"
            clearable
            style="width: 150px"
          >
            <el-option
              v-for="s in STATUSES"
              :key="s"
              :label="t(`chatLogs.statuses.${s}`)"
              :value="s"
            />
          </el-select>
        </el-form-item>
        <el-form-item
          :label="t('chatLogs.chatType')"
          data-test="filter-chat-type"
        >
          <el-select
            v-model="paged.filters.chat_type"
            clearable
            style="width: 150px"
          >
            <el-option
              v-for="c in CHAT_TYPES"
              :key="c"
              :label="t(`chatLogs.chatTypes.${c}`)"
              :value="c"
            />
          </el-select>
        </el-form-item>
        <el-form-item
          :label="t('chatLogs.user')"
          data-test="filter-user"
        >
          <el-input
            v-model="paged.filters.user"
            clearable
            style="width: 160px"
          />
        </el-form-item>
        <el-form-item
          :label="t('chatLogs.keyword')"
          data-test="filter-keyword"
        >
          <el-input
            v-model="paged.filters.keyword"
            clearable
            maxlength="200"
            style="width: 200px"
          />
        </el-form-item>
        <el-form-item
          :label="t('chatLogs.tokenId')"
          data-test="filter-token-id"
        >
          <el-input
            v-model.trim="paged.filters.token_id"
            clearable
            maxlength="256"
            :placeholder="t('chatLogs.tokenIdHint')"
            style="width: 220px"
          />
        </el-form-item>
        <el-form-item
          :label="t('chatLogs.timeRange')"
          data-test="filter-range"
        >
          <el-date-picker
            v-model="range"
            type="datetimerange"
            unlink-panels
            :start-placeholder="t('audit.since')"
            :end-placeholder="t('audit.until')"
          />
        </el-form-item>
        <el-form-item>
          <el-button
            type="primary"
            data-test="search"
            @click="search"
          >
            {{ t('common.search') }}
          </el-button>
          <el-button
            data-test="reset"
            @click="resetFilters"
          >
            {{ t('common.reset') }}
          </el-button>
        </el-form-item>
      </el-form>
    </FilterPanel>

    <el-alert
      v-if="windowDays !== null"
      class="keyword-window"
      type="info"
      :closable="false"
      show-icon
      data-test="keyword-window"
    >
      <template #title>
        {{ t('chatLogs.keywordWindow', { days: windowDays }) }}
        <el-button
          link
          type="primary"
          data-test="search-all-time"
          @click="setAllTime(true)"
        >
          {{ t('chatLogs.searchAllTime') }}
        </el-button>
      </template>
    </el-alert>
    <el-alert
      v-else-if="searchingAllTime"
      class="keyword-window"
      type="info"
      :closable="false"
      show-icon
      data-test="keyword-all-time"
    >
      <template #title>
        {{ t('chatLogs.keywordAllTime') }}
        <el-button
          link
          type="primary"
          data-test="search-default-window"
          @click="setAllTime(false)"
        >
          {{ t('chatLogs.searchDefaultWindow') }}
        </el-button>
      </template>
    </el-alert>

    <el-tabs
      v-model="tab"
      @tab-change="onTabChange"
    >
      <el-tab-pane
        :label="t('chatLogs.title')"
        name="logs"
      >
        <LoadState
          :error="paged.error.value"
          @retry="paged.load"
        />
        <el-table
          v-loading="paged.loading.value"
          :data="paged.items.value"
          class="cm-list log-list"
          row-key="id"
          @row-click="onRowClick"
        >
          <template
            v-if="listWindowDays !== null"
            #empty
          >
            <div
              class="keyword-window-empty"
              data-test="keyword-window-empty"
            >
              {{ t('chatLogs.keywordWindowEmpty', { days: listWindowDays }) }}
              <el-button
                link
                type="primary"
                data-test="search-all-time"
                @click="setAllTime(true)"
              >
                {{ t('chatLogs.searchAllTime') }}
              </el-button>
            </div>
          </template>
          <el-table-column
            class-name="cm-r3 cm-sub"
            :label="t('chatLogs.time')"
            width="180"
          >
            <template #default="{ row }: { row: ChatLogOut }">
              {{ compact ? formatClock(row.request_at) : formatDateTime(row.request_at) }}
            </template>
          </el-table-column>
          <el-table-column
            class-name="cm-r1 log-bot"
            :label="t('chatLogs.bot')"
            width="150"
          >
            <template #default="{ row }: { row: ChatLogOut }">
              {{ row.bot_name || row.bot_key }}
            </template>
          </el-table-column>
          <el-table-column
            class-name="cm-r1 cm-grow cm-sub"
            :label="t('chatLogs.user')"
            width="140"
          >
            <template #default="{ row }: { row: ChatLogOut }">
              {{ userOf(row) }}
            </template>
          </el-table-column>
          <el-table-column
            class-name="cm-r3 cm-sub cm-dot"
            :label="t('chatLogs.chatType')"
            width="100"
          >
            <template #default="{ row }: { row: ChatLogOut }">
              {{ chatTypeLabel(row.chat_type) }}
            </template>
          </el-table-column>
          <el-table-column
            class-name="cm-r2 log-message"
            :label="t('chatLogs.message')"
            min-width="220"
          >
            <template #default="{ row }: { row: ChatLogOut }">
              <span class="preview">{{ row.content_withheld ? t('chatLogs.contentWithheld') : row.content_locked ? t('chatLogs.contentLocked') : (row.message_preview ?? '—') }}</span>
            </template>
          </el-table-column>
          <el-table-column
            class-name="cm-r1 cm-end"
            :label="t('chatLogs.status')"
            width="110"
          >
            <template #default="{ row }: { row: ChatLogOut }">
              <el-tag
                :type="statusType(row.status)"
                disable-transitions
              >
                {{ statusLabel(row.status) }}
              </el-tag>
            </template>
          </el-table-column>
          <el-table-column
            class-name="cm-r3 cm-sub cm-dot"
            :label="t('chatLogs.latency')"
            width="110"
          >
            <template #default="{ row }: { row: ChatLogOut }">
              {{ compact && row.latency_ms !== null ? `${(row.latency_ms / 1000).toFixed(1)} s` : latencyOf(row.latency_ms) }}
            </template>
          </el-table-column>
          <el-table-column
            class-name="cm-r3 cm-grow cm-sub cm-dot log-tokens"
            :label="t('chatLogs.tokens')"
            width="120"
          >
            <template #default="{ row }: { row: ChatLogOut }">
              {{ tokensOf(row) }}{{ compact ? ' Token' : '' }}
            </template>
          </el-table-column>
          <el-table-column
            class-name="cm-r1 log-open"
            :label="t('common.actions')"
            width="100"
            :fixed="compact ? false : 'right'"
          >
            <template #default="{ row }: { row: ChatLogOut }">
              <el-button
                link
                type="primary"
                :data-test="'row-' + row.id"
                :aria-label="t('chatLogs.detail')"
                @click.stop="openDetail(row.id)"
              >
                <el-icon v-if="compact">
                  <ArrowRight />
                </el-icon>
                <template v-else>
                  {{ t('chatLogs.detail') }}
                </template>
              </el-button>
            </template>
          </el-table-column>
        </el-table>

        <el-pagination
          :total="paged.total.value"
          :current-page="paged.page.value"
          :page-size="paged.perPage.value"
          :page-sizes="[20, 50, 100, 200]"
          layout="total, prev, pager, next, sizes"
          @current-change="onPageChange"
          @size-change="onSizeChange"
        />
      </el-tab-pane>

      <el-tab-pane
        :label="t('chatLogs.stats')"
        name="stats"
        data-test="tab-stats"
      >
        <div v-loading="statsLoading">
          <el-descriptions
            v-if="stats"
            :column="2"
            border
          >
            <el-descriptions-item :label="t('chatLogs.total')">
              {{ stats.total }}
            </el-descriptions-item>
            <el-descriptions-item :label="t('chatLogs.avgLatency')">
              {{ latencyOf(stats.avg_latency_ms) }}
            </el-descriptions-item>
            <el-descriptions-item :label="t('chatLogs.byStatus')">
              <el-tag
                v-for="(count, s) in stats.by_status"
                :key="s"
                :type="statusType(String(s))"
                class="chip"
                disable-transitions
              >
                {{ t(`chatLogs.statuses.${s}`) }} {{ count }}
              </el-tag>
            </el-descriptions-item>
            <el-descriptions-item :label="t('chatLogs.tokens')">
              {{ stats.tokens.input }} / {{ stats.tokens.output }}
              （cache {{ stats.tokens.cache_read }} / {{ stats.tokens.cache_creation }}）
            </el-descriptions-item>
          </el-descriptions>

          <h4>{{ t('chatLogs.byBot') }}</h4>
          <el-table :data="stats?.by_bot ?? []">
            <el-table-column
              min-width="140"
              :label="t('chatLogs.bot')"
            >
              <template #default="{ row }">
                {{ row.bot_name || row.bot_key }}
              </template>
            </el-table-column>
            <el-table-column
              prop="total"
              :label="t('chatLogs.total')"
              width="120"
            />
            <el-table-column
              prop="success"
              :label="t('chatLogs.statuses.success')"
              width="120"
            />
            <el-table-column
              prop="error"
              :label="t('chatLogs.statuses.error')"
              width="120"
            />
            <el-table-column
              :label="t('chatLogs.avgLatency')"
              width="140"
            >
              <template #default="{ row }: { row: ChatLogStats['by_bot'][number] }">
                {{ latencyOf(row.avg_latency_ms) }}
              </template>
            </el-table-column>
          </el-table>
        </div>
      </el-tab-pane>
    </el-tabs>

    <ChatLogDetailDrawer ref="detailDrawer" />
  </div>
</template>

<style scoped>
.preview { display: inline-block; max-width: 100%; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.chip { margin-right: 6px; }
.keyword-window { margin-bottom: 12px; }
/* el-table 的空状态文字行高 60px，是给一行短字用的；这里是一句话加一个按钮。 */
.keyword-window-empty { padding: 16px 0; line-height: 1.6; }
/* 手机：员工、用户、状态一行；消息最多两行；时间、耗时等一行小字。筛选按钮放到标题右侧。 */
@media (max-width: 767px) {
  .chat-logs-view { position: relative; }
  .cm-page-intro { display: none; }
  .chat-logs-view :deep(.filter-toggle) { position: absolute; top: -6px; right: 0; }
  .chat-logs-view :deep(.filter-bar) { margin: 0; }
  .log-list :deep(.log-bot) { font-weight: 600; }
  .log-list :deep(.el-table__body .el-table__row > td.log-message) { flex: 0 0 100%; }
  .log-list :deep(.log-open .el-button) { --cm-field-height: 24px; min-width: 0; padding: 0; color: var(--cm-muted); }
  .log-list .preview { display: -webkit-box; -webkit-box-orient: vertical; -webkit-line-clamp: 2; white-space: normal; overflow-wrap: anywhere; vertical-align: top; }
}
</style>
