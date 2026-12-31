<script setup lang="ts">
import { ElMessage, ElMessageBox } from 'element-plus'
import { computed, reactive, ref } from 'vue'
import { useI18n } from 'vue-i18n'
import { knowledge, type KnowledgePageDetail, type KnowledgeSentence, type SentenceAction } from '@/api/knowledge'
import { errorMessage } from '@/utils/errors'

/** 平台保管知识库时按句改：改写、确认、撤下、放回，以及在一个小节里写新的一句。 */
const props = defineProps<{ page: KnowledgePageDetail }>()
const emit = defineEmits<{ (event: 'changed'): void }>()
const { t } = useI18n()
const saving = ref(false)
const draft = reactive({ section: '', text: '' })
const sections = computed(() => [...new Set(props.page.statements.map(row => row.section).filter(Boolean))])

/** 每种状态能做什么；表格只能整张撤下。 */
function actions(row: KnowledgeSentence): SentenceAction[] {
  if (row.status === 'withdrawn' || row.status === 'superseded') return ['restore']
  const found: SentenceAction[] = row.table ? [] : ['edit']
  if (row.status === 'unconfirmed' || row.origin !== 'human') found.push('confirm')
  return [...found, 'withdraw']
}

async function run(work: () => Promise<unknown>) {
  saving.value = true
  try {
    await work()
    ElMessage.success(t('knowledge.settings.saved'))
    emit('changed')
    return true
  } catch (e) { ElMessage.error(errorMessage(e)); return false } finally { saving.value = false }
}

async function act(row: KnowledgeSentence, action: SentenceAction) {
  let text: string | undefined
  if (action === 'edit') {
    try {
      const result = await ElMessageBox.prompt(t('knowledge.edit.editBody'), t('knowledge.edit.actions.edit'), {
        inputType: 'textarea', inputValue: row.text, inputPattern: /\S/, inputErrorMessage: t('knowledge.edit.empty'),
        confirmButtonText: t('knowledge.settings.save'), cancelButtonText: t('common.cancel'),
      })
      text = result.value
    } catch { return }
  }
  await run(() => knowledge.changeSentence(row.id, { version: props.page.version, action, ...(text ? { text } : {}) }))
}

async function add() {
  const done = await run(() => knowledge.addSentence(props.page.id, { version: props.page.version, section: draft.section, text: draft.text }))
  if (done) draft.text = ''
}
</script>

<template>
  <div data-test="sentences">
    <p class="hint">
      {{ t('knowledge.edit.hint') }}
    </p>
    <ul>
      <li
        v-for="row in page.statements"
        :key="row.id"
        :class="row.status"
      >
        <span class="where">{{ row.section }}</span>
        <p>{{ row.text }}</p>
        <el-tag
          v-if="row.status !== 'current'"
          size="small"
          :type="row.status === 'unconfirmed' ? 'warning' : 'info'"
        >
          {{ t(`knowledge.edit.statuses.${row.status}`) }}
        </el-tag>
        <el-tag
          v-if="row.origin === 'human'"
          size="small"
          type="success"
        >
          {{ t('knowledge.edit.human') }}
        </el-tag>
        <el-button
          v-for="action in actions(row)"
          :key="action"
          link
          type="primary"
          :disabled="saving"
          :data-test="`sentence-${action}-${row.id}`"
          @click="act(row, action)"
        >
          {{ t(`knowledge.edit.actions.${action}`) }}
        </el-button>
      </li>
    </ul>
    <h4>{{ t('knowledge.edit.add') }}</h4>
    <el-select
      v-model="draft.section"
      filterable
      allow-create
      clearable
      :placeholder="t('knowledge.edit.section')"
      style="width: 280px"
    >
      <el-option
        v-for="name in sections"
        :key="name"
        :label="name"
        :value="name"
      />
    </el-select>
    <el-input
      v-model="draft.text"
      type="textarea"
      :rows="2"
      maxlength="400"
      show-word-limit
      class="text"
      data-test="sentence-text"
    />
    <el-button
      type="primary"
      :loading="saving"
      :disabled="!draft.text.trim()"
      data-test="sentence-add"
      @click="add"
    >
      {{ t('knowledge.edit.add') }}
    </el-button>
  </div>
</template>

<style scoped>
ul { margin: 0; padding: 0; list-style: none; }
li { padding: 10px 0; border-bottom: 1px solid var(--el-border-color-lighter); }
li p { margin: 2px 0 6px; white-space: pre-wrap; overflow-wrap: anywhere; }
li.withdrawn p, li.superseded p { color: var(--el-text-color-secondary); }
.where, .hint { color: var(--el-text-color-secondary); font-size: 12px; }
.el-tag { margin-right: 8px; }
.text { margin: 8px 0; }
</style>
