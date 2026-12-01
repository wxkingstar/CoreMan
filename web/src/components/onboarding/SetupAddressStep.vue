<script setup lang="ts">
import { computed } from 'vue'
import { useI18n } from 'vue-i18n'
import type { OnboardingStatus } from '@/api/onboarding'

/** 引导第 1 步：浏览器地址与平台配置的访问地址是否一致。不一致只提示，不阻塞后续步骤。 */
const props = defineProps<{ status: OnboardingStatus | null }>()
const { t } = useI18n()

const origin = window.location.origin
const configured = computed(() => (props.status?.public_base_url ?? '').replace(/\/$/, ''))
const matches = computed(() => configured.value === origin)
const isLocal = ['localhost', '127.0.0.1'].includes(window.location.hostname)
</script>

<template>
  <el-card
    class="step"
    shadow="never"
  >
    <template #header>
      <span class="step-title">1. {{ t('onboarding.address.title') }}</span>
      <el-tag
        :type="matches ? 'success' : 'warning'"
        size="small"
      >
        {{ matches ? t('onboarding.done') : t('onboarding.pending') }}
      </el-tag>
    </template>
    <template v-if="status">
      <p v-if="matches">
        {{ t('onboarding.address.ok', { url: configured }) }}
      </p>
      <template v-else>
        <el-alert
          type="warning"
          :closable="false"
          :title="t('onboarding.address.mismatch', { browser: origin, url: configured })"
        />
        <p
          v-if="status.deployment === 'quickstart'"
          class="hint"
        >
          {{ t('onboarding.address.quickstartFix') }}
        </p>
      </template>
      <p
        v-if="isLocal"
        class="hint"
      >
        {{ t('onboarding.address.localhost') }}
      </p>
    </template>
  </el-card>
</template>
