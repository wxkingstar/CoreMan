<script setup lang="ts">
/**
 * 「这次会一起上线哪些 PR」：平台发卡前查的，点同意前看得到带上了什么（回滚时是会撤下的）。
 * `besides`：在合并卡上，除了要合并的还有哪些。
 */
import { computed } from 'vue'
import { useI18n } from 'vue-i18n'
import type { WorkTaskReleasePlan } from '@/api/workTasks'

const props = defineProps<{ plan: WorkTaskReleasePlan; besides?: boolean }>()
const { t } = useI18n()
const unknown = computed(() => props.plan.error || props.plan.unknown)
const groups = computed(() => {
  const { count = 0, others_count: others = 0, rolled_back_count: back = 0, rolled_back_commits: gone, prs, rolled_back: removed } = props.plan
  const found = []
  if (gone) found.push({ head: t('workTasks.releasePlanGone', { n: gone }), prs: [] })
  if (back) {
    const key = count || others ? 'workTasks.releasePlanMissing' : 'workTasks.releasePlanRollback'
    found.push({ head: t(key, { n: back }), prs: removed ?? [] })
  }
  if (count) {
    found.push({ head: t(props.besides ? 'workTasks.mergePlanPrs' : 'workTasks.releasePlanPrs', { n: count }), prs: prs ?? [] })
  } else if (!back && !others && !gone) {
    found.push({ head: t(props.besides ? 'workTasks.mergePlanNone' : 'workTasks.releasePlanNone'), prs: [] })
  }
  return found
})
</script>

<template>
  <div
    class="task-ask-plan"
    data-test="ask-release-plan"
  >
    <span
      v-if="unknown"
      class="muted"
    >{{ t('workTasks.releasePlanUnknown', { reason: unknown }) }}</span>
    <template v-else>
      <span
        v-if="plan.online && plan.target"
        class="muted"
      >{{ plan.online }} → {{ plan.target }}</span>
      <template
        v-for="group in groups"
        :key="group.head"
      >
        <strong>{{ group.head }}</strong>
        <ul v-if="group.prs.length">
          <li
            v-for="pr in group.prs"
            :key="pr.number"
          >
            <a
              v-if="pr.url"
              :href="pr.url"
              target="_blank"
              rel="noopener noreferrer"
            >#{{ pr.number }}</a>
            <span v-else>#{{ pr.number }}</span>
            {{ pr.title }}<span
              v-if="pr.by"
              class="muted"
            >（{{ pr.by }}）</span>
            <strong v-if="pr.untested">{{ t('workTasks.releasePlanUntested') }}</strong>
          </li>
        </ul>
      </template>
      <span v-if="plan.others_count">{{ t('workTasks.releasePlanOthers', { n: plan.others_count, commits: (plan.others ?? []).slice(0, 5).join('、') }) }}</span>
      <span
        v-if="plan.incomplete"
        class="muted"
      >{{ t('workTasks.releasePlanIncomplete') }}</span>
      <span
        v-if="plan.unrecorded"
        class="muted"
      >{{ t('workTasks.releasePlanUnrecorded') }}</span>
    </template>
  </div>
</template>

<style scoped>
.task-ask-plan { flex-basis: 100%; display: flex; flex-direction: column; gap: 2px; font-size: 13px; }
.task-ask-plan ul { margin: 0; padding-left: 18px; }
.muted { color: var(--el-text-color-secondary); font-size: 12px; font-weight: normal; }
</style>
