<script setup lang="ts">
/**
 * 点同意之前要看到的提醒，和飞书卡片上写的一样：员工写的改了什么、哪些没测到（`said`），上次同意之后变了什么、表结构改动、涉及钱和价格、主干构建没过、
 * 复测没通过、
 * 这次先只合并的仓库。
 */
import { computed } from 'vue'
import { useI18n } from 'vue-i18n'
import type { WorkTaskAskMerge, WorkTaskAskRelease } from '@/api/workTasks'

const props = defineProps<{ said?: { changes?: string; untested?: string }
  merge?: WorkTaskAskMerge; release?: WorkTaskAskRelease | WorkTaskAskMerge['release'] }>()
const { t } = useI18n()
const schema = computed(() => props.release?.schema?.prs ?? [])
const lines = computed(() => {
  const { said, merge, release } = props
  const held = merge?.held
  return [
    said?.changes && t('workTasks.askChanges', { text: said.changes }),
    said?.untested && t('workTasks.askUntested', { text: said.untested }),
    merge?.changed && t('workTasks.askChanged', { text: merge.changed }),
    merge?.migrations?.length && t('workTasks.askMigrations', { files: merge.migrations.join('、') }),
    merge?.money && t(held ? 'workTasks.askMoneyOnly' : 'workTasks.askMoney', { note: merge.money }),
    held?.why === 'with' && t('workTasks.askHeld', { repo: held.repo, after: (held.after ?? []).join('、') }),
    held?.why === 'wait' && t('workTasks.askHeldWait', { repo: held.repo, reason: held.wait ?? '' }),
    release?.broken && t('workTasks.askBroken', { note: release.broken.note }),
    release?.retest && t('workTasks.askRetest', { note: release.retest }),
  ].filter((line): line is string => !!line)
})
const unknown = computed(() => [
  props.merge?.migrations_unknown && t('workTasks.askMigrationsUnknown'),
  props.release?.schema?.unknown && t(schema.value.length ? 'workTasks.askSchemaMore' : 'workTasks.askSchemaUnknown'),
].filter((line): line is string => !!line))
</script>

<template>
  <div
    v-if="lines.length || unknown.length || schema.length"
    class="task-ask-warnings"
    data-test="ask-warnings"
  >
    <strong
      v-for="line in lines"
      :key="line"
    >{{ line }}</strong>
    <template v-if="schema.length">
      <strong>{{ t('workTasks.askSchema', { env: release?.env ?? '' }) }}</strong>
      <ul>
        <li
          v-for="pr in schema"
          :key="pr.number"
        >
          <a
            :href="pr.url"
            target="_blank"
            rel="noopener noreferrer"
          >#{{ pr.number }}</a> {{ pr.title }}
        </li>
      </ul>
      <strong>{{ t(release?.migrate ? 'workTasks.askSchemaRun' : 'workTasks.askSchemaByHand') }}</strong>
    </template>
    <span
      v-for="line in unknown"
      :key="line"
      class="muted"
    >{{ line }}</span>
  </div>
</template>

<style scoped>
.task-ask-warnings { flex-basis: 100%; display: flex; flex-direction: column; gap: 2px; font-size: 13px; overflow-wrap: anywhere; }
.task-ask-warnings ul { margin: 0; padding-left: 18px; }
.muted { color: var(--el-text-color-secondary); font-size: 12px; font-weight: normal; }
</style>
