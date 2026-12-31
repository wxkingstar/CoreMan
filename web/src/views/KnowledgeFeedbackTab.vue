<script setup lang="ts">
import LoadState from '@/components/LoadState.vue'
import { ElMessage } from 'element-plus'
import { onMounted, reactive, ref } from 'vue'
import { useI18n } from 'vue-i18n'
import { knowledge, type FeedbackStatus, type KnowledgeFeedback, type KnowledgeUsage } from '@/api/knowledge'
import { errorMessage } from '@/utils/errors'
import { formatDateTime } from '@/utils/format'
import { usePagedList } from '@/utils/pagedList'

/** 谁在查、什么查不到，以及 AI 员工和成员报的错。 */
defineEmits<{ (event: 'open', path: string): void }>()
const { t } = useI18n()
const STATUSES: FeedbackStatus[] = ['open', 'resolved', 'dismissed']
const filters = reactive({ status: 'open' })
const list = usePagedList<KnowledgeFeedback>(knowledge.feedback, filters)
const usage = ref<KnowledgeUsage | null>(null)
const usageError = ref(''), saving = ref(0)

async function loadUsage() {
  usageError.value = ''
  try { usage.value = await knowledge.usage() } catch (e) { usageError.value = errorMessage(e) }
}
async function handle(row: KnowledgeFeedback, status: FeedbackStatus) {
  saving.value = row.id
  try {
    await knowledge.handleFeedback(row.id, status)
    ElMessage.success(t('knowledge.settings.saved'))
    await list.load()
  } catch (e) { ElMessage.error(errorMessage(e)) } finally { saving.value = 0 }
}
onMounted(() => { void loadUsage(); void list.load() })
</script>

<template>
  <div>
    <LoadState
      :error="usageError"
      @retry="loadUsage"
    />
    <div
      v-if="usage"
      data-test="knowledge-usage"
    >
      <p>{{ t('knowledge.feedback.usage', { n: usage.searches, count: usage.missed, value: usage.opened }) }}</p>
      <p
        v-if="usage.bots.length"
        class="hint"
      >
        {{ t('knowledge.feedback.bots') }}<span
          v-for="bot in usage.bots"
          :key="bot.name"
          class="item"
        >{{ bot.name }} {{ bot.count }}</span>
      </p>
      <p
        v-if="usage.missed_queries.length"
        class="hint"
      >
        {{ t('knowledge.feedback.missed') }}<span
          v-for="row in usage.missed_queries"
          :key="row.query"
          class="item"
        >{{ row.query }} {{ row.count }}</span>
      </p>
    </div>
    <el-form :inline="true">
      <el-form-item :label="t('knowledge.items.status')">
        <el-select
          v-model="filters.status"
          clearable
          style="width: 150px"
          @change="list.first"
        >
          <el-option
            v-for="value in STATUSES"
            :key="value"
            :label="t(`knowledge.feedback.statuses.${value}`)"
            :value="value"
          />
        </el-select>
      </el-form-item>
    </el-form>
    <LoadState
      :error="list.error.value"
      @retry="list.load"
    />
    <el-table
      v-loading="list.loading.value"
      :data="list.items.value"
      :empty-text="t('knowledge.feedback.empty')"
      row-key="id"
    >
      <el-table-column
        :label="t('knowledge.feedback.problem')"
        min-width="360"
      >
        <template #default="{ row }: { row: KnowledgeFeedback }">
          {{ row.problem }}
          <p
            v-if="row.evidence"
            class="hint"
          >
            {{ t('knowledge.feedback.evidence', { detail: row.evidence }) }}
          </p>
        </template>
      </el-table-column>
      <el-table-column
        :label="t('knowledge.feedback.where')"
        min-width="260"
      >
        <template #default="{ row }: { row: KnowledgeFeedback }">
          <el-button
            v-if="row.page && !row.page.startsWith('registry/')"
            link
            type="primary"
            :data-test="`feedback-open-${row.id}`"
            @click="$emit('open', row.page)"
          >
            {{ row.page }}
          </el-button>
          <template v-else>
            {{ row.page || t('knowledge.feedback.missing') }}
          </template>
          <p
            v-if="row.quote"
            class="hint"
          >
            {{ row.quote }}
          </p>
        </template>
      </el-table-column>
      <el-table-column
        :label="t('knowledge.feedback.who')"
        width="180"
      >
        <template #default="{ row }: { row: KnowledgeFeedback }">
          {{ row.bot ?? row.user }}
          <p class="hint">
            {{ formatDateTime(row.created_at) }}
          </p>
        </template>
      </el-table-column>
      <el-table-column
        :label="t('knowledge.items.status')"
        width="220"
      >
        <template #default="{ row }: { row: KnowledgeFeedback }">
          {{ t(`knowledge.feedback.statuses.${row.status}`) }}<template v-if="row.handled_by">
            · {{ row.handled_by }}
          </template>
          <div>
            <el-button
              v-for="value in STATUSES.filter(status => status !== row.status)"
              :key="value"
              link
              type="primary"
              :disabled="saving === row.id"
              :data-test="`feedback-${value}-${row.id}`"
              @click="handle(row, value)"
            >
              {{ t(`knowledge.feedback.actions.${value}`) }}
            </el-button>
          </div>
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
.item + .item::before { content: '、'; }
.el-pagination { margin-top: 12px; }
</style>
