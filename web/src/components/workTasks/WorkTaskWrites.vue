<!--
  等本人确认的业务系统写操作：任务群里的确认卡只写摘要，点进来在这里看全文。
  只有能确认的人取得到内容（本人；测试系统的还有需求、技术负责人，后端按登录的人给），别人看到的这一页没有这一块；确认和取消仍在飞书卡片上点。
-->
<script setup lang="ts">
import { ref, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import { workTasks, type WorkTaskWrite } from '@/api/workTasks'
import { errorMessage } from '@/utils/errors'

/** `stamp`：任务的更新时间，变了就重新取一次（点过卡片、又提交了新的）。 */
const props = defineProps<{ code: string; stamp?: string }>()
const { t } = useI18n()
const items = ref<WorkTaskWrite[]>([])
const failed = ref('')

const TYPES = { open: 'warning', submitted: 'success', cancelled: 'info', expired: 'info' } as const

async function load(): Promise<void> {
  const code = props.code
  try {
    const got = await workTasks.writes(code)
    if (code !== props.code) return
    items.value = got
    failed.value = ''
  } catch (e) {
    if (code === props.code) failed.value = errorMessage(e)
  }
}
watch(() => [props.code, props.stamp], ([code], old) => {
  if (old && code !== old[0]) items.value = []
  void load()
}, { immediate: true })
</script>

<template>
  <p
    v-if="failed"
    class="failed"
    data-test="work-task-writes-failed"
  >
    {{ t('workTasks.writes.failed', { why: failed }) }}
  </p>
  <div
    v-if="items.length"
    class="writes"
    data-test="work-task-writes"
  >
    <h4>{{ t('workTasks.writes.title') }}</h4>
    <p class="hint">
      {{ t('workTasks.writes.hint') }}
    </p>
    <details
      v-for="item in items"
      :key="item.id"
      :open="item.status === 'open'"
      data-test="work-task-write"
    >
      <summary>
        {{ t('workTasks.writes.head', { systems: item.systems, n: item.count }) }}
        <el-tag
          size="small"
          :type="TYPES[item.status]"
          disable-transitions
        >
          {{ t(`workTasks.writes.statuses.${item.status}`) }}
        </el-tag>
      </summary>
      <pre>{{ item.text }}</pre>
    </details>
  </div>
</template>

<style scoped>
.writes { display: flex; flex-direction: column; gap: 8px; }
.writes h4 { margin: 0; font-size: 15px; line-height: 1.6; font-weight: 600; }
.hint, .failed { margin: 0; color: var(--el-text-color-secondary); font-size: 13px; }
.failed { color: var(--el-color-danger); }
summary { cursor: pointer; font-size: 14px; }
pre { max-height: 480px; overflow: auto; margin: 8px 0 0; white-space: pre-wrap; word-break: break-word; font-size: 13px; line-height: 1.65; }
</style>
