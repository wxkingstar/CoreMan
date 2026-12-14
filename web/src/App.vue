<script setup lang="ts">
import en from 'element-plus/es/locale/lang/en'
import ja from 'element-plus/es/locale/lang/ja'
import zhCn from 'element-plus/es/locale/lang/zh-cn'
import { computed } from 'vue'
import { useI18n } from 'vue-i18n'
import TaskJumpDialog from '@/components/TaskJumpDialog.vue'
import { useAuthStore } from '@/stores/auth'

const { locale } = useI18n()
const auth = useAuthStore()
const elLocale = computed(() => (locale.value === 'en' ? en : locale.value === 'ja' ? ja : zhCn))


</script>

<template>
  <el-config-provider :locale="elLocale">
    <router-view />
    <TaskJumpDialog v-if="auth.user" />
  </el-config-provider>
</template>
