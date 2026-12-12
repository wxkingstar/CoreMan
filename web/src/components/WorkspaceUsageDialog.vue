<script setup lang="ts">
import { ref, watch } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { useI18n } from 'vue-i18n'
import { workspaceFleet, type FleetUsageItem, type WorkspaceCopies, type WorkspaceCopy } from '@/api/workspace'
import WorkspaceCopiesTable from '@/components/WorkspaceCopiesTable.vue'
import { errorMessage } from '@/utils/errors'
import { formatBytes } from '@/utils/format'

/**
 * 全部员工工作目录的占用（从大到小）和换走之后留在节点上的旧副本。节点报上来、平台没有换走记录的
 * 旧副本要在这里确认，之后才按期限瘦身、删除。只给平台管理员。
 */
const props = defineProps<{ visible: boolean }>()
const emit = defineEmits<{ 'update:visible': [boolean] }>()
const { t } = useI18n()
const tab = ref('usage')
const items = ref<FleetUsageItem[]>()
const copies = ref<WorkspaceCopies>()
const busy = ref(false)
const error = ref('')

async function perform(action: () => Promise<void>) {
  busy.value = true
  error.value = ''
  try { await action() } catch (e) { error.value = errorMessage(e) } finally { busy.value = false }
}
async function load() {
  await perform(async () => {
    const [usage, found] = await Promise.all([workspaceFleet.usage(), workspaceFleet.copies()])
    items.value = usage.items
    copies.value = found
  })
}
function days() { return { slim: copies.value?.slim_after_days ?? 7, remove: copies.value?.remove_after_days ?? 30 } }
async function confirm(row: WorkspaceCopy) {
  try {
    await ElMessageBox.confirm(t('workspaceFiles.copyConfirmText', { bot: row.bot_name, relay: row.relay_name, dir: row.working_dir, ...days() }), { type: 'warning' })
  } catch { return }
  await perform(async () => {
    await workspaceFleet.confirm(row.id)
    ElMessage.success(t('workspaceFiles.copyConfirmed'))
    copies.value = await workspaceFleet.copies()
  })
}
async function drop(row: WorkspaceCopy) {
  try { await ElMessageBox.confirm(t('workspaceFiles.copyDropText')) } catch { return }
  await perform(async () => {
    await workspaceFleet.drop(row.id)
    ElMessage.success(t('workspaceFiles.copyDropped'))
    copies.value = await workspaceFleet.copies()
  })
}
function part(row: FleetUsageItem, name: string) { return formatBytes(row.usage.parts?.[name] ?? 0) }
watch(() => props.visible, value => { if (value) void load() }, { immediate: true })
defineExpose({ confirm, drop })
</script>
<template>
  <el-dialog
    :model-value="visible"
    :title="t('workspaceFiles.fleetTitle')"
    width="96vw"
    align-center
    @update:model-value="emit('update:visible', $event)"
  >
    <el-alert
      v-if="error"
      :title="error"
      type="error"
      :closable="false"
    />
    <el-tabs v-model="tab">
      <el-tab-pane
        :label="t('workspaceFiles.fleetUsage')"
        name="usage"
      >
        <p class="hint">
          {{ t('workspaceFiles.usageHint') }}
        </p>
        <el-table
          v-if="items?.length"
          v-loading="busy"
          :data="items"
          size="small"
          max-height="calc(100vh - 260px)"
          data-test="fleet-usage"
        >
          <el-table-column
            :label="t('workspaceFiles.copyBot')"
            min-width="130"
          >
            <template #default="{ row }">
              {{ row.bot_name }}
            </template>
          </el-table-column>
          <el-table-column
            :label="t('workspaceFiles.fleetRelay')"
            prop="relay_name"
            min-width="150"
            show-overflow-tooltip
          />
          <el-table-column
            :label="t('workspaceFiles.usageTotal')"
            min-width="80"
          >
            <template #default="{ row }">
              {{ formatBytes(row.usage.bytes) }}
            </template>
          </el-table-column>
          <el-table-column
            v-for="name in ['worktrees', 'deps', 'caches', 'git', 'other']"
            :key="name"
            :label="t('workspaceFiles.usageParts.' + name)"
            min-width="90"
          >
            <template #default="{ row }">
              {{ part(row, name) }}
            </template>
          </el-table-column>
          <el-table-column
            :label="t('workspaceFiles.usageTransfer')"
            min-width="130"
          >
            <template #default="{ row }">
              {{ formatBytes(row.usage.transfer_bytes) }} · {{ row.usage.transfer_files }}
            </template>
          </el-table-column>
          <el-table-column
            :label="t('workspaceFiles.fleetWarnings')"
            min-width="120"
          >
            <template #default="{ row }">
              <el-tag
                v-for="code in row.warnings"
                :key="code"
                :type="code.startsWith('over') ? 'danger' : 'warning'"
                size="small"
                class="warning-tag"
              >
                {{ t('workspaceFiles.usageShort.' + code) }}
              </el-tag>
            </template>
          </el-table-column>
        </el-table>
        <el-empty
          v-else-if="items"
          :description="t('workspaceFiles.fleetEmpty')"
        />
      </el-tab-pane>
      <el-tab-pane
        :label="t('workspaceFiles.fleetCopies')"
        name="copies"
      >
        <p class="hint">
          {{ t('workspaceFiles.copiesHint', days()) }}
        </p>
        <el-alert
          v-if="copies && !copies.enabled"
          :title="t('workspaceFiles.copiesDisabled')"
          type="warning"
          :closable="false"
        />
        <WorkspaceCopiesTable
          v-if="copies?.items.length"
          :copies="copies.items"
          :busy="busy"
          show-bot
          manage
          @confirm="confirm"
          @drop="drop"
        />
        <el-empty
          v-else-if="copies"
          :description="t('workspaceFiles.copiesEmpty')"
        />
      </el-tab-pane>
    </el-tabs>
  </el-dialog>
</template>
<style scoped>
.hint { color: var(--el-text-color-secondary); font-size: 13px; margin: 0 0 8px; }
.warning-tag { margin: 0 4px 2px 0; }
</style>
