<script setup lang="ts">
import { useI18n } from 'vue-i18n'
const { t } = useI18n()
</script>

<template>
  <section class="setup-view">
    <h2>{{ t('onboarding.title') }}</h2>
  </section>
</template>
