<script setup lang="ts">
import { useDeliveryStatus } from '@/components/cron/useDeliveryStatus'
import { errorMessage } from '@/utils/errors'
import LoadState from '@/components/LoadState.vue'
import CronEditorDialog from '@/components/cron/CronEditorDialog.vue'
import CronHistoryDrawer from '@/components/cron/CronHistoryDrawer.vue'
import CronNotificationTestDialog from '@/components/cron/CronNotificationTestDialog.vue'
import { useListQuery } from '@/composables/useListQuery'
import { useCompactLayout } from '@/composables/useCompactLayout'
import { ElMessage, ElMessageBox } from 'element-plus'
import { onMounted, ref } from 'vue'
import { useI18n } from 'vue-i18n'
import { bots } from '@/api/admin'
import { cron, type CronOut } from '@/api/cron'
import type { BotOut } from '@/api/types'
import { formatDateTime } from '@/utils/format'

const { t } = useI18n()
// 手机宽度下操作列不固定：固定列会盖住其余列。
const compact = useCompactLayout()
const deliveryStatus = useDeliveryStatus()
const rows = ref<CronOut[]>([]), total = ref(0), page = ref(1), filter = ref('')
const botOptions = ref<BotOut[]>([])
const loading = ref(false), saving = ref(false)
const notificationTesting = ref(false)
const editor = ref<InstanceType<typeof CronEditorDialog>>()
const testDialog = ref<InstanceType<typeof CronNotificationTestDialog>>()
const historyDrawer = ref<InstanceType<typeof CronHistoryDrawer>>()
async function sendTest(row: CronOut) {
  if (notificationTesting.value) return
  notificationTesting.value = true
  try {
    const result = await cron.testNotification(row)
    await testDialog.value?.show(row, result.errors)
  } catch (e) { fail(e) } finally { notificationTesting.value = false }
}
function fail(e: unknown) { ElMessage.error(errorMessage(e)) }
const listLoading = ref(false), listError = ref('')
let generation = 0
const { persist: persistQuery } = useListQuery({ page, bot_id: filter }, () => { void load() })
async function load() {
  const request = ++generation
  persistQuery(); listLoading.value = true; listError.value = ''

  loading.value = true
  try { const data = await cron.list(page.value, filter.value || undefined); if (request !== generation) return; rows.value = data.items; total.value = data.total }
  catch (e) { if (request !== generation) return; listError.value = errorMessage(e); fail(e) } finally { if (request === generation) { listLoading.value = false; loading.value = false } }
}
let searches = 0
async function searchBots(keyword = '') {
  const request = ++searches
  try { const data = await bots.list({ scope: 'mine', keyword, per_page: 100 }); if (request === searches) botOptions.value = data.items }
  catch (e) { if (request === searches) fail(e) }
}
onMounted(() => { void load(); void searchBots() })
function open(row?: CronOut) { void editor.value?.open(row) }
async function run(row: CronOut) {
  saving.value = true
  try { if (row.schedule_kind === 'once') await ElMessageBox.confirm(t('cronOnce.runWarning')); await cron.run(row); ElMessage.success(t('cron.queued')); await load() }
  catch (e) { if (e !== 'cancel' && e !== 'close') fail(e) } finally { saving.value = false }
}
/** 取消会中断已经开始的这次执行，这次也不再发送结果，必须先确认。 */
async function cancelRun(row: CronOut) {
  try { await ElMessageBox.confirm(t('cron.cancelRunConfirm', { name: row.name }), t('cron.cancelRun'), { type: 'warning' }); await cron.cancel(row); ElMessage.success(t('cron.cancelRunDone', { name: row.name })); await load() }
  catch (e) { if (e !== 'cancel' && e !== 'close') fail(e) }
}
/** 停用只是之后到点不再执行，已经开始的那次照常跑完，不需要确认；提示里带任务名，点错行能马上看出来。 */
async function disable(row: CronOut) {
  try { await cron.disable(row); ElMessage.success(t('cron.disabledDone', { name: row.name })); await load() } catch (e) { fail(e) }
}
async function remove(row: CronOut) {
  try { await ElMessageBox.confirm(t('cron.deleteConfirm', { name: row.name }), t('common.delete'), { type: 'warning' }); await cron.remove(row); await load() }
  catch (e) { if (e !== 'cancel' && e !== 'close') fail(e) }
}
function showHistory(row: CronOut) { historyDrawer.value?.open(row) }
</script>

<template>
  <section class="cron-page">
    <div class="toolbar cm-page-header">
      <h2>{{ t('menu.cron') }}</h2>
      <p class="cm-page-intro">
        {{ t('workspace.intro.cron') }}
      </p><el-button
        type="primary"
        data-test="create-cron"
        @click="open()"
      >
        {{ t('common.create') }}
      </el-button>
    </div>
    <p class="hint">
      {{ t('cron.identityHint') }}
    </p>
    <div class="toolbar">
      <el-select
        v-model="filter"
        clearable
        filterable
        remote
        :remote-method="searchBots"
        :placeholder="t('cron.bot')"
        @change="page = 1; load()"
      >
        <el-option
          v-for="bot in botOptions"
          :key="bot.id"
          :label="bot.name"
          :value="bot.id"
        />
      </el-select>
      <el-button @click="load">
        {{ t('common.refresh') }}
      </el-button>
    </div>
    <LoadState
      :loading="listLoading"
      :error="listError"
      @retry="load"
    />
    <el-table
      v-loading="loading"
      :data="rows"
      row-key="id"
      empty-text="—"
    >
      <el-table-column
        :label="t('cron.name')"
        min-width="150"
      >
        <template #default="{ row }">
          {{ row.name }}
          <el-tooltip
            v-if="row.personal"
            :content="t('cron.personalHint')"
            placement="top"
          >
            <el-tag
              size="small"
              type="info"
              class="personal-tag"
              tabindex="0"
              :data-test="`personal-${row.id}`"
            >
              {{ t('cron.personal') }}
            </el-tag>
          </el-tooltip>
        </template>
      </el-table-column>
      <el-table-column
        :label="t('cron.schedule')"
        min-width="180"
      >
        <template #default="{ row }">
          <span v-if="row.schedule_kind === 'once'">{{ t('cronOnce.once') }} · {{ new Date(row.run_at).toLocaleString(undefined, { timeZone: row.timezone }) }}</span><code v-else>{{ row.cron_expression }}</code><div class="hint">
            {{ row.timezone }}
          </div>
        </template>
      </el-table-column>
      <el-table-column
        :label="t('cron.next')"
        min-width="170"
      >
        <template #default="{ row }">
          {{ row.enabled ? formatDateTime(row.next_run_at) : t('common.disabled') }}
        </template>
      </el-table-column>
      <el-table-column
        :label="t('cron.lastStatus')"
        min-width="110"
      >
        <template #default="{ row }">
          {{ row.force_run_at ? t('cron.queued') : row.last_status ? t(`cron.status.${row.last_status}`) : '—' }}
        </template>
      </el-table-column>
      <el-table-column
        :label="t('cron.deliveryStatus')"
        min-width="150"
      >
        <template #default="{ row }">
          {{ deliveryStatus(row.delivery_status || 'unknown') }}
        </template>
      </el-table-column>
      <el-table-column
        :label="t('common.actions')"
        min-width="350"
        :fixed="compact ? false : 'right'"
      >
        <template #default="{ row }">
          <el-button
            v-if="!row.personal"
            link
            :data-test="`history-${row.id}`"
            @click="showHistory(row)"
          >
            {{ t('cron.history') }}
          </el-button>
          <el-button
            v-if="!row.personal"
            link
            :disabled="!row.enabled || (row.schedule_kind === 'once' && !!row.consumed_at) || !!row.running_task_id || !!row.force_run_at || saving"
            :data-test="`run-${row.id}`"
            @click="run(row)"
          >
            {{ t('cron.run') }}
          </el-button>
          <el-button
            v-if="row.can_edit && !row.personal"
            link
            :disabled="notificationTesting"
            :data-test="`test-notification-${row.id}`"
            @click="sendTest(row)"
          >
            {{ t('notification.test') }}
          </el-button>
          <el-button
            v-if="row.can_edit && !row.personal"
            link
            :disabled="!!row.force_run_at"
            :data-test="`edit-${row.id}`"
            @click="open(row)"
          >
            {{ t('common.edit') }}
          </el-button>
          <el-button
            v-if="!row.personal && (row.running_task_id || row.force_run_at)"
            link
            type="warning"
            @click="cancelRun(row)"
          >
            {{ t('cron.cancelRun') }}
          </el-button>
          <el-button
            v-if="row.enabled"
            link
            :data-test="`disable-${row.id}`"
            @click="disable(row)"
          >
            {{ t('common.disable') }}
          </el-button>
          <span v-if="row.personal && !row.enabled">—</span>
          <el-button
            v-if="row.can_edit && !row.personal"
            link
            type="danger"
            :data-test="`delete-${row.id}`"
            :disabled="!!row.running_task_id"
            @click="remove(row)"
          >
            {{ t('common.delete') }}
          </el-button>
        </template>
      </el-table-column>
    </el-table>
    <el-pagination
      v-model:current-page="page"
      :page-size="50"
      :total="total"
      layout="prev, pager, next, total"
      @current-change="load"
    />
    <CronEditorDialog
      ref="editor"
      :bot-options="botOptions"
      @saved="load"
      @search-bots="searchBots"
    />
    <CronNotificationTestDialog ref="testDialog" />
    <CronHistoryDrawer ref="historyDrawer" />
  </section>
</template>
<style scoped>
.toolbar { display: flex; align-items: center; justify-content: space-between; gap: 16px; margin-bottom: 16px; }
.hint { color: var(--el-text-color-secondary); font-size: 13px; line-height: 1.6; }
.el-select { width: 100%; }
.toolbar .el-select { max-width: 320px; }
.personal-tag { margin-left: 6px; cursor: help; }
</style>
