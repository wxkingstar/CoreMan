<script setup lang="ts">
import { useI18n } from 'vue-i18n'
import SystemBatchesPanel from '@/views/SystemBatchesPanel.vue'

const { t } = useI18n()
</script>

<template>
  <section>
    <header class="cm-page-header">
      <h2>{{ t('menu.batches') }}</h2>
      <p class="cm-page-intro">
        {{ t('workspace.intro.batches') }}
      </p>
    </header>
    <SystemBatchesPanel />
  </section>
</template>

<style scoped>
/* 手机上不显示页面说明，首屏留给列表（与「对话日志」一致）。 */
@media (max-width: 767px) { .cm-page-intro { display: none; } }
</style>
