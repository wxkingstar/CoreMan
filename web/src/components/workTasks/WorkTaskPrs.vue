<script setup lang="ts">
/** 这件事的 PR 和分支，一个一行：开着的在前；多的先收起来。 */
import { computed, ref } from 'vue'
import { useI18n } from 'vue-i18n'
import type { WorkTaskPr } from '@/api/workTasks'

const SHOWN = 3
const props = defineProps<{ prs: WorkTaskPr[] }>()
const { t } = useI18n()
const all = ref(false)
const shown = computed(() => (all.value ? props.prs : props.prs.slice(0, SHOWN)))
const TONE = { open: 'success', merged: 'primary', closed: 'info' } as const
/** 合并、关掉之后分支多半已经删了，只有开着的才给链接。 */
const branchUrl = (pr: WorkTaskPr) =>
  `${pr.url.replace(/\/pull\/.*$/, '')}/tree/${pr.branch.split('/').map(encodeURIComponent).join('/')}`
</script>

<template>
  <ul
    class="prs"
    data-test="work-task-prs"
  >
    <li
      v-for="pr in shown"
      :key="pr.url"
    >
      <el-tag
        size="small"
        :type="TONE[pr.state]"
        effect="plain"
        disable-transitions
      >
        {{ t(`workTasks.prStates.${pr.state}`) }}
      </el-tag>
      <a
        :href="pr.url"
        target="_blank"
        rel="noopener noreferrer"
      >{{ pr.name }}</a>
      <span
        v-if="pr.branch"
        class="branch"
      ><span>{{ t('workTasks.branch') }}</span>
        <a
          v-if="pr.state === 'open'"
          :href="branchUrl(pr)"
          target="_blank"
          rel="noopener noreferrer"
        ><code>{{ pr.branch }}</code></a>
        <code v-else>{{ pr.branch }}</code>
      </span>
    </li>
    <li v-if="prs.length > SHOWN">
      <el-button
        link
        type="primary"
        size="small"
        data-test="all-prs"
        @click="all = !all"
      >
        {{ all ? t('workTasks.prsLess') : t('workTasks.prsMore', { n: prs.length - SHOWN }) }}
      </el-button>
    </li>
  </ul>
</template>

<style scoped>
.prs { display: flex; flex-direction: column; gap: 4px; margin: 0; padding: 0; list-style: none; font-size: 13px; }
.prs li { display: flex; flex-wrap: wrap; align-items: center; gap: 4px 8px; min-width: 0; }
.prs a { color: var(--el-color-primary); text-decoration: none; }
.prs a:hover { text-decoration: underline; }
.branch { display: inline-flex; flex-wrap: wrap; gap: 0 6px; min-width: 0; color: var(--el-text-color-secondary); }
.branch code { overflow-wrap: anywhere; font-size: 12px; }
</style>
