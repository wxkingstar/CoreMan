<script setup lang="ts">
import LoadState from '@/components/LoadState.vue'
import { ElMessage } from 'element-plus'
import { onMounted, ref } from 'vue'
import { useI18n } from 'vue-i18n'
import { knowledge, type KnowledgeTodo, type SentenceAction } from '@/api/knowledge'
import { errorMessage } from '@/utils/errors'
import { usePagedList } from '@/utils/pagedList'

/** 等管理员定的：待确认的说法（和现有说法不同的排前面），以及反馈、扣下的页各有多少。 */
const emit = defineEmits<{ (event: 'open', path: string): void; (event: 'feedback'): void; (event: 'held'): void }>()
const { t } = useI18n()
const summary = ref<{ feedback: number; held: number; editable: boolean } | null>(null)
const saving = ref(0)
const list = usePagedList<KnowledgeTodo>(async (params) => {
  const data = await knowledge.todo(params)
  summary.value = data
  return data
}, {})

async function act(row: KnowledgeTodo, action: SentenceAction) {
  saving.value = row.id
  try {
    await knowledge.changeSentence(row.id, { version: row.version, action })
    ElMessage.success(t('knowledge.settings.saved'))
  } catch (e) { ElMessage.error(errorMessage(e)) } finally { saving.value = 0 }
  await list.load()
}
onMounted(() => { void list.load() })
</script>

<template>
  <div data-test="knowledge-todo">
    <p v-if="summary">
      <el-button
        link
        type="primary"
        data-test="todo-feedback"
        @click="emit('feedback')"
      >
        {{ t('knowledge.todo.feedback', { n: summary.feedback }) }}
      </el-button>
      <el-button
        link
        type="primary"
        data-test="todo-held"
        @click="emit('held')"
      >
        {{ t('knowledge.todo.held', { n: summary.held }) }}
      </el-button>
    </p>
    <p class="hint">
      {{ t(summary?.editable ? 'knowledge.todo.hint' : 'knowledge.todo.readOnly') }}
    </p>
    <LoadState
      :error="list.error.value"
      @retry="list.load"
    />
    <el-table
      v-loading="list.loading.value"
      :data="list.items.value"
      :empty-text="t('knowledge.todo.empty')"
      row-key="id"
    >
      <el-table-column
        :label="t('knowledge.todo.said')"
        min-width="420"
      >
        <template #default="{ row }: { row: KnowledgeTodo }">
          {{ row.text }}
          <p class="hint">
            {{ row.sources }}
          </p>
          <div
            v-if="row.against"
            class="against"
            :data-test="`against-${row.id}`"
          >
            {{ t('knowledge.todo.against') }}{{ row.against.text }}
            <p class="hint">
              {{ row.against.sources }}
            </p>
          </div>
        </template>
      </el-table-column>
      <el-table-column
        :label="t('knowledge.pages.name')"
        width="220"
      >
        <template #default="{ row }: { row: KnowledgeTodo }">
          <el-button
            link
            type="primary"
            @click="emit('open', row.page)"
          >
            {{ row.title }}
          </el-button>
        </template>
      </el-table-column>
      <el-table-column
        v-if="summary?.editable"
        width="180"
      >
        <template #default="{ row }: { row: KnowledgeTodo }">
          <el-button
            v-for="action in (['confirm', 'withdraw'] as const)"
            :key="action"
            link
            type="primary"
            :disabled="saving === row.id"
            :data-test="`todo-${action}-${row.id}`"
            @click="act(row, action)"
          >
            {{ t(`knowledge.edit.actions.${action}`) }}
          </el-button>
        </template>
      </el-table-column>
    </el-table>
    <el-pagination
      :total="list.total.value"
      :current-page="list.page.value"
      :page-size="list.perPage.value"
      :page-sizes="[20, 50, 100]"
      layout="total, prev, pager, next, sizes"
      @current-change="list.turn"
      @size-change="list.resize"
    />
  </div>
</template>

<style scoped>
.hint { margin: 4px 0; color: var(--el-text-color-secondary); font-size: 12px; line-height: 1.6; }
.against { margin-top: 6px; padding-left: 10px; border-left: 3px solid var(--el-border-color); }
.el-pagination { margin-top: 12px; }
</style>
