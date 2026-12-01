<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import type { OnboardingBot, OnboardingLastTurn } from '@/api/onboarding'

/** 引导第 4 步：告诉使用者去哪找到员工、发什么；最近一轮失败时给出原因。now 由页面轮询时刷新。 */
const props = defineProps<{ done: boolean; bot: OnboardingBot | null; botDone: boolean; last: OnboardingLastTurn | null; now: number }>()
const { t } = useI18n()

const FIVE_MINUTES = 5 * 60 * 1000
const FAILED = new Set(['error', 'timeout', 'failed'])
const botDoneAt = ref<number | null>(null)
watch(() => props.botDone, (ok) => { if (ok && botDoneAt.value === null) botDoneAt.value = Date.now() }, { immediate: true })
const failedReason = computed(() => {
  const last = props.last
  if (props.done || !last || !FAILED.has(last.status)) return ''
  return last.error_message ?? last.error_code ?? last.status
})
// 回复做完了但还没送到聊天里：飞书要另调开放接口发卡片，被拒（例如 21001 不发令牌）时用户收不到。
const delivery = computed(() => (props.done ? null : props.last?.delivery ?? null))
const deliveryFailed = computed(() => (delivery.value?.state === 'failed' ? delivery.value.error ?? '' : null))
const tokenDenied = computed(() => (deliveryFailed.value ?? '').includes('21001'))
const noMessage = computed(() => !props.done && !props.last && botDoneAt.value !== null && props.now - botDoneAt.value > FIVE_MINUTES)
</script>

<template>
  <el-card
    class="step"
    shadow="never"
  >
    <template #header>
      <span class="step-title">4. {{ t('onboarding.message.title') }}</span>
      <el-tag
        :type="done ? 'success' : 'info'"
        size="small"
      >
        {{ done ? t('onboarding.done') : t('onboarding.pending') }}
      </el-tag>
    </template>
    <template v-if="botDone && bot && !done">
      <p>{{ t(bot.platform === 'wecom' ? 'onboarding.message.wecom' : 'onboarding.message.feishu', { name: bot.name }) }}</p>
      <blockquote class="sample">
        {{ t('onboarding.message.sample') }}
      </blockquote>
      <el-alert
        v-if="deliveryFailed !== null"
        type="error"
        :closable="false"
        data-test="delivery-failed"
        :title="t('onboarding.message.deliveryFailed', { reason: deliveryFailed || '-' })"
      >
        <p v-if="tokenDenied">
          {{ t('onboarding.message.tokenDenied') }}
        </p>
      </el-alert>
      <p
        v-else-if="delivery?.state === 'sending'"
        class="muted"
        data-test="delivery-sending"
      >
        {{ t('onboarding.message.sending') }}
      </p>
      <el-alert
        v-else-if="failedReason"
        type="error"
        :closable="false"
        :title="t('onboarding.message.failed', { reason: failedReason })"
      >
        <router-link to="/chat-logs">
          {{ t('onboarding.message.logs') }}
        </router-link>
      </el-alert>
      <el-alert
        v-else-if="noMessage"
        type="warning"
        :closable="false"
        :title="t('onboarding.message.noMessage')"
      />
      <p
        v-else
        class="muted"
      >
        {{ t('onboarding.message.waiting') }}
      </p>
    </template>
  </el-card>
</template>
