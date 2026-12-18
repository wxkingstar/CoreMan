<script setup lang="ts">
import { computed } from 'vue'
import QuotaBar from './QuotaBar.vue'
import type { quotaWindows } from '@/utils/runtimeTelemetry'

const props = defineProps<{ windows: ReturnType<typeof quotaWindows> }>()
const shown = computed(() => [...props.windows].reverse().filter(w => w.pct !== null && !['not_applicable', 'unsupported'].includes(w.state)))
</script>

<template>
  <div
    v-if="shown.length"
    class="compact-quota"
    data-test="compact-quota"
  >
    <QuotaBar
      v-for="w in shown"
      :key="w.label"
      :label="w.label"
      :pct="w.pct"
      :resets-at="w.resetsAt"
      :state="w.state"
      compact
    />
  </div>
</template>

<style scoped>
.compact-quota { display: flex; gap: 10px; max-width: 360px; font-size: 12px; line-height: 1.6; white-space: nowrap; }
</style>
