<script setup lang="ts">
import NoteMarkdown from '@/components/assistant/NoteMarkdown.vue'
import LoadState from '@/components/LoadState.vue'
import { ElMessage } from 'element-plus'
import { computed, ref, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import { knowledge, type KnowledgePageDetail } from '@/api/knowledge'
import { errorMessage } from '@/utils/errors'
import { formatDateTime } from '@/utils/format'

/** 知识库的一页。`path` 为空时收起；页里指向别的页的链接在原地打开。 */
const path = defineModel<string>({ required: true })
const emit = defineEmits<{ (event: 'changed'): void }>()
const { t } = useI18n()

const page = ref<KnowledgePageDetail | null>(null)
const loading = ref(false), error = ref(''), saving = ref(false)
let generation = 0

async function load() {
  const request = ++generation
  page.value = null
  error.value = ''
  if (!path.value) return
  loading.value = true
  try {
    const found = await knowledge.page(path.value)
    if (request === generation) page.value = found
  } catch (e) {
    if (request === generation) error.value = errorMessage(e)
  } finally {
    if (request === generation) loading.value = false
  }
}
watch(path, load, { immediate: true })

const hidden = computed(() => page.value?.visibility === 'held' || page.value?.visibility === 'hidden')
async function toggle() {
  const current = page.value
  if (!current) return
  saving.value = true
  try {
    const saved = await knowledge.setHidden(current.id, !hidden.value)
    if (page.value?.id === saved.id) page.value = saved
    ElMessage.success(t('knowledge.settings.saved'))
    emit('changed')
  } catch (e) { ElMessage.error(errorMessage(e)) } finally { saving.value = false }
}

const LINK = /\[([^[\]\n|]+)\]\(([^)#\s]+?)\.md(?:#[^)\s]*)?\)/g
/** 页里的相对链接（`../systems/orders.md`）换成能在原地打开的双链；站外地址不动。 */
const content = computed(() => (page.value?.content ?? '').replace(LINK, (whole, label: string, target: string) => {
  if (target.includes('://') || target.startsWith('/')) return whole
  const parts = path.value.split('/').slice(0, -1)
  for (const part of target.split('/')) {
    if (part === '..') parts.pop()
    else if (part !== '.') parts.push(part)
  }
  // 目录页和旧日志不同步过来，指向它们的只留文字。
  if (/^(?:index|log)(?:-|$)/.test(parts.join('/'))) return label
  return `[[${parts.join('/')}|${label}]]`
}))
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
        class="toggle"
        :loading="saving"
        data-test="page-toggle"
        @click="toggle"
      >
        {{ t(hidden ? 'knowledge.pages.release' : 'knowledge.pages.hide') }}
      </el-button>
      <NoteMarkdown
        :content="content"
        :resolve="(target) => [target]"
        @open-link="path = $event"
      />
    </div>
  </el-drawer>
</template>

<style scoped>
.meta { margin: 0 0 8px; color: var(--el-text-color-secondary); font-size: 12px; }
.toggle { margin: 12px 0; }
</style>
