<!--
  附件预览：铺满整个窗口，按 Esc、点右上角关闭或点空白处关掉。
  下载接口一律按附件返回（不让浏览器直接渲染上传的内容），这里取回字节后按类型重新包一层再显示：
  图片、PDF、视频、音频用对象链接；文本只当纯文本放进 <pre>，不会被当成网页执行。
-->
<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { useI18n } from 'vue-i18n'
import { Close, Download, Loading } from '@element-plus/icons-vue'
import { http } from '@/api/client'

export type PreviewKind = 'image' | 'pdf' | 'text' | 'video' | 'audio'

const props = defineProps<{ url: string; filename: string; kind: PreviewKind; mime: string }>()
const emit = defineEmits<{ close: [] }>()
const { t } = useI18n()

/** 文本太大时只显示开头，免得页面卡住。 */
const TEXT_LIMIT = 1024 * 1024
const loading = ref(true)
const failed = ref(false)
const objectUrl = ref('')
const text = ref('')
const truncated = ref(false)

const isMedia = computed(() => props.kind !== 'text')

async function load(): Promise<void> {
  try {
    if (props.kind === 'text') {
      const body = (await http.get<string>(props.url, { responseType: 'text', timeout: 0 })).data
      truncated.value = body.length > TEXT_LIMIT
      text.value = truncated.value ? body.slice(0, TEXT_LIMIT) : body
    } else {
      const blob = (await http.get<Blob>(props.url, { responseType: 'blob', timeout: 0 })).data
      objectUrl.value = URL.createObjectURL(new Blob([blob], { type: props.mime }))
    }
  } catch {
    failed.value = true
  } finally {
    loading.value = false
  }
}

function onKey(event: KeyboardEvent): void {
  if (event.key === 'Escape') {
    event.stopPropagation()
    emit('close')
  }
}

let overflow = ''
onMounted(() => {
  overflow = document.body.style.overflow
  document.body.style.overflow = 'hidden'
  window.addEventListener('keydown', onKey, true)
  void load()
})
onBeforeUnmount(() => {
  document.body.style.overflow = overflow
  window.removeEventListener('keydown', onKey, true)
  if (objectUrl.value) URL.revokeObjectURL(objectUrl.value)
})
</script>

<template>
  <Teleport to="body">
    <div
      class="preview"
      role="dialog"
      aria-modal="true"
      :aria-label="filename"
      data-test="attachment-preview"
    >
      <header class="bar">
        <span
          class="title"
          :title="filename"
        >{{ filename }}</span>
        <a
          class="action"
          :href="url"
          :title="t('workTasks.attachments.download')"
          :aria-label="t('workTasks.attachments.download')"
          rel="noopener noreferrer"
          data-test="attachment-preview-download"
        ><el-icon><Download /></el-icon></a>
        <button
          type="button"
          class="action"
          :title="t('workTasks.attachments.closePreview')"
          :aria-label="t('workTasks.attachments.closePreview')"
          data-test="attachment-preview-close"
          @click="emit('close')"
        >
          <el-icon><Close /></el-icon>
        </button>
      </header>

      <div
        class="stage"
        :class="{ media: isMedia }"
        data-test="attachment-preview-stage"
        @click.self="emit('close')"
      >
        <div
          v-if="loading"
          class="state"
        >
          <el-icon class="is-loading">
            <Loading />
          </el-icon>
          {{ t('workTasks.attachments.previewLoading') }}
        </div>
        <div
          v-else-if="failed"
          class="state"
          data-test="attachment-preview-failed"
        >
          {{ t('workTasks.attachments.previewFailed') }}
          <a
            :href="url"
            rel="noopener noreferrer"
          >{{ t('workTasks.attachments.download') }}</a>
        </div>
        <template v-else>
          <img
            v-if="kind === 'image'"
            class="image"
            :src="objectUrl"
            :alt="filename"
            data-test="attachment-preview-image"
            @error="failed = true"
          >
          <iframe
            v-else-if="kind === 'pdf'"
            class="pdf"
            :src="objectUrl"
            :title="filename"
          />
          <video
            v-else-if="kind === 'video'"
            class="video"
            :src="objectUrl"
            controls
            autoplay
            @error="failed = true"
          />
          <audio
            v-else-if="kind === 'audio'"
            :src="objectUrl"
            controls
            autoplay
            @error="failed = true"
          />
          <div
            v-else
            class="text-wrap"
          >
            <p
              v-if="truncated"
              class="truncated"
            >
              {{ t('workTasks.attachments.previewTruncated') }}
            </p>
            <pre
              class="text"
              data-test="attachment-preview-text"
            >{{ text }}</pre>
          </div>
        </template>
      </div>
    </div>
  </Teleport>
</template>

<style scoped>
.preview {
  position: fixed; inset: 0; z-index: 3000;
  display: flex; flex-direction: column;
  background: rgba(0, 0, 0, .88); color: #fff;
}
.bar {
  flex: none; display: flex; align-items: center; gap: 4px;
  height: 48px; padding: 0 8px 0 16px;
}
.title {
  flex: 1; min-width: 0; font-size: 14px;
  overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
}
.action {
  display: inline-grid; place-items: center; width: 36px; height: 36px; flex: none;
  border: 0; border-radius: 50%; background: transparent; color: #fff; font-size: 20px; cursor: pointer;
  text-decoration: none;
}
.action:hover, .action:focus-visible { background: rgba(255, 255, 255, .16); outline: none; }

.stage {
  flex: 1; min-height: 0; display: flex; align-items: center; justify-content: center;
  padding: 0 16px 16px;
}
.image, .video {
  max-width: 100%; max-height: 100%; object-fit: contain;
}
.image { background: repeating-conic-gradient(#ffffff14 0 25%, transparent 0 50%) 0 0 / 16px 16px; }
.pdf {
  width: 100%; height: 100%; border: 0; border-radius: 4px; background: #fff;
}
.text-wrap {
  width: min(1100px, 100%); height: 100%; display: flex; flex-direction: column;
  border-radius: 6px; overflow: hidden;
  background: var(--el-bg-color); color: var(--el-text-color-primary);
}
.truncated {
  margin: 0; padding: 8px 16px; font-size: 13px;
  background: var(--el-color-warning-light-9); color: var(--el-color-warning-dark-2);
}
.text {
  flex: 1; margin: 0; padding: 16px; overflow: auto;
  font: 13px/1.6 ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  white-space: pre-wrap; word-break: break-word;
}
.state {
  display: flex; align-items: center; gap: 8px; font-size: 14px; color: rgba(255, 255, 255, .8);
}
.state a { color: var(--el-color-primary-light-3); }
</style>
