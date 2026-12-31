<script setup lang="ts">
import LoadState from '@/components/LoadState.vue'
import { ElMessage } from 'element-plus'
import { onMounted, reactive, ref } from 'vue'
import { useI18n } from 'vue-i18n'
import { knowledge, type Edition, type KnowledgeRevision } from '@/api/knowledge'
import { errorMessage } from '@/utils/errors'
import { formatDateTime } from '@/utils/format'
import { usePagedList } from '@/utils/pagedList'

/** 改动历史：什么时候、谁（或哪次运行）、改前改后。给了 `path` 只看这一页。 */
const props = defineProps<{ path?: string; edition?: Edition }>()
const emit = defineEmits<{ (event: 'changed'): void }>()
const { t, te } = useI18n()
const filters = reactive({ path: props.path ?? '', edition: props.edition ?? 'live' })
const list = usePagedList<KnowledgeRevision>(knowledge.revisions, filters)
const saving = ref(0)

function action(value: string): string {
  const key = `knowledge.history.actions.${value}`
  return te(key) ? t(key) : value
}
async function undo(row: KnowledgeRevision) {
  saving.value = row.id
  try {
    await knowledge.undo(row.id)
    ElMessage.success(t('knowledge.history.undone'))
    await list.load()
    emit('changed')
  } catch (e) { ElMessage.error(errorMessage(e)) } finally { saving.value = 0 }
}
onMounted(() => { void list.load() })
</script>

<template>
  <div data-test="knowledge-history">
    <LoadState
      :error="list.error.value"
      @retry="list.load"
    />
    <el-table
      v-loading="list.loading.value"
      :data="list.items.value"
      :empty-text="t('knowledge.history.empty')"
      row-key="id"
    >
      <el-table-column
        :label="t('knowledge.history.time')"
        width="170"
      >
        <template #default="{ row }: { row: KnowledgeRevision }">
          {{ formatDateTime(row.created_at) }}
          <p class="hint">
            {{ row.user ?? t('knowledge.history.auto') }}
          </p>
        </template>
      </el-table-column>
      <el-table-column
        :label="t('knowledge.history.change')"
        min-width="380"
      >
        <template #default="{ row }: { row: KnowledgeRevision }">
          <strong>{{ action(row.action) }}</strong>
          <span
            v-if="!path"
            class="hint"
          > {{ row.page }}</span>
          <p
            v-if="row.before && row.before !== row.after"
            class="before"
          >
            {{ row.before }}
          </p>
          <p v-if="row.after">
            {{ row.after }}
          </p>
          <p
            v-if="row.reason"
            class="hint"
          >
            {{ row.reason }}
          </p>
        </template>
      </el-table-column>
      <el-table-column width="100">
        <template #default="{ row }: { row: KnowledgeRevision }">
          <el-button
            v-if="row.undoable && filters.edition === 'live'"
            link
            type="primary"
            :disabled="saving === row.id"
            :data-test="`undo-${row.id}`"
            @click="undo(row)"
          >
            {{ t('knowledge.history.undo') }}
          </el-button>
        </template>
      </el-table-column>
    </el-table>
    <el-pagination
      :total="list.total.value"
      :current-page="list.page.value"
      :page-size="list.perPage.value"
      layout="total, prev, pager, next"
      @current-change="list.turn"
    />
  </div>
</template>

<style scoped>
.hint { margin: 2px 0; color: var(--el-text-color-secondary); font-size: 12px; }
.before { color: var(--el-text-color-secondary); text-decoration: line-through; }
p { margin: 4px 0; overflow-wrap: anywhere; }
</style>
