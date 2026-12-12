<script setup lang="ts">
import { useI18n } from 'vue-i18n'
import type { WorkspaceCopy } from '@/api/workspace'
import { formatBytes, formatDateTime } from '@/utils/format'

/** 员工换走之后留在节点上的旧副本。`manage` 为真时带确认与撤销（平台管理员）。 */
defineProps<{ copies: WorkspaceCopy[]; showBot?: boolean; manage?: boolean; busy?: boolean }>()
defineEmits<{ confirm: [WorkspaceCopy]; drop: [WorkspaceCopy] }>()
const { t, te } = useI18n()
/** 节点没动手的原因：有说明的给说明，没有的给原因代码。 */
function reason(code: string) {
  const key = 'workspaceFiles.copyReasons.' + code
  return te(key) ? t(key) : t('workspaceFiles.copyError') + ': ' + code
}
</script>
<template>
  <el-table
    :data="copies"
    size="small"
    data-test="workspace-copies"
  >
    <el-table-column
      v-if="showBot"
      :label="t('workspaceFiles.copyBot')"
      min-width="120"
    >
      <template #default="{ row }">
        {{ row.bot_name }}
      </template>
    </el-table-column>
    <el-table-column
      :label="t('workspaceFiles.copyRelay')"
      min-width="200"
    >
      <template #default="{ row }">
        <div>{{ row.relay_name }}</div>
        <code
          class="dir"
          :title="row.working_dir"
        >{{ row.working_dir }}</code>
      </template>
    </el-table-column>
    <el-table-column
      :label="t('workspaceFiles.copyStage')"
      width="110"
    >
      <template #default="{ row }">
        <el-tag
          :type="row.stage === 'found' ? 'warning' : 'info'"
          size="small"
        >
          {{ t('workspaceFiles.copyStages.' + row.stage) }}
        </el-tag>
      </template>
    </el-table-column>
    <el-table-column
      :label="t('workspaceFiles.usageSize')"
      width="100"
    >
      <template #default="{ row }">
        {{ row.size_bytes == null ? '—' : formatBytes(row.size_bytes) }}
      </template>
    </el-table-column>
    <el-table-column
      :label="t('workspaceFiles.copyLeftAt')"
      width="160"
    >
      <template #default="{ row }">
        {{ row.left_at ? formatDateTime(row.left_at) : '—' }}
      </template>
    </el-table-column>
    <el-table-column
      :label="t('workspaceFiles.copyNext')"
      min-width="170"
    >
      <template #default="{ row }">
        <template v-if="row.next_step">
          {{ t('workspaceFiles.copySteps.' + row.next_step) }}
          <span v-if="row.next_at">· {{ formatDateTime(row.next_at) }}</span>
        </template>
        <template v-else>
          {{ t('workspaceFiles.copyNextWait') }}
        </template>
        <el-tooltip
          v-if="row.error_code"
          :content="reason(row.error_code)"
        >
          <el-tag
            type="danger"
            size="small"
          >
            !
          </el-tag>
        </el-tooltip>
      </template>
    </el-table-column>
    <el-table-column
      v-if="manage"
      width="190"
    >
      <template #default="{ row }">
        <el-button
          v-if="row.stage === 'found'"
          type="primary"
          link
          :disabled="busy"
          data-test="copy-confirm"
          @click="$emit('confirm', row)"
        >
          {{ t('workspaceFiles.copyConfirm') }}
        </el-button>
        <el-button
          link
          :disabled="busy"
          data-test="copy-drop"
          @click="$emit('drop', row)"
        >
          {{ t('workspaceFiles.copyDrop') }}
        </el-button>
      </template>
    </el-table-column>
  </el-table>
</template>
<style scoped>
.dir { display: block; color: var(--el-text-color-secondary); font-size: 12px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
</style>
