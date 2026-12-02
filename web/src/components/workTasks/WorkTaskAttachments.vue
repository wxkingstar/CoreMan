<!--
  任务附件：群里发给这件事的文件、在这里上传的，做这件事的 AI 员工随时能取。
-->
<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { useI18n } from 'vue-i18n'
import { ElMessage } from 'element-plus'
import { workTasks, type WorkTaskAttachment } from '@/api/workTasks'

const props = defineProps<{ code: string }>()
const { t } = useI18n()
const items = ref<WorkTaskAttachment[]>([])
const uploading = ref(false)
const picker = ref<HTMLInputElement | null>(null)

async function load(): Promise<void> {
  try {
    items.value = await workTasks.attachments(props.code)
  } catch {
    items.value = []
  }
}

function size(n: number): string {
  return n >= 1024 * 1024 ? `${(n / 1024 / 1024).toFixed(1)}MB` : `${Math.max(1, Math.floor(n / 1024))}KB`
}

async function picked(event: Event): Promise<void> {
  const input = event.target as HTMLInputElement
  const file = input.files?.[0]
  input.value = ''
  if (!file) return
  uploading.value = true
  try {
    await workTasks.uploadAttachment(props.code, file)
    ElMessage.success(t('workTasks.attachments.uploaded'))
    await load()
  } catch (err) {
    ElMessage.error(err instanceof Error && err.message ? err.message : t('workTasks.attachments.failed'))
  } finally {
    uploading.value = false
  }
}

onMounted(load)
</script>

<template>
  <div
    class="block"
    data-test="work-task-attachments"
  >
    <h4 class="label">
      {{ t('workTasks.attachments.title') }}
      <el-button
        link
        type="primary"
        size="small"
        :loading="uploading"
        data-test="attachment-upload"
        @click="picker?.click()"
      >
        {{ t('workTasks.attachments.upload') }}
      </el-button>
      <input
        ref="picker"
        type="file"
        hidden
        @change="picked"
      >
    </h4>
    <p class="sub">
      {{ t('workTasks.attachments.hint') }}
    </p>
    <ul
      v-if="items.length"
      class="files"
    >
      <li
        v-for="item in items"
        :key="item.id"
      >
        <a
          :href="workTasks.attachmentUrl(code, item.id)"
          rel="noopener noreferrer"
        >{{ item.filename }}</a>
        <span class="sub">{{ size(item.size) }} · {{ item.from }}</span>
      </li>
    </ul>
    <p
      v-else
      class="sub"
    >
      {{ t('workTasks.attachments.empty') }}
    </p>
  </div>
</template>

<style scoped>
.label {
  display: flex; align-items: center; gap: 8px; margin: 0 0 6px;
  font-size: 13px; line-height: 1.5; font-weight: 600; color: var(--el-text-color-secondary);
}
.block p { margin: 0; }
.files { margin: 6px 0 0; padding: 0; list-style: none; display: grid; gap: 4px; font-size: 14px; }
.files li { display: flex; flex-wrap: wrap; gap: 4px 10px; align-items: baseline; min-width: 0; }
.files a { overflow-wrap: anywhere; }
.sub { color: var(--el-text-color-secondary); font-size: 13px; }
</style>
