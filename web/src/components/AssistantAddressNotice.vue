<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { useI18n } from 'vue-i18n'
import { auth as authApi } from '@/api/admin'
import { useAuthStore } from '@/stores/auth'

/** 平台的访问地址不是 https 域名时个人助理用不了平台工具：只提示能改地址的平台管理员，不拦着开通。 */
const { t } = useI18n()
const auth = useAuthStore()
const show = ref(false)
onMounted(async () => {
  if (auth.user?.role !== 'platform_admin') return
  try { show.value = (await authApi.providers()).assistant_unreachable ?? false }
  catch { /* 取不到就不提示 */ }
})
</script>
<template>
  <el-alert
    v-if="show"
    class="notice"
    data-test="assistant-address-notice"
    type="warning"
    :closable="false"
    :title="t('assistant.admin.addressNotice')"
  />
</template>
<style scoped>
.notice { margin-bottom: 16px; }
</style>
