<script setup lang="ts">
import NoteMarkdown from '@/components/assistant/NoteMarkdown.vue'
import LoadState from '@/components/LoadState.vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { computed, ref, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import { knowledge, type Edition, type KnowledgePageDetail } from '@/api/knowledge'
import { errorMessage } from '@/utils/errors'
import { formatDateTime } from '@/utils/format'
import { relativeLinks } from '@/utils/knowledgeLinks'
import KnowledgeHistory from '@/views/KnowledgeHistory.vue'
import KnowledgeSentences from '@/views/KnowledgeSentences.vue'

/** 知识库的一页。`path` 为空时收起；页里指向别的页的链接在原地打开。 */
const path = defineModel<string>({ required: true })
const props = defineProps<{ edition?: Edition }>()
const emit = defineEmits<{ (event: 'changed'): void }>()
const { t } = useI18n()

const page = ref<KnowledgePageDetail | null>(null)
const loading = ref(false), error = ref(''), saving = ref(false)
const mode = ref<'read' | 'edit' | 'history'>('read')
let generation = 0

async function load() {
  const request = ++generation
  if (page.value?.path !== path.value) { page.value = null; mode.value = 'read' }
  error.value = ''
  if (!path.value) { page.value = null; return }
  loading.value = true
  try {
    const found = await knowledge.page(path.value, props.edition)
    if (request === generation) page.value = found
  } catch (e) {
    if (request === generation) error.value = errorMessage(e)
  } finally {
    if (request === generation) loading.value = false
  }
}
watch(path, load, { immediate: true })

const hidden = computed(() => page.value?.visibility === 'held' || page.value?.visibility === 'hidden')
async function setHidden(value: boolean) {
  const current = page.value
  if (!current) return
  saving.value = true
  try {
    const saved = await knowledge.setHidden(current.id, value)
    if (page.value?.id === saved.id) page.value = saved
    ElMessage.success(t('knowledge.settings.saved'))
    emit('changed')
  } catch (e) { ElMessage.error(errorMessage(e)) } finally { saving.value = false }
}

async function changed() {
  await load()
  emit('changed')
}
async function ask(title: string, value: string): Promise<string | null> {
  try {
    return (await ElMessageBox.prompt('', title, { inputValue: value, confirmButtonText: t('knowledge.settings.save'), cancelButtonText: t('common.cancel') })).value ?? ''
  } catch { return null }
}
/** 改标题、说明，或把整页并进另一页。 */
async function describe(field: 'title' | 'summary' | 'merge_into') {
  const current = page.value
  if (!current) return
  const value = await ask(t(`knowledge.edit.page.${field}`), field === 'merge_into' ? '' : current[field])
  if (value === null || (field !== 'summary' && !value.trim())) return
  saving.value = true
  try {
    const saved = await knowledge.changePage(current.id, { version: current.version, [field]: value.trim() })
    ElMessage.success(t('knowledge.settings.saved'))
    if (saved.path !== path.value) { path.value = saved.path; emit('changed') } else await changed()
  } catch (e) { ElMessage.error(errorMessage(e)) } finally { saving.value = false }
}

const content = computed(() => relativeLinks(page.value?.content ?? '', path.value))
</script>

<template>
  <el-drawer
    :model-value="!!path"
    size="min(860px, 100%)"
    :title="page?.title ?? ''"
    @close="path = ''"
  >
    <LoadState
      :loading="loading"
      :error="error"
      @retry="load"
    />
    <div
      v-if="page"
      data-test="knowledge-page"
    >
      <p class="meta">
        {{ t('knowledge.pages.counts', { n: page.counts.current, count: page.counts.unconfirmed, value: page.counts.superseded }) }}
        · {{ t('knowledge.pages.updated') }} {{ formatDateTime(page.updated_at) }}
      </p>
      <el-alert
        v-if="page.visibility === 'held'"
        type="warning"
        :closable="false"
        :title="t('knowledge.pages.heldNote', { detail: page.held_for.join('、') })"
        show-icon
      />
      <el-button
        v-if="edition !== 'shadow'"
        class="toggle"
        :loading="saving"
        data-test="page-toggle"
        @click="setHidden(!hidden)"
      >
        {{ t(hidden ? 'knowledge.pages.release' : 'knowledge.pages.hide') }}
      </el-button>
      <el-button
        v-if="edition !== 'shadow' && page.visibility === 'visible' && page.mentions.length"
        class="toggle"
        :loading="saving"
        data-test="page-allow"
        @click="setHidden(false)"
      >
        {{ t('knowledge.pages.allow') }}
      </el-button>
      <p
        v-if="page.visibility === 'visible' && page.mentions.length"
        class="meta"
      >
        {{ t('knowledge.pages.mentionsNote', { detail: page.mentions.join('、') }) }}
      </p>
      <template v-if="page.editable">
        <el-button
          v-for="field in (['title', 'summary', 'merge_into'] as const)"
          :key="field"
          class="toggle"
          :loading="saving"
          :data-test="`page-${field}`"
          @click="describe(field)"
        >
          {{ t(`knowledge.edit.page.${field}`) }}
        </el-button>
      </template>
      <el-radio-group
        v-if="page.editable || edition === 'shadow'"
        v-model="mode"
        class="modes"
      >
        <el-radio-button
          v-for="value in (page.editable ? ['read', 'edit', 'history'] : ['read', 'history'])"
          :key="value"
          :value="value"
          :data-test="`mode-${value}`"
        >
          {{ t(`knowledge.edit.modes.${value}`) }}
        </el-radio-button>
      </el-radio-group>
      <KnowledgeSentences
        v-if="mode === 'edit'"
        :page="page"
        @changed="changed"
      />
      <KnowledgeHistory
        v-else-if="mode === 'history'"
        :key="page.path"
        :path="page.path"
        :edition="edition"
        @changed="changed"
      />
      <NoteMarkdown
        v-else
        :content="content"
        :resolve="(target) => [target]"
        @open-link="path = $event"
      />
    </div>
  </el-drawer>
</template>

<style scoped>
.meta { margin: 0 0 8px; color: var(--el-text-color-secondary); font-size: 12px; }
.modes { display: block; margin-bottom: 12px; }
.toggle { margin: 12px 0; }
</style>
