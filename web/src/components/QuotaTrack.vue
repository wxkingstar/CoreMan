<script setup lang="ts">
import { pctColor } from '@/utils/format'

defineProps<{ pct: number; elapsed: number | null }>()
</script>

<template>
  <span
    class="quota-track"
    aria-hidden="true"
  >
    <span
      class="fill"
      :style="{ width: `${Math.min(100, Math.max(0, pct))}%`, background: pctColor(pct) }"
    />
    <span
      v-if="elapsed !== null"
      class="quota-marker"
      :style="{ left: `${elapsed}%` }"
    />
  </span>
</template>

<style scoped>
.quota-track { display: block; position: relative; height: 5px; border-radius: 3px; background: var(--el-border-color-lighter); }
.fill { display: block; height: 100%; border-radius: inherit; }
.quota-marker {
  position: absolute;
  top: -2px;
  bottom: -2px;
  width: 1px;
  opacity: .7;
  transform: translateX(-50%);
  border-radius: 1px;
  background: var(--el-text-color-primary);
  box-shadow: 0 0 0 1px var(--el-bg-color);
}
</style>
