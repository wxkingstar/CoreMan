<script setup lang="ts">
/**
 * 任务里的一个人或 AI 员工：AI 员工名字后面跟一个小图标，指上去（手机上点一下）提示这是 AI。
 * `chip`：嵌在一句话里时画成小胶囊，图标在前（真人有头像用真实头像、没有是人形，AI 员工是机器人），一眼看出是谁。
 */
import { ref, watch } from 'vue'
import { useI18n } from 'vue-i18n'

const props = defineProps<{ actor: { type: string; name: string } | null; empty?: string; chip?: boolean; avatar?: string }>()
const { t } = useI18n()
// 头像加载失败时退回人形图标。
const broken = ref(false)
watch(() => props.avatar, () => { broken.value = false })
</script>

<template>
  <span
    v-if="actor"
    class="task-actor"
    :class="{ chip, bot: actor.type === 'bot' }"
    :data-test="chip ? 'person-chip' : undefined"
  ><img
    v-if="chip && actor.type !== 'bot' && avatar && !broken"
    class="person-avatar"
    :src="avatar"
    alt=""
    referrerpolicy="no-referrer"
    loading="lazy"
    data-test="person-avatar"
    @error="broken = true"
  ><svg
    v-else-if="chip && actor.type !== 'bot'"
    class="person-mark"
    viewBox="0 0 16 16"
    aria-hidden="true"
    data-test="person-mark"
  >
    <!-- 人形：头和肩。 -->
    <circle
      cx="8"
      cy="5.2"
      r="2.9"
    />
    <path d="M2.6 14.2c.5-2.9 2.7-4.6 5.4-4.6s4.9 1.7 5.4 4.6" />
  </svg><template v-if="!chip">{{ actor.name }}</template><el-tooltip
    v-if="actor.type === 'bot'"
    :content="t('workTasks.aiHint')"
    placement="top"
  >
    <svg
      class="ai-mark"
      viewBox="0 0 16 16"
      role="img"
      :aria-label="t('workTasks.aiHint')"
      tabindex="0"
      data-test="ai-mark"
    >
      <!-- 机器人头：天线、圆角方脸、两只眼睛、嘴、两侧耳朵。 -->
      <circle
        class="solid"
        cx="8"
        cy="1.7"
        r="1"
      />
      <path d="M8 2.6v1.9M1.4 7.6v2.4M14.6 7.6v2.4M6.2 10.9h3.6" />
      <rect
        x="3"
        y="4.5"
        width="10"
        height="8.7"
        rx="2.4"
      />
      <circle
        class="solid"
        cx="6"
        cy="8.2"
        r="1.1"
      />
      <circle
        class="solid"
        cx="10"
        cy="8.2"
        r="1.1"
      />
    </svg>
  </el-tooltip><template v-if="chip">{{ actor.name }}</template></span>
  <span v-else>{{ empty ?? t('workTasks.unassigned') }}</span>
</template>

<style scoped>
.task-actor { display: inline-flex; align-items: center; gap: 4px; }
.ai-mark {
  width: 1.15em; height: 1.15em; flex-shrink: 0; cursor: help; outline-offset: 1px;
  fill: none; stroke: var(--el-color-primary); stroke-width: 1.4; stroke-linecap: round; stroke-linejoin: round;
}
.ai-mark .solid { fill: var(--el-color-primary); stroke: none; }
.task-actor.chip {
  gap: 3px; margin: 0 2px; padding: 0 7px 0 5px; border-radius: 999px; vertical-align: baseline;
  line-height: 1.5; font-weight: 500; color: var(--el-color-success-dark-2);
  background: var(--el-color-success-light-9); box-shadow: inset 0 0 0 1px var(--el-color-success-light-7);
}
.task-actor.chip.bot {
  color: var(--el-color-primary-dark-2);
  background: var(--el-color-primary-light-9); box-shadow: inset 0 0 0 1px var(--el-color-primary-light-7);
}
.chip .ai-mark { width: 1.05em; height: 1.05em; }
.chip:has(.person-avatar) { padding-left: 2px; }
.person-avatar { width: 1.25em; height: 1.25em; flex-shrink: 0; border-radius: 50%; object-fit: cover; }
.person-mark {
  width: 1.05em; height: 1.05em; flex-shrink: 0;
  fill: none; stroke: currentcolor; stroke-width: 1.5; stroke-linecap: round;
}
</style>
