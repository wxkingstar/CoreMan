<script setup lang="ts">
import LoadState from '@/components/LoadState.vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { computed, onMounted, reactive, ref } from 'vue'
import { useI18n } from 'vue-i18n'
import { knowledge, type KnowledgeChat, type KnowledgeItem, type KnowledgeOverview, type KnowledgePageRow, type KnowledgeRun, type ReaderMode, type ReviewMode } from '@/api/knowledge'
import { errorMessage } from '@/utils/errors'
import { formatDateTime } from '@/utils/format'
import { usePagedList } from '@/utils/pagedList'
import KnowledgeHistory from '@/views/KnowledgeHistory.vue'
import KnowledgeFeedbackTab from '@/views/KnowledgeFeedbackTab.vue'
import KnowledgePageDrawer from '@/views/KnowledgePageDrawer.vue'
import KnowledgePlatform from '@/views/KnowledgePlatform.vue'
import KnowledgeTodoTab from '@/views/KnowledgeTodoTab.vue'

const { t, te } = useI18n()
const SOURCES = ['rules', 'catalog', 'roster', 'task', 'cron', 'usage', 'group']
const KINDS = ['system', 'role', 'bot', 'decision', 'process', 'term']
const STATUSES = ['pending', 'compiled', 'dropped', 'purged', 'retracted']
const TOPICS = ['company', 'systems', 'roles', 'bots', 'decisions', 'playbooks', 'other']
const VISIBILITIES = ['visible', 'held', 'hidden', 'released']
const REVIEWS: ReviewMode[] = ['daily', 'weekly', 'off']
const READERS: ReaderMode[] = ['off', 'selected', 'all']
const CHAT_FILTERS = ['scanning', 'skipped', 'manual']
const RUN_TAGS: Record<string, 'success' | 'warning' | 'danger' | 'info' | 'primary'> = { ok: 'success', needs_review: 'warning', failed: 'danger', skipped: 'info', running: 'primary' }

const tab = ref('pages')
const overview = ref<KnowledgeOverview | null>(null)
const loading = ref(true), error = ref(''), saving = ref(false)
const form = reactive({ bot_key: '', enabled: false, hour: 2, timezone: '', quota_7d: 70, quota_5h: 80, review: 'daily' as ReviewMode, sensitive_keywords: [] as string[], readers: 'off' as ReaderMode, reader_bots: [] as string[], reader_topics: [] as string[], members_can_browse: false })

const pageFilters = reactive({ topic: '', visibility: '', q: '', edition: '' as '' | 'shadow' })
const openPath = ref('')
const chatFilters = reactive({ state: '' })
const itemFilters = reactive({ source_kind: '', kind: '', status: '', q: '' })
const pages = usePagedList<KnowledgePageRow>(knowledge.pages, pageFilters)
const runs = usePagedList<KnowledgeRun>(knowledge.runs, {})
const chats = usePagedList<KnowledgeChat>(knowledge.chats, chatFilters)
const items = usePagedList<KnowledgeItem>(knowledge.items, itemFilters)
const loaded = new Set<string>(['settings', 'pages'])

function fill(data: KnowledgeOverview) {
  overview.value = data
  Object.assign(form, {
    bot_key: data.bot_key ?? '', enabled: data.enabled, hour: data.schedule.hour, timezone: data.schedule.timezone,
    quota_7d: data.quota.seven_day, quota_5h: data.quota.five_hour, review: data.review, sensitive_keywords: [...data.sensitive_keywords],
    readers: data.readers.mode, reader_bots: [...data.readers.bot_keys], reader_topics: [...data.readers.topics], members_can_browse: data.readers.members_can_browse,
  })
}

async function load() {
  loading.value = true
  error.value = ''
  try { fill(await knowledge.overview()) } catch (e) { error.value = errorMessage(e) } finally { loading.value = false }
}

async function refresh() {
  await load()
  if (tab.value === 'pages') await pages.load()
  if (tab.value === 'runs') await runs.load()
  if (tab.value === 'chats') await chats.load()
  if (tab.value === 'items') await items.load()
}

function onTab(name: string | number) {
  const key = String(name)
  if (loaded.has(key)) return
  loaded.add(key)
  if (key === 'runs') void runs.load()
  if (key === 'chats') void chats.load()
  if (key === 'items') void items.load()
}

async function save() {
  saving.value = true
  try {
    // 没选承接员工时不带这一项：只改别的设置也该能保存。
    const { bot_key, ...rest } = form
    fill(await knowledge.save(bot_key ? { bot_key, ...rest } : rest))
    ElMessage.success(t('knowledge.settings.saved'))
  } catch (e) { ElMessage.error(errorMessage(e)) } finally { saving.value = false }
}

const counts = computed(() => {
  const found = overview.value?.items ?? {}
  return t('knowledge.status.counts', { n: found.compiled ?? 0, count: found.pending ?? 0, value: found.dropped ?? 0, total: found.purged ?? 0 })
})
const lastRun = computed(() => {
  const last = overview.value?.last_run
  if (!last?.at) return t('knowledge.status.never')
  return t('knowledge.status.lastRun', { time: formatDateTime(last.at), detail: last.error || label('runs.statuses', last.status ?? '') })
})

/** 后端给的枚举值换成文案；没有对应文案的原样显示（新加的值不至于显示成键名）。 */
function label(group: string, value: string): string {
  const key = `knowledge.${group}.${value}`
  return te(key) ? t(key) : value
}
function chatName(row: KnowledgeChat): string { return row.name || t('knowledge.chats.unnamed') }
function ids(values: number[] | undefined): string { return (values ?? []).map(value => `K-${value}`).join('、') }
function hasDetail(row: KnowledgeRun): boolean {
  const d = row.detail ?? {}
  return !!(row.summary || d.hits?.length || d.purge_left?.length || d.lost?.length || d.lint?.length || Object.keys(d.notes ?? {}).length)
}
function droppedReason(row: KnowledgeItem): string {
  return row.dropped_reason === 'not_compiled' ? t('knowledge.items.notCompiled') : row.dropped_reason ?? ''
}

async function toggleChat(row: KnowledgeChat) {
  const blocking = row.state !== 'manual'
  const name = chatName(row)
  try {
    await ElMessageBox.confirm(
      t(blocking ? 'knowledge.chats.excludeBody' : 'knowledge.chats.includeBody'),
      t(blocking ? 'knowledge.chats.excludeTitle' : 'knowledge.chats.includeTitle', { name }),
      { type: 'warning', confirmButtonText: t(blocking ? 'knowledge.chats.exclude' : 'knowledge.chats.include'), cancelButtonText: t('common.cancel') },
    )
  } catch { return }
  try {
    if (blocking) {
      const result = await knowledge.exclude(row.platform, row.chat_id)
      ElMessage.success(t('knowledge.chats.excluded', { n: result.purged_items }))
    } else {
      await knowledge.include(row.platform, row.chat_id)
      ElMessage.success(t('knowledge.chats.included'))
    }
    await Promise.all([chats.load(), load()])
  } catch (e) { ElMessage.error(errorMessage(e)) }
}

async function removeItem(row: KnowledgeItem) {
  try {
    await ElMessageBox.confirm(t('knowledge.items.removeBody'), t('knowledge.items.removeTitle', { name: `K-${row.id}` }), {
      type: 'warning', confirmButtonText: t('knowledge.items.remove'), cancelButtonText: t('common.cancel'),
    })
  } catch { return }
  try {
    const result = await knowledge.purge([row.id])
    ElMessage.success(t(result.purged_items ? 'knowledge.items.removed' : 'knowledge.items.removedNone'))
    await Promise.all([items.load(), load()])
  } catch (e) { ElMessage.error(errorMessage(e)) }
}

/** 从「待处理」跳到扣下的页。 */
function showHeld() {
  Object.assign(pageFilters, { topic: '', visibility: 'held', q: '', edition: '' })
  tab.value = 'pages'
  void pages.first()
}

function resetItems() {
  Object.assign(itemFilters, { source_kind: '', kind: '', status: '', q: '' })
  void items.first()
}

onMounted(() => { void load(); void pages.load() })
</script>

<template>
  <div class="knowledge-view">
    <div class="page-header cm-page-header">
      <h2>{{ t('knowledge.title') }}</h2>
      <p class="cm-page-intro">
        {{ t('knowledge.intro') }}
      </p>
    </div>

    <LoadState
      :loading="loading && !overview"
      :error="error"
      @retry="load"
    />
    <template v-if="overview">
      <div class="status">
        <el-alert
          v-if="overview.bot_problem"
          :title="overview.bot_problem"
          type="warning"
          :closable="false"
          show-icon
          data-test="bot-problem"
        />
        <el-alert
          v-else-if="!overview.enabled"
          :title="t('knowledge.status.off')"
          type="info"
          :closable="false"
          show-icon
        />
        <el-alert
          v-if="overview.purge_pending"
          :title="t('knowledge.status.purgePending')"
          type="info"
          :closable="false"
          show-icon
          data-test="purge-pending"
        />
        <el-alert
          v-if="overview.cold_start"
          :title="t('knowledge.status.coldStart')"
          type="info"
          :closable="false"
          show-icon
        />
        <p
          class="summary"
          data-test="summary"
        >
          {{ counts }}<br>{{ lastRun }}
          <el-button
            link
            type="primary"
            data-test="refresh"
            @click="refresh"
          >
            {{ t('knowledge.refresh') }}
          </el-button>
        </p>
      </div>

      <el-tabs
        v-model="tab"
        @tab-change="onTab"
      >
        <el-tab-pane
          :label="t('knowledge.tabs.pages')"
          name="pages"
        >
          <p class="hint">
            {{ t(overview.platform.source === 'platform' ? 'knowledge.pages.hintPlatform' : 'knowledge.pages.hint') }}
          </p>
          <el-form
            :inline="true"
            @submit.prevent="pages.first"
          >
            <el-form-item :label="t('knowledge.pages.topic')">
              <el-select
                v-model="pageFilters.topic"
                clearable
                style="width: 150px"
                @change="pages.first"
              >
                <el-option
                  v-for="value in TOPICS"
                  :key="value"
                  :label="t(`knowledge.pages.topics.${value}`)"
                  :value="value"
                />
              </el-select>
            </el-form-item>
            <el-form-item :label="t('knowledge.pages.visibility')">
              <el-select
                v-model="pageFilters.visibility"
                clearable
                style="width: 150px"
                @change="pages.first"
              >
                <el-option
                  v-for="value in VISIBILITIES"
                  :key="value"
                  :label="t(`knowledge.pages.visibilities.${value}`)"
                  :value="value"
                />
              </el-select>
            </el-form-item>
            <el-form-item
              v-if="overview.platform.source === 'workspace' && overview.platform.shadow"
              :label="t('knowledge.platform.shadowCopy')"
            >
              <el-switch
                v-model="pageFilters.edition"
                active-value="shadow"
                inactive-value=""
                data-test="page-edition"
                @change="pages.first"
              />
            </el-form-item>
            <el-form-item :label="t('knowledge.items.search')">
              <el-input
                v-model="pageFilters.q"
                clearable
                :placeholder="t('knowledge.pages.searchHint')"
                style="width: 240px"
                data-test="page-search"
              />
            </el-form-item>
            <el-form-item>
              <el-button
                type="primary"
                data-test="page-query"
                @click="pages.first"
              >
                {{ t('knowledge.items.query') }}
              </el-button>
            </el-form-item>
          </el-form>
          <LoadState
            :error="pages.error.value"
            @retry="pages.load"
          />
          <el-table
            v-loading="pages.loading.value"
            :data="pages.items.value"
            :empty-text="t('knowledge.pages.empty')"
            row-key="id"
          >
            <el-table-column
              :label="t('knowledge.pages.name')"
              min-width="420"
            >
              <template #default="{ row }: { row: KnowledgePageRow }">
                <el-button
                  link
                  type="primary"
                  :data-test="`page-open-${row.id}`"
                  @click="openPath = row.path"
                >
                  {{ row.title }}
                </el-button>
                <p class="hint">
                  {{ row.summary }}
                </p>
                <ul
                  v-if="row.snippets.length"
                  class="snippets"
                >
                  <li
                    v-for="(text, index) in row.snippets"
                    :key="index"
                  >
                    {{ text }}
                  </li>
                </ul>
              </template>
            </el-table-column>
            <el-table-column
              :label="t('knowledge.pages.topic')"
              width="120"
            >
              <template #default="{ row }: { row: KnowledgePageRow }">
                {{ label('pages.topics', row.topic) }}
              </template>
            </el-table-column>
            <el-table-column
              :label="t('knowledge.pages.visibility')"
              width="200"
            >
              <template #default="{ row }: { row: KnowledgePageRow }">
                <el-tag
                  v-if="row.visibility !== 'visible'"
                  size="small"
                  :type="row.visibility === 'held' ? 'warning' : 'info'"
                >
                  {{ label('pages.visibilities', row.visibility) }}
                </el-tag>
                <p
                  v-if="row.mentions.length"
                  class="hint"
                >
                  {{ t('knowledge.pages.mentions', { detail: row.mentions.join('、') }) }}
                </p>
              </template>
            </el-table-column>
            <el-table-column
              :label="t('knowledge.pages.statements')"
              width="220"
            >
              <template #default="{ row }: { row: KnowledgePageRow }">
                {{ t('knowledge.pages.counts', { n: row.counts.current, count: row.counts.unconfirmed, value: row.counts.superseded }) }}
              </template>
            </el-table-column>
            <el-table-column
              :label="t('knowledge.pages.updated')"
              width="180"
            >
              <template #default="{ row }: { row: KnowledgePageRow }">
                {{ formatDateTime(row.updated_at) }}
              </template>
            </el-table-column>
          </el-table>
          <el-pagination
            :total="pages.total.value"
            :current-page="pages.page.value"
            :page-size="pages.perPage.value"
            :page-sizes="[20, 50, 100]"
            layout="total, prev, pager, next, sizes"
            @current-change="pages.turn"
            @size-change="pages.resize"
          />
        </el-tab-pane>

        <el-tab-pane
          :label="t('knowledge.tabs.settings')"
          name="settings"
        >
          <el-form
            label-position="top"
            class="settings"
            @submit.prevent
          >
            <el-form-item :label="t('knowledge.settings.bot')">
              <el-select
                v-model="form.bot_key"
                data-test="bot"
                style="width: 280px"
              >
                <el-option
                  v-for="bot in overview.candidates"
                  :key="bot.bot_key"
                  :label="bot.name"
                  :value="bot.bot_key"
                />
              </el-select>
              <p class="hint">
                {{ overview.candidates.length ? t('knowledge.settings.botHint') : t('knowledge.settings.noCandidates') }}
              </p>
            </el-form-item>
            <el-form-item :label="t('knowledge.settings.enabled')">
              <el-switch
                v-model="form.enabled"
                data-test="enabled"
              />
            </el-form-item>
            <div class="row">
              <el-form-item :label="t('knowledge.settings.hour')">
                <el-input-number
                  v-model="form.hour"
                  :min="0"
                  :max="23"
                  :precision="0"
                />
              </el-form-item>
              <el-form-item :label="t('knowledge.settings.timezone')">
                <el-input
                  v-model="form.timezone"
                  style="width: 220px"
                />
              </el-form-item>
            </div>
            <div class="row">
              <el-form-item :label="t('knowledge.settings.quota7d')">
                <el-input-number
                  v-model="form.quota_7d"
                  :min="1"
                  :max="100"
                  :precision="0"
                />
              </el-form-item>
              <el-form-item :label="t('knowledge.settings.quota5h')">
                <el-input-number
                  v-model="form.quota_5h"
                  :min="1"
                  :max="100"
                  :precision="0"
                />
              </el-form-item>
            </div>
            <p class="hint">
              {{ t('knowledge.settings.quotaHint') }}
            </p>
            <el-form-item :label="t('knowledge.settings.review')">
              <el-radio-group v-model="form.review">
                <el-radio
                  v-for="mode in REVIEWS"
                  :key="mode"
                  :value="mode"
                >
                  {{ t(`knowledge.settings.reviewModes.${mode}`) }}
                </el-radio>
              </el-radio-group>
              <p class="hint">
                {{ t('knowledge.settings.reviewHint') }}
              </p>
            </el-form-item>
            <el-form-item :label="t('knowledge.settings.keywords')">
              <el-select
                v-model="form.sensitive_keywords"
                multiple
                filterable
                allow-create
                default-first-option
                :reserve-keyword="false"
                style="width: 100%"
              />
              <p class="hint">
                {{ t('knowledge.settings.keywordsHint') }}
              </p>
            </el-form-item>
            <h4>{{ t('knowledge.readers.title') }}</h4>
            <p class="hint">
              {{ t('knowledge.readers.hint') }}
            </p>
            <el-form-item :label="t('knowledge.readers.mode')">
              <el-radio-group
                v-model="form.readers"
                data-test="readers"
              >
                <el-radio
                  v-for="mode in READERS"
                  :key="mode"
                  :value="mode"
                >
                  {{ t(`knowledge.readers.modes.${mode}`) }}
                </el-radio>
              </el-radio-group>
            </el-form-item>
            <el-form-item
              v-if="form.readers === 'selected'"
              :label="t('knowledge.readers.bots')"
            >
              <el-select
                v-model="form.reader_bots"
                multiple
                filterable
                data-test="reader-bots"
                style="width: 100%"
              >
                <el-option
                  v-for="bot in overview.reader_candidates"
                  :key="bot.bot_key"
                  :label="bot.name"
                  :value="bot.bot_key"
                />
              </el-select>
            </el-form-item>
            <el-form-item
              v-if="form.readers !== 'off'"
              :label="t('knowledge.readers.topics')"
            >
              <el-select
                v-model="form.reader_topics"
                multiple
                clearable
                :placeholder="t('knowledge.readers.allTopics')"
                style="width: 100%"
              >
                <el-option
                  v-for="value in TOPICS"
                  :key="value"
                  :label="t(`knowledge.pages.topics.${value}`)"
                  :value="value"
                />
              </el-select>
            </el-form-item>
            <el-form-item :label="t('knowledge.readers.members')">
              <el-switch
                v-model="form.members_can_browse"
                data-test="members-can-browse"
              />
              <p class="hint">
                {{ t('knowledge.readers.membersHint') }}
              </p>
            </el-form-item>
            <el-button
              type="primary"
              :loading="saving"
              data-test="save"
              @click="save"
            >
              {{ t('knowledge.settings.save') }}
            </el-button>
          </el-form>
          <h4>{{ t('knowledge.platform.title') }}</h4>
          <KnowledgePlatform
            :platform="overview.platform"
            @changed="refresh"
          />
        </el-tab-pane>

        <el-tab-pane
          :label="t('knowledge.tabs.todo')"
          name="todo"
          lazy
        >
          <KnowledgeTodoTab
            @open="openPath = $event"
            @feedback="tab = 'feedback'"
            @held="showHeld"
          />
        </el-tab-pane>

        <el-tab-pane
          v-if="overview.platform.source === 'platform'"
          :label="t('knowledge.tabs.history')"
          name="history"
          lazy
        >
          <KnowledgeHistory @changed="refresh" />
        </el-tab-pane>

        <el-tab-pane
          :label="t('knowledge.tabs.runs')"
          name="runs"
        >
          <LoadState
            :error="runs.error.value"
            @retry="runs.load"
          />
          <el-table
            v-loading="runs.loading.value"
            :data="runs.items.value"
            row-key="id"
          >
            <el-table-column
              type="expand"
              width="48"
            >
              <template #default="{ row }: { row: KnowledgeRun }">
                <div
                  class="detail"
                  :data-test="`run-detail-${row.id}`"
                >
                  <template v-if="row.summary">
                    <h4>{{ t('knowledge.runs.summary') }}</h4>
                    <pre>{{ row.summary }}</pre>
                  </template>
                  <template v-if="row.detail.hits?.length">
                    <h4>{{ t('knowledge.runs.hits') }}</h4>
                    <ul>
                      <li
                        v-for="(hit, index) in row.detail.hits"
                        :key="index"
                      >
                        {{ t('knowledge.runs.hitLine', { name: hit.path, n: hit.line, detail: hit.rule }) }}
                      </li>
                    </ul>
                  </template>
                  <template v-if="row.detail.purge_left?.length">
                    <h4>{{ t('knowledge.runs.purgeLeft') }}</h4>
                    <p>{{ ids(row.detail.purge_left) }}</p>
                  </template>
                  <template v-if="row.detail.lost?.length">
                    <h4>{{ t('knowledge.runs.lost') }}</h4>
                    <p>{{ ids(row.detail.lost) }}</p>
                  </template>
                  <template v-if="row.detail.lint?.length">
                    <h4>{{ t('knowledge.runs.lint') }}</h4>
                    <ul>
                      <li
                        v-for="(problem, index) in row.detail.lint"
                        :key="index"
                      >
                        {{ label('runs.lintKinds', problem.kind) }}：{{ problem.path }}（{{ problem.detail }}）
                      </li>
                    </ul>
                  </template>
                  <template v-if="Object.keys(row.detail.notes ?? {}).length">
                    <h4>{{ t('knowledge.runs.notes') }}</h4>
                    <ul>
                      <li
                        v-for="(count, name) in row.detail.notes"
                        :key="name"
                      >
                        {{ label('runs.noteKinds', String(name)) }}：{{ count }}
                      </li>
                    </ul>
                  </template>
                  <p
                    v-if="!hasDetail(row)"
                    class="hint"
                  >
                    {{ t('knowledge.runs.nothing') }}
                  </p>
                </div>
              </template>
            </el-table-column>
            <el-table-column
              :label="t('knowledge.runs.time')"
              width="180"
            >
              <template #default="{ row }: { row: KnowledgeRun }">
                {{ formatDateTime(row.started_at) }}
              </template>
            </el-table-column>
            <el-table-column
              :label="t('knowledge.runs.mode')"
              width="110"
            >
              <template #default="{ row }: { row: KnowledgeRun }">
                {{ label('runs.modes', row.mode) }}
              </template>
            </el-table-column>
            <el-table-column
              :label="t('knowledge.runs.status')"
              width="110"
            >
              <template #default="{ row }: { row: KnowledgeRun }">
                <el-tag
                  :type="RUN_TAGS[row.status] ?? 'info'"
                  :data-test="`run-status-${row.id}`"
                >
                  {{ label('runs.statuses', row.status) }}
                </el-tag>
              </template>
            </el-table-column>
            <el-table-column
              :label="t('knowledge.runs.backend')"
              width="200"
            >
              <template #default="{ row }: { row: KnowledgeRun }">
                {{ row.model || row.provider || '—' }}
              </template>
            </el-table-column>
            <el-table-column
              :label="t('knowledge.runs.batches')"
              width="80"
              prop="batches"
            />
            <el-table-column
              :label="t('knowledge.runs.counts')"
              width="180"
            >
              <template #default="{ row }: { row: KnowledgeRun }">
                {{ row.extracted }} / {{ row.dropped }} / {{ row.compiled }}
              </template>
            </el-table-column>
            <el-table-column
              :label="t('knowledge.runs.note')"
              min-width="200"
            >
              <template #default="{ row }: { row: KnowledgeRun }">
                {{ row.error ?? '' }}
              </template>
            </el-table-column>
          </el-table>
          <el-pagination
            :total="runs.total.value"
            :current-page="runs.page.value"
            :page-size="runs.perPage.value"
            :page-sizes="[20, 50, 100]"
            layout="total, prev, pager, next, sizes"
            @current-change="runs.turn"
            @size-change="runs.resize"
          />
        </el-tab-pane>

        <el-tab-pane
          :label="t('knowledge.tabs.chats')"
          name="chats"
        >
          <p class="hint">
            {{ t('knowledge.chats.hint') }}
          </p>
          <el-form
            :inline="true"
            @submit.prevent
          >
            <el-form-item :label="t('knowledge.chats.filter')">
              <el-select
                v-model="chatFilters.state"
                clearable
                :placeholder="t('knowledge.chats.all')"
                style="width: 160px"
                @change="chats.first"
              >
                <el-option
                  v-for="value in CHAT_FILTERS"
                  :key="value"
                  :label="t(`knowledge.chats.filters.${value}`)"
                  :value="value"
                />
              </el-select>
            </el-form-item>
          </el-form>
          <LoadState
            :error="chats.error.value"
            @retry="chats.load"
          />
          <el-table
            v-loading="chats.loading.value"
            :data="chats.items.value"
            :row-key="(row: KnowledgeChat) => row.platform + row.chat_id"
          >
            <el-table-column
              :label="t('knowledge.chats.name')"
              min-width="180"
            >
              <template #default="{ row }: { row: KnowledgeChat }">
                {{ chatName(row) }}
              </template>
            </el-table-column>
            <el-table-column
              :label="t('knowledge.chats.id')"
              min-width="220"
            >
              <template #default="{ row }: { row: KnowledgeChat }">
                <code>{{ row.chat_id }}</code>
              </template>
            </el-table-column>
            <el-table-column
              :label="t('knowledge.chats.state')"
              min-width="200"
            >
              <template #default="{ row }: { row: KnowledgeChat }">
                <span :data-test="`chat-state-${row.chat_id}`">{{ label('chats.states', row.state) }}</span>
                <span
                  v-if="row.scan_from && row.state === 'scanning'"
                  class="hint"
                > · {{ t('knowledge.chats.scanFrom', { time: row.scan_from }) }}</span>
              </template>
            </el-table-column>
            <el-table-column
              :label="t('knowledge.chats.checked')"
              width="180"
            >
              <template #default="{ row }: { row: KnowledgeChat }">
                {{ row.checked_at ? formatDateTime(row.checked_at) : '—' }}
              </template>
            </el-table-column>
            <el-table-column
              width="140"
              align="right"
            >
              <template #default="{ row }: { row: KnowledgeChat }">
                <el-button
                  link
                  :type="row.state === 'manual' ? 'primary' : 'danger'"
                  :data-test="`chat-toggle-${row.chat_id}`"
                  @click="toggleChat(row)"
                >
                  {{ t(row.state === 'manual' ? 'knowledge.chats.include' : 'knowledge.chats.exclude') }}
                </el-button>
              </template>
            </el-table-column>
          </el-table>
          <el-pagination
            :total="chats.total.value"
            :current-page="chats.page.value"
            :page-size="chats.perPage.value"
            :page-sizes="[20, 50, 100]"
            layout="total, prev, pager, next, sizes"
            @current-change="chats.turn"
            @size-change="chats.resize"
          />
        </el-tab-pane>

        <el-tab-pane
          :label="t('knowledge.tabs.items')"
          name="items"
        >
          <p class="hint">
            {{ t('knowledge.items.hint') }}
          </p>
          <el-form
            :inline="true"
            @submit.prevent="items.first"
          >
            <el-form-item :label="t('knowledge.items.source')">
              <el-select
                v-model="itemFilters.source_kind"
                clearable
                style="width: 150px"
              >
                <el-option
                  v-for="value in SOURCES"
                  :key="value"
                  :label="t(`knowledge.items.sources.${value}`)"
                  :value="value"
                />
              </el-select>
            </el-form-item>
            <el-form-item :label="t('knowledge.items.kind')">
              <el-select
                v-model="itemFilters.kind"
                clearable
                style="width: 130px"
              >
                <el-option
                  v-for="value in KINDS"
                  :key="value"
                  :label="t(`knowledge.items.kinds.${value}`)"
                  :value="value"
                />
              </el-select>
            </el-form-item>
            <el-form-item :label="t('knowledge.items.status')">
              <el-select
                v-model="itemFilters.status"
                clearable
                style="width: 130px"
              >
                <el-option
                  v-for="value in STATUSES"
                  :key="value"
                  :label="t(`knowledge.items.statuses.${value}`)"
                  :value="value"
                />
              </el-select>
            </el-form-item>
            <el-form-item :label="t('knowledge.items.search')">
              <el-input
                v-model="itemFilters.q"
                clearable
                :placeholder="t('knowledge.items.searchHint')"
                style="width: 220px"
                data-test="item-search"
              />
            </el-form-item>
            <el-form-item>
              <el-button
                type="primary"
                data-test="item-query"
                @click="items.first"
              >
                {{ t('knowledge.items.query') }}
              </el-button>
              <el-button @click="resetItems">
                {{ t('knowledge.items.reset') }}
              </el-button>
            </el-form-item>
          </el-form>
          <LoadState
            :error="items.error.value"
            @retry="items.load"
          />
          <el-table
            v-loading="items.loading.value"
            :data="items.items.value"
            row-key="id"
          >
            <el-table-column
              :label="t('knowledge.items.id')"
              width="90"
            >
              <template #default="{ row }: { row: KnowledgeItem }">
                K-{{ row.id }}
              </template>
            </el-table-column>
            <el-table-column
              :label="t('knowledge.items.kind')"
              width="100"
            >
              <template #default="{ row }: { row: KnowledgeItem }">
                {{ label('items.kinds', row.kind) }}
              </template>
            </el-table-column>
            <el-table-column
              :label="t('knowledge.items.topic')"
              prop="topic"
              min-width="130"
            />
            <el-table-column
              :label="t('knowledge.items.text')"
              min-width="320"
            >
              <template #default="{ row }: { row: KnowledgeItem }">
                {{ row.text }}
                <el-tag
                  v-if="row.confidence === 'inferred'"
                  size="small"
                  type="info"
                >
                  {{ t('knowledge.items.inferred') }}
                </el-tag>
                <span
                  v-if="row.status === 'dropped' && row.dropped_reason"
                  class="hint"
                >{{ t('knowledge.items.dropped', { detail: droppedReason(row) }) }}</span>
              </template>
            </el-table-column>
            <el-table-column
              :label="t('knowledge.items.source')"
              min-width="200"
            >
              <template #default="{ row }: { row: KnowledgeItem }">
                {{ label('items.sources', row.source_kind) }}<br><code class="hint">{{ row.source_ref }}</code>
              </template>
            </el-table-column>
            <el-table-column
              :label="t('knowledge.items.date')"
              width="110"
            >
              <template #default="{ row }: { row: KnowledgeItem }">
                {{ row.occurred_on ?? '—' }}
              </template>
            </el-table-column>
            <el-table-column
              :label="t('knowledge.items.status')"
              width="100"
            >
              <template #default="{ row }: { row: KnowledgeItem }">
                <span :data-test="`item-status-${row.id}`">{{ label('items.statuses', row.status) }}</span>
              </template>
            </el-table-column>
            <el-table-column
              width="80"
              align="right"
            >
              <template #default="{ row }: { row: KnowledgeItem }">
                <el-button
                  v-if="row.status !== 'purged'"
                  link
                  type="danger"
                  :data-test="`item-remove-${row.id}`"
                  @click="removeItem(row)"
                >
                  {{ t('knowledge.items.remove') }}
                </el-button>
              </template>
            </el-table-column>
          </el-table>
          <el-pagination
            :total="items.total.value"
            :current-page="items.page.value"
            :page-size="items.perPage.value"
            :page-sizes="[20, 50, 100]"
            layout="total, prev, pager, next, sizes"
            @current-change="items.turn"
            @size-change="items.resize"
          />
        </el-tab-pane>

        <el-tab-pane
          :label="t('knowledge.tabs.feedback')"
          name="feedback"
          lazy
        >
          <KnowledgeFeedbackTab @open="openPath = $event" />
        </el-tab-pane>
      </el-tabs>
      <KnowledgePageDrawer
        v-model="openPath"
        :edition="pageFilters.edition || 'live'"
        @changed="pages.load"
      />
    </template>
  </div>
</template>

<style scoped>
.status { display: grid; gap: 8px; margin-bottom: 12px; }
.summary { margin: 4px 0 0; color: var(--el-text-color-regular); line-height: 1.8; }
.settings { max-width: 720px; }
.row { display: flex; flex-wrap: wrap; gap: 24px; }
.hint { margin: 4px 0 0; color: var(--el-text-color-secondary); font-size: 12px; line-height: 1.6; }
.snippets { margin: 4px 0 0; padding-left: 18px; font-size: 12px; line-height: 1.6; }
.detail { padding: 4px 16px 12px; }
.detail h4 { margin: 12px 0 4px; font-size: 13px; }
.detail pre { margin: 0; white-space: pre-wrap; word-break: break-word; font-size: 12px; background: var(--el-fill-color-light); padding: 8px 12px; border-radius: 4px; }
.detail ul { margin: 0; padding-left: 20px; }
code { font-size: 12px; word-break: break-all; }
.el-pagination { margin-top: 12px; }
</style>
