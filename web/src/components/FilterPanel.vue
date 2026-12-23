<script setup lang="ts">
/** 列表上方的筛选区：手机宽度下默认收成一个按钮，按钮上写明正在用几个条件；宽屏照常显示。 */
import { ArrowDown, ArrowUp } from '@element-plus/icons-vue'
import { useI18n } from 'vue-i18n'
import { useCompactLayout } from '@/composables/useCompactLayout'

defineProps<{ active: number }>()
const open = defineModel<boolean>('open', { default: false })
const { t } = useI18n()
const compact = useCompactLayout()
</script>
<template>
  <div>
    <el-button
      v-if="compact"
      class="filter-toggle"
      :aria-expanded="open"
      data-test="filter-toggle"
      @click="open = !open"
    >
      {{ active ? t('common.filtersActive', { n: active }) : t('common.filters') }}
      <el-icon class="el-icon--right">
        <ArrowUp v-if="open" /><ArrowDown v-else />
      </el-icon>
    </el-button>
    <div v-show="!compact || open">
      <slot />
    </div>
  </div>
</template>
<style scoped>
.filter-toggle { margin-bottom: 12px; }
</style>
