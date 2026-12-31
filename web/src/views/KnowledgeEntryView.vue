<script setup lang="ts">
import { computed } from 'vue'
import { useAuthStore } from '@/stores/auth'
import KnowledgeBrowseView from '@/views/KnowledgeBrowseView.vue'
import KnowledgeView from '@/views/KnowledgeView.vue'

/** 知识库：管理员看设置和全部内容，其他成员只浏览、报错。 */
const auth = useAuthStore()
const manages = computed(() => ['ai_committee', 'platform_admin'].includes(auth.user?.role ?? ''))
</script>

<template>
  <KnowledgeView v-if="manages" />
  <KnowledgeBrowseView v-else />
</template>
