<script setup lang="ts">
import { errorMessage } from '@/utils/errors'
import FilterPanel from '@/components/FilterPanel.vue'
import LoadState from '@/components/LoadState.vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { computed, onMounted, ref } from 'vue'
import { useI18n } from 'vue-i18n'
import { useRouter } from 'vue-router'
import { bots, catalog, relays } from '@/api/admin'
import type { BotActiveTaskOut, BotOut, CatalogOut, Platform, RelayOut, SwitchRelayOut } from '@/api/types'
import { usePaged } from '@/composables/usePaged'
import { useCompactLayout } from '@/composables/useCompactLayout'
import QuotaBar from '@/components/QuotaBar.vue'
import RuntimeDeviceIcon from '@/components/RuntimeDeviceIcon.vue'
import { formatDateTime } from '@/utils/format'
import { BACKENDS, providerIcon, providerLabel } from '@/utils/models'
import { quotaWindows } from '@/utils/runtimeTelemetry'
import { useAuthStore } from '@/stores/auth'
import BotForm from '@/views/BotForm.vue'
import SwitchRelayDialog from '@/views/SwitchRelayDialog.vue'

const botFormRef = ref<InstanceType<typeof BotForm>>()
async function closeForm(done: () => void) { if (!botFormRef.value || await botFormRef.value.confirmDiscard()) done() }
const { t, te } = useI18n()
// 手机宽度下操作列不固定：固定列会盖住其余列。
const compact = useCompactLayout()
const auth = useAuthStore()
const router = useRouter()

const PLATFORMS: Platform[] = ['wecom', 'feishu']
const SCOPES = ['mine', 'team', 'all'] as const
type Scope = (typeof SCOPES)[number]

type BotFilters = {
  scope: Scope
  keyword: string
  platform: Platform | null
  enabled: boolean | null
  runtime_node_id: string | null
  provider: string | null
  model: string | null
}

const paged = usePaged<BotOut, BotFilters>((q) => bots.list(q), {
  scope: 'mine',
  keyword: '',
  platform: null,
  enabled: null,
  runtime_node_id: null,
  provider: null,
  model: null,
})

const relayList = ref<RelayOut[]>([])
const catalogRows = ref<CatalogOut[]>([])
const dialogVisible = ref(false)
const dialogMode = ref<'create' | 'edit'>('create')
const editingBot = ref<BotOut | null>(null)
const switchingBot = ref<BotOut | null>(null)

// member 必须先有团队才能建机器人（后端 can_create_bot 同款判定）。
const canCreate = computed(() => auth.user?.role !== 'member' || !!auth.user?.team_id)
const hasTeam = computed(() => !!auth.user?.team_id)
const visibleScopes = computed(() => SCOPES.filter((s) => s !== 'team' || hasTeam.value))
// 筛选只列有 AI 员工在用的模型，名称与列表里显示的一致；并上本页的，刚改过模型不用刷新也能选到。
const usedModels = ref<string[]>([])
const modelOptions = computed(() => [...new Set([...usedModels.value, ...paged.items.value.map((b) => b.model)])]
  .map((model) => ({ model, label: modelLabel(model) }))
  .sort((a, b) => a.label.localeCompare(b.label)))

// 同一台机器上每种底座各有一个运行时实例，筛选机器时按节点去重。
const machineOptions = computed(() => [...new Map(relayList.value.filter((r) => r.runtime_node_id).map((r) => [r.runtime_node_id!, r.runtime_name ?? r.name]))].map(([id, name]) => ({ id, name })))
const selectedMachine = computed(() => machineOptions.value.find((m) => m.id === paged.filters.runtime_node_id))

const relayById = computed(() => new Map(relayList.value.map((r) => [r.id, r])))
const catalogByModel = computed(() => new Map(catalogRows.value.map((r) => [r.model, r])))

/** 目录里有展示名就用展示名（如 Claude Opus 5.6），原始模型 ID 放到悬停提示。 */
function modelLabel(model: string): string {
  return catalogByModel.value.get(model)?.display_name || model
}

/** 运行时健康：节点心跳断了按离线算；运行时不在可见列表里时返回 null，不画状态点。 */
function relayHealth(row: BotOut): string | null {
  const relay = row.relay_server_id ? relayById.value.get(row.relay_server_id) : undefined
  if (!relay) return null
  return relay.runtime_online === false ? 'down' : relay.health_status
}

// 运行时下方总是画 7 天额度；5 小时额度只在用到 90% 及以上、且窗口还没重置时才画。
const QUOTA_ALERT_PCT = 90
function quotaBars(row: BotOut) {
  const relay = row.relay_server_id ? relayById.value.get(row.relay_server_id) : undefined
  if (!relay) return []
  const now = Date.now()
  return quotaWindows(relay, relay.model_provider, now).filter((w) =>
    w.pct !== null && !['not_applicable', 'unsupported'].includes(w.state)
    && (w.label === '7d' || (w.pct >= QUOTA_ALERT_PCT && !!w.resetsAt && Date.parse(w.resetsAt) > now)))
}

// 列表打开时取一次，不轮询；时长按服务端给的开始时间算。
function activeDuration(since: string | null): string {
  if (!since) return t('bots.activeJustNow')
  const minutes = Math.floor((Date.now() - new Date(since).getTime()) / 60000)
  if (minutes < 1) return t('bots.activeJustNow')
  if (minutes < 60) return t('bots.activeMinutes', { n: minutes })
  return t('bots.activeHours', { h: Math.floor(minutes / 60), m: minutes % 60 })
}

// 点「N 个进行中」打开弹框，看每条的开始时间、已运行多久、谁触发的。
const activeBot = ref<BotOut | null>(null)
const activeRows = ref<BotActiveTaskOut[]>([])
const activeLoading = ref(false)
let activeRequest = 0
async function openActive(row: BotOut): Promise<void> {
  const request = ++activeRequest
  activeBot.value = row
  activeRows.value = []
  activeLoading.value = true
  try {
    const data = await bots.activeTasks(row.id)
    if (request === activeRequest) activeRows.value = data
  } catch (e) {
    if (request === activeRequest) fail(e)
  } finally {
    if (request === activeRequest) activeLoading.value = false
  }
}
function kindLabel(kind: string): string {
  const key = `bots.activeDialog.kinds.${kind}`
  return te(key) ? t(key) : kind
}

function fail(e: unknown): void {
  ElMessage.error(errorMessage(e))
}

// 手机上筛选区收起时，按钮上写明用了几个条件；归属范围在上面单独可见，不算。
const filtersOpen = ref(false)
const activeFilters = computed(() => Object.entries(paged.filters).filter(([k, v]) => k !== 'scope' && v !== null && v !== '').length)

function search(): void {
  filtersOpen.value = false
  paged.page.value = 1
  paged.load()
}

function resetFilters(): void {
  paged.reset()
  paged.load()
}

function onPageChange(p: number): void {
  paged.page.value = p
  paged.load()
}

function onSizeChange(size: number): void {
  paged.perPage.value = size
  paged.page.value = 1
  paged.load()
}

function openDetail(row: BotOut): void {
  router.push({ name: 'bot-detail', params: { id: row.id } })
}

/** 就地弹切换对话框，切完留在列表，不跳详情页。 */
function openSwitchRelay(row: BotOut): void {
  switchingBot.value = row
}

async function onSwitched(result: SwitchRelayOut): Promise<void> {
  // 后端可能自动降档/换模型（目标 relay 不支持原模型），把结果说出来。
  if (result.old_model !== result.new_model) {
    ElMessage.info(`${t('bots.switch.model')}: ${result.old_model} → ${result.new_model}`)
  }
  await paged.load()
}

const toggling = ref(new Set<string>())
/** 停用后它收不到消息也不再回复，到点的定时任务还会被一并停用，必须先确认；重新启用不需要。 */
async function toggle(row: BotOut): Promise<void> {
  // 后端每收到一次就翻转一次：上一次没回来之前不再发。
  if (toggling.value.has(row.id)) return
  toggling.value.add(row.id)
  try {
    await switchEnabled(row)
  } finally {
    toggling.value.delete(row.id)
  }
}

async function switchEnabled(row: BotOut): Promise<void> {
  if (row.enabled) {
    try {
      await ElMessageBox.confirm(t('bots.disableConfirm', { name: row.name }), t('bots.disableTitle'), {
        type: 'warning',
        confirmButtonText: t('common.confirm'),
        cancelButtonText: t('common.cancel'),
      })
    } catch {
      return
    }
  }
  try {
    Object.assign(row, await bots.toggle(row.id))
  } catch (e) {
    fail(e)
    // 开关是受控的（:model-value=row.enabled），失败后重新拉一次让它回到后端的真值。
    await paged.load()
  }
}

async function remove(row: BotOut): Promise<void> {
  try {
    await ElMessageBox.confirm(t('bots.deleteConfirm', { name: row.name }), t('common.delete'), {
      type: 'warning',
      confirmButtonText: t('common.confirm'),
      cancelButtonText: t('common.cancel'),
    })
  } catch {
    return
  }
  try {
    await bots.remove(row.id)
    ElMessage.success(t('common.deleted'))
    await paged.load()
  } catch (e) {
    fail(e)
  }
}

let editRequest = 0
function openCreate(): void {
  editRequest += 1
  dialogMode.value = 'create'
  editingBot.value = null
  dialogVisible.value = true
}

async function openEdit(row: BotOut): Promise<void> {
  const request = ++editRequest
  // 列表用 include_sensitive=False，提示词/凭证/环境变量都不在里面，编辑前先取完整对象。
  try {
    const bot = await bots.get(row.id)
    if (request !== editRequest) return
    editingBot.value = bot
    dialogMode.value = 'edit'
    dialogVisible.value = true
  } catch (e) {
    if (request === editRequest) fail(e)
  }
}

async function onSaved(): Promise<void> {
  dialogVisible.value = false
  await paged.load()
}

onMounted(async () => {
  await paged.load()
  try {
    const [relayPage, rows, models] = await Promise.all([relays.list({ is_active: true, per_page: 200 }), catalog.list(), bots.usedModels()])
    relayList.value = relayPage.items
    catalogRows.value = rows
    usedModels.value = models
  } catch (e) {
    fail(e)
  }
})
</script>

<template>
  <div class="bots-view">
    <div class="page-header cm-page-header">
      <h2>{{ t('bots.title') }}</h2>
      <p class="cm-page-intro">
        {{ t('workspace.intro.bots') }}
      </p>
      <div class="header-actions">
        <el-button
          data-test="go-statistics"
          @click="router.push({ name: 'statistics' })"
        >
          {{ t('menu.statistics') }}
        </el-button>
        <el-button
          data-test="go-runtimes"
          @click="router.push({ name: 'relays' })"
        >
          {{ t('menu.relays') }}
        </el-button>
        <el-tooltip
          :disabled="canCreate"
          :content="t('bots.needTeam')"
          placement="top"
        >
          <span>
            <el-button
              type="primary"
              :disabled="!canCreate"
              data-test="create-bot"
              @click="openCreate"
            >
              {{ t('bots.create') }}
            </el-button>
          </span>
        </el-tooltip>
      </div>
    </div>

    <FilterPanel
      v-model:open="filtersOpen"
      :active="activeFilters"
    >
      <template #beside>
        <el-radio-group
          v-model="paged.filters.scope"
          @change="search"
        >
          <el-radio-button
            v-for="s in visibleScopes"
            :key="s"
            :data-test="'scope-' + s"
            :value="s"
          >
            {{ t(`bots.scope.${s}`) }}
          </el-radio-button>
        </el-radio-group>
      </template>
      <el-form
        :inline="true"
        @submit.prevent
      >
        <el-form-item :label="t('bots.keyword')">
          <el-input
            v-model="paged.filters.keyword"
            clearable
            style="width: 180px"
            @keyup.enter="search"
          />
        </el-form-item>
        <el-form-item :label="t('bots.platform')">
          <el-select
            v-model="paged.filters.platform"
            clearable
            :placeholder="t('bots.platform')"
            style="width: 120px"
          >
            <el-option
              v-for="p in PLATFORMS"
              :key="p"
              :label="t(`platforms.${p}`)"
              :value="p"
            />
          </el-select>
        </el-form-item>
        <el-form-item :label="t('bots.status')">
          <el-select
            v-model="paged.filters.enabled"
            clearable
            :placeholder="t('bots.status')"
            style="width: 120px"
          >
            <el-option
              :label="t('common.enabled')"
              :value="true"
            />
            <el-option
              :label="t('common.disabled')"
              :value="false"
            />
          </el-select>
        </el-form-item>
        <el-form-item :label="t('bots.machine')">
          <el-select
            v-model="paged.filters.runtime_node_id"
            clearable
            filterable
            :placeholder="t('bots.machine')"
            style="width: 200px"
            data-test="filter-machine"
          >
            <template
              v-if="selectedMachine"
              #prefix
            >
              <RuntimeDeviceIcon :name="selectedMachine.name" />
            </template>
            <el-option
              v-for="m in machineOptions"
              :key="m.id"
              :label="m.name"
              :value="m.id"
            >
              <span class="filter-option">
                <RuntimeDeviceIcon :name="m.name" />{{ m.name }}
              </span>
            </el-option>
          </el-select>
        </el-form-item>
        <el-form-item :label="t('bots.provider')">
          <el-select
            v-model="paged.filters.provider"
            clearable
            :placeholder="t('bots.provider')"
            style="width: 170px"
            data-test="filter-provider"
          >
            <template
              v-if="paged.filters.provider"
              #prefix
            >
              <img
                class="provider-icon"
                :class="'provider-' + paged.filters.provider"
                :src="providerIcon(paged.filters.provider)"
                alt=""
                width="16"
                height="16"
              >
            </template>
            <el-option
              v-for="p in BACKENDS"
              :key="p"
              :label="providerLabel(p)"
              :value="p"
            >
              <span class="filter-option">
                <img
                  class="provider-icon"
                  :class="'provider-' + p"
                  :src="providerIcon(p)"
                  alt=""
                  width="16"
                  height="16"
                >{{ providerLabel(p) }}
              </span>
            </el-option>
          </el-select>
        </el-form-item>
        <el-form-item :label="t('bots.model')">
          <el-select
            v-model="paged.filters.model"
            clearable
            filterable
            :placeholder="t('bots.model')"
            style="width: 220px"
            data-test="filter-model"
          >
            <el-option
              v-for="m in modelOptions"
              :key="m.model"
              :label="m.label"
              :value="m.model"
              :title="m.model"
            />
          </el-select>
        </el-form-item>
        <el-form-item>
          <el-button
            type="primary"
            @click="search"
          >
            {{ t('common.search') }}
          </el-button>
          <el-button @click="resetFilters">
            {{ t('common.reset') }}
          </el-button>
        </el-form-item>
      </el-form>
    </FilterPanel>

    <LoadState
      :error="paged.error.value"
      @retry="paged.load"
    />
    <el-table
      v-loading="paged.loading.value"
      :data="paged.items.value"
      class="cm-list bot-list"
    >
      <el-table-column
        min-width="200"
        class-name="cm-r1 cm-grow bot-name"
        :label="t('bots.name')"
      >
        <template #default="{ row }: { row: BotOut }">
          <el-button
            link
            type="primary"
            :data-test="'row-' + row.id"
            :title="t('bots.detail.view')"
            @click="openDetail(row)"
          >
            {{ row.name }}
          </el-button>
          <div class="muted">
            {{ row.bot_key }}
          </div>
        </template>
      </el-table-column>
      <el-table-column
        min-width="230"
        class-name="cm-r2 cm-grow bot-relay"
        :label="t('bots.relay')"
      >
        <template #default="{ row }: { row: BotOut }">
          <div class="cell-line">
            <RuntimeDeviceIcon
              v-if="row.relay_name"
              :name="row.relay_name"
            />
            <span>{{ row.relay_name ?? '—' }}</span>
            <el-tooltip
              v-if="relayHealth(row)"
              :content="t('relays.health.' + relayHealth(row))"
              placement="top"
            >
              <span
                class="health-dot"
                :class="'health-' + relayHealth(row)"
                :data-test="'health-' + row.id"
              />
            </el-tooltip>
          </div>
          <QuotaBar
            v-for="w in quotaBars(row)"
            :key="w.label"
            :data-test="'quota-' + w.label + '-' + row.id"
            :pct="w.pct"
            :resets-at="w.resetsAt"
            :label="w.label"
            inline
          />
          <!-- pending / failed 的员工任务不会被认领，列表里也要看得出来。 -->
          <el-tag
            v-if="['pending', 'failed'].includes(row.workspace_state)"
            data-test="workspace-blocked"
            size="small"
            type="danger"
          >
            {{ t('bots.workspaceBlocked') }}
          </el-tag>
        </template>
      </el-table-column>
      <el-table-column
        min-width="170"
        class-name="cm-r2 cm-grow bot-model"
        :label="t('bots.model')"
      >
        <template #default="{ row }: { row: BotOut }">
          <div :title="row.model">
            {{ modelLabel(row.model) }}
          </div>
          <span
            class="backend-badge"
            :class="'backend-' + row.backend"
            :data-test="'backend-' + row.id"
          >
            <img
              :src="providerIcon(row.backend)"
              alt=""
              width="14"
              height="14"
            >
            {{ providerLabel(row.backend) }}
          </span>
        </template>
      </el-table-column>
      <el-table-column
        min-width="140"
        class-name="cm-r3 cm-sub"
        :label="t('bots.team')"
      >
        <template #default="{ row }: { row: BotOut }">
          {{ row.team_name ?? '—' }}
        </template>
      </el-table-column>
      <el-table-column
        min-width="140"
        class-name="cm-r3 cm-sub cm-dot"
        :label="t('bots.creator')"
      >
        <template #default="{ row }: { row: BotOut }">
          {{ row.created_by_name ?? '—' }}
        </template>
      </el-table-column>
      <el-table-column
        min-width="150"
        class-name="cm-r1 bot-active"
        :label="t('bots.activeTasks')"
      >
        <template #default="{ row }: { row: BotOut }">
          <template v-if="row.active_tasks">
            <button
              type="button"
              class="active-btn"
              :data-test="'active-' + row.id"
              @click="openActive(row)"
            >
              <el-tag
                size="small"
                type="success"
              >
                {{ t('bots.activeCount', { n: row.active_tasks.count }) }}
              </el-tag>
            </button>
            <div class="muted">
              {{ t('bots.activeLatest', { d: activeDuration(row.active_tasks.latest_started_at) }) }}
            </div>
          </template>
          <span
            v-else
            class="muted"
          >{{ t('bots.activeIdle') }}</span>
        </template>
      </el-table-column>
      <el-table-column
        class-name="cm-r1"
        :label="t('bots.status')"
        width="90"
      >
        <template #default="{ row }: { row: BotOut }">
          <el-switch
            :data-test="'toggle-' + row.id"
            :model-value="row.enabled"
            :disabled="!row.permissions.can_toggle || toggling.has(row.id)"
            @change="toggle(row)"
          />
        </template>
      </el-table-column>
      <el-table-column
        class-name="cm-r3 cm-end bot-actions"
        :label="t('common.actions')"
        width="240"
        :fixed="compact ? false : 'right'"
      >
        <template #default="{ row }: { row: BotOut }">
          <el-button
            v-if="row.permissions.can_edit"
            size="small"
            :data-test="'edit-' + row.id"
            @click="openEdit(row)"
          >
            {{ t('bots.edit') }}
          </el-button>
          <el-button
            v-if="row.permissions.can_switch_relay"
            size="small"
            :data-test="'switch-' + row.id"
            @click="openSwitchRelay(row)"
          >
            {{ t('bots.switchRelay') }}
          </el-button>
          <el-button
            v-if="row.permissions.can_delete"
            size="small"
            type="danger"
            :data-test="'delete-' + row.id"
            @click="remove(row)"
          >
            {{ t('bots.delete') }}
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

    <el-dialog
      v-model="dialogVisible"
      :close-on-click-modal="false"
      class="employee-dialog"
      :before-close="closeForm"
      :title="dialogMode === 'edit' ? t('bots.edit') : t('bots.create')"
      width="760px"
      destroy-on-close
    >
      <!-- 只在对话框开着时才实例化：BotForm 挂载时会去拉 settings/teams/relays/catalog。 -->
      <BotForm
        v-if="dialogVisible"
        ref="botFormRef"
        :mode="dialogMode"
        :bot="editingBot ?? undefined"
        @saved="onSaved"
        @cancel="dialogVisible = false"
      />
    </el-dialog>

    <el-dialog
      :model-value="!!activeBot"
      :title="t('bots.activeDialog.title', { name: activeBot?.name ?? '' })"
      width="720px"
      align-center
      @update:model-value="!$event && (activeBot = null)"
    >
      <el-table
        v-loading="activeLoading"
        :data="activeRows"
        data-test="active-tasks-table"
      >
        <el-table-column
          :label="t('bots.activeDialog.started')"
          min-width="160"
        >
          <template #default="{ row }: { row: BotActiveTaskOut }">
            {{ formatDateTime(row.started_at) }}
          </template>
        </el-table-column>
        <el-table-column
          :label="t('bots.activeDialog.elapsed')"
          min-width="110"
        >
          <template #default="{ row }: { row: BotActiveTaskOut }">
            {{ activeDuration(row.started_at) }}
          </template>
        </el-table-column>
        <el-table-column
          :label="t('bots.activeDialog.who')"
          min-width="110"
        >
          <template #default="{ row }: { row: BotActiveTaskOut }">
            {{ row.triggered_by ?? t('bots.activeDialog.unknown') }}
          </template>
        </el-table-column>
        <el-table-column
          :label="t('bots.activeDialog.kind')"
          min-width="100"
        >
          <template #default="{ row }: { row: BotActiveTaskOut }">
            {{ kindLabel(row.kind) }}
          </template>
        </el-table-column>
        <el-table-column
          :label="t('bots.activeDialog.chat')"
          min-width="80"
        >
          <template #default="{ row }: { row: BotActiveTaskOut }">
            {{ row.chat_type ? t('bots.activeDialog.' + row.chat_type) : t('bots.activeDialog.unknown') }}
          </template>
        </el-table-column>
      </el-table>
    </el-dialog>

    <SwitchRelayDialog
      v-if="switchingBot"
      :bot="switchingBot"
      :visible="!!switchingBot"
      @update:visible="!$event && (switchingBot = null)"
      @switched="onSwitched"
    />
  </div>
</template>

<style scoped>
.header-actions { display: flex; flex-wrap: wrap; gap: 10px; }
.header-actions .el-button + .el-button { margin-left: 0; }
/* 窄屏放不下时按钮单独占一行，不挤标题。 */
@media (max-width: 640px) {
  .page-header.cm-page-header > .header-actions { grid-column: 1 / -1; grid-row: 3; justify-self: start; }
}
.muted { color: var(--el-text-color-secondary); font-size: 12px; }
.active-btn { padding: 0; border: 0; background: none; cursor: pointer; }
.cell-line { display: flex; align-items: center; gap: 6px; }
.filter-option { display: inline-flex; align-items: center; gap: 8px; }
:global(html.dark .provider-icon.provider-codex), :global(html.dark .provider-icon.provider-opencode) { filter: invert(1); }
.health-dot { flex: none; width: 7px; height: 7px; border-radius: 50%; background: var(--el-color-info-light-5); }
.health-healthy { background: var(--el-color-success); }
.health-down { background: var(--el-color-danger); }
.health-auth_fail, .health-timeout { background: var(--el-color-warning); }
.backend-badge {
  display: inline-flex; align-items: center; gap: 4px; margin-top: 2px; padding: 1px 6px;
  border-radius: 4px; font-size: 12px; line-height: 18px; white-space: nowrap;
  background: var(--el-fill-color-light); color: var(--el-text-color-regular);
}
.backend-claude { background: rgb(217 119 87 / 12%); color: #b5573a; }
/* 各类型取自己 logo 的主色：Antigravity 蓝、OpenAI 绿、OpenCode 黑底白字（图标反色）。 */
.backend-antigravity { background: rgb(63 125 246 / 12%); color: #2a62d0; }
.backend-codex { background: rgb(16 163 127 / 12%); color: #0b7a5f; }
.backend-opencode { background: #27272a; color: #fafafa; }
.backend-opencode img { filter: invert(1); }
:global(html.dark .backend-antigravity) { color: #7ea6ff; }
:global(html.dark .backend-codex) { color: #3fcf9f; }
:global(html.dark .backend-codex img) { filter: invert(1); }
:global(html.dark .backend-opencode) { background: #e4e4e7; color: #18181b; }
:global(html.dark .backend-opencode img) { filter: none; }
/* 手机：名称、任务、开关一行；运行时与模型左右并排；团队、创建者与操作一行。 */
@media (max-width: 767px) {
  .cm-page-intro { display: none; }
  .bot-list :deep(.bot-name .el-button) { --cm-field-height: 24px; padding: 0; font-size: 15px; font-weight: 600; }
  .bot-list :deep(.bot-name .muted) { display: none; }
  .bot-list :deep(.bot-active) { white-space: nowrap; }
  .bot-list :deep(.bot-active .active-btn + .muted) { display: none; }
  .bot-list :deep(.el-table__body .el-table__row > td.cm-r2) { align-self: flex-start; font-size: 13px; }
  .bot-list :deep(.el-table__body .el-table__row > td.bot-relay) { flex-grow: 1.35; }
  .bot-list :deep(.cell-line) { gap: 5px; }
  .bot-list :deep(.cm-r2 .cell-line > span:not(.health-dot)), .bot-list :deep(.bot-model .cell > div) { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .bot-list :deep(.quota-reset) { display: none; }
  .bot-list :deep(.bot-actions .el-button) { --cm-field-height: 26px; margin: 0; padding: 0 7px; border: 0; background: none; color: var(--el-color-primary); font-size: 13px; }
  .bot-list :deep(.bot-actions .el-button:last-child) { margin-right: -7px; }
  .bot-list :deep(.bot-actions .el-button--danger) { color: var(--el-color-danger); }
}
</style>
