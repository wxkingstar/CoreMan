<script setup lang="ts">
/** 交付后安排给 AI 员工的清单：逐条选「做 / 不做 / 以后再说」，默认做。 */
import { useI18n } from 'vue-i18n'
import type { FollowUpPick, WorkTaskFollowUp } from '@/api/workTasks'
import { formatClock } from '@/utils/format'

const props = defineProps<{ items: WorkTaskFollowUp[]; modelValue: Record<string, FollowUpPick>; disabled?: boolean }>()
const emit = defineEmits<{ 'update:modelValue': [value: Record<string, FollowUpPick>] }>()
const { t } = useI18n()
const PICKS: FollowUpPick[] = ['do', 'skip', 'later']
const keyOf = (item: WorkTaskFollowUp): string => item.key ?? item.code
function pick(item: WorkTaskFollowUp, value: FollowUpPick): void {
  emit('update:modelValue', { ...props.modelValue, [keyOf(item)]: value })
}
</script>

<template>
  <ul class="follow-picks">
    <li
      v-for="item in items"
      :key="keyOf(item)"
      data-test="follow-pick"
    >
      <span>{{ item.to_name }}：{{ item.text }}<template v-if="item.code">（{{ item.code }}）</template><span
        v-if="item.start_at"
        class="muted"
      > {{ t('workTasks.followAt', { at: formatClock(item.start_at) }) }}</span></span>
      <el-radio-group
        size="small"
        :disabled="disabled"
        :model-value="modelValue[keyOf(item)] ?? 'do'"
        :aria-label="item.text"
        @update:model-value="(value: unknown) => pick(item, value as FollowUpPick)"
      >
        <el-radio-button
          v-for="value in PICKS"
          :key="value"
          :value="value"
        >
          {{ t(`workTasks.followPicks.${value}`) }}
        </el-radio-button>
      </el-radio-group>
    </li>
  </ul>
</template>

<style scoped>
.follow-picks { display: flex; flex-direction: column; gap: 8px; margin: 6px 0; padding: 0; list-style: none; }
.follow-picks li { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 4px 12px; }
.muted { color: var(--el-text-color-secondary); }
</style>
