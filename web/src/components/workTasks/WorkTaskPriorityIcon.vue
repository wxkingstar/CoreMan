<script setup lang="ts">
/** 优先级小图标：紧急是红底感叹号，高是三格橙色信号，普通是一格灰色；形状和颜色都不一样。 */
import { computed } from 'vue'
import { useI18n } from 'vue-i18n'
import type { WorkTask } from '@/api/workTasks'

const props = defineProps<{ priority: WorkTask['priority'] }>()
const { t } = useI18n()
const label = computed(() => `${t('workTasks.priority')} ${t(`workTasks.priorities.${props.priority}`)}`)
</script>

<template>
  <span
    :class="['priority-icon', priority]"
    role="img"
    :title="label"
    :aria-label="label"
    :data-priority="priority"
  ><svg viewBox="0 0 16 16">
    <template v-if="priority === 'urgent'">
      <rect
        x="1"
        y="1"
        width="14"
        height="14"
        rx="3.5"
      />
      <path
        class="mark"
        d="M8 4.2v4.6M8 11.6v.1"
      />
    </template>
    <template v-else>
      <rect
        x="1.5"
        y="9"
        width="3.4"
        height="5"
        rx="1"
      />
      <rect
        :class="{ off: priority !== 'high' }"
        x="6.3"
        y="5.5"
        width="3.4"
        height="8.5"
        rx="1"
      />
      <rect
        :class="{ off: priority !== 'high' }"
        x="11.1"
        y="2"
        width="3.4"
        height="12"
        rx="1"
      />
    </template>
  </svg></span>
</template>

<style scoped>
.priority-icon { display: inline-flex; flex-shrink: 0; vertical-align: -3px; }
svg { width: 16px; height: 16px; fill: currentcolor; }
.urgent { color: var(--el-color-danger); }
.high { color: var(--el-color-warning); }
.normal { color: var(--el-text-color-placeholder); }
.off { opacity: .35; }
.mark { fill: none; stroke: #fff; stroke-width: 2; stroke-linecap: round; }
</style>
