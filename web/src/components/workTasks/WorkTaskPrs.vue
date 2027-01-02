<script setup lang="ts">
/** 这件事的 PR 和分支：右栏的一张卡。状态用实心色块加各自的图标，开着的在前；多的先收起来。 */
import { computed, ref } from 'vue'
import { useI18n } from 'vue-i18n'
import { CopyDocument } from '@element-plus/icons-vue'
import { ElMessage } from 'element-plus'
import type { WorkTaskPr } from '@/api/workTasks'
import { formatClock, formatDateTime } from '@/utils/format'

const SHOWN = 4
const props = defineProps<{ prs: WorkTaskPr[] }>()
const { t } = useI18n()
const all = ref(false)
const shown = computed(() => (all.value ? props.prs : props.prs.slice(0, SHOWN)))
const counts = computed(() => (['open', 'merged', 'closed'] as const)
  .map(state => ({ state, n: props.prs.filter(pr => pr.state === state).length }))
  .filter(one => one.n))
const ICONS = {
  open: 'M4 5.8v4.4M12 10.2V7a3 3 0 0 0-3-3H7.4M9.2 2.2 7.4 4l1.8 1.8',
  merged: 'M4 5.8v4.4M4 5.8C4.4 7.6 6.4 8 10.2 8',
  closed: 'M4 5.8v4.4M12 10.2V7.4M10.4 2.4l3.2 3.2M13.6 2.4l-3.2 3.2',
} as const
/** 合并、关掉之后分支多半已经删了，只有开着的才给链接。 */
const branchUrl = (pr: WorkTaskPr) =>
  `${pr.url.replace(/\/pull\/.*$/, '')}/tree/${pr.branch.split('/').map(encodeURIComponent).join('/')}`
async function copy(branch: string): Promise<void> {
  try { await navigator.clipboard.writeText(branch); ElMessage.success(t('common.copied')) }
  catch { ElMessage.info(t('skillEditor.copyManually')) }
}
</script>

<template>
  <section data-test="work-task-prs">
    <div class="head">
      <h4>{{ t('workTasks.prs') }}</h4>
      <span
        v-for="one in counts"
        :key="one.state"
        class="count"
        :class="one.state"
      >{{ one.n }} {{ t(`workTasks.prStates.${one.state}`) }}</span>
    </div>
    <ul class="prs">
      <li
        v-for="pr in shown"
        :key="pr.url"
        :class="pr.state"
        :data-state="pr.state"
      >
        <div class="line">
          <span class="state"><svg
            viewBox="0 0 16 16"
            aria-hidden="true"
          >
            <circle
              cx="4"
              cy="4"
              r="1.8"
            />
            <circle
              cx="4"
              cy="12"
              r="1.8"
            />
            <circle
              cx="12"
              :cy="pr.state === 'merged' ? 8 : 12"
              r="1.8"
            />
            <path :d="ICONS[pr.state]" />
          </svg>{{ t(`workTasks.prStates.${pr.state}`) }}</span>
          <a
            class="name"
            :href="pr.url"
            target="_blank"
            rel="noopener noreferrer"
          >{{ pr.name }}</a>
          <time
            v-if="pr.at"
            :datetime="pr.at"
            :title="formatDateTime(pr.at)"
          >{{ formatClock(pr.at) }}</time>
        </div>
        <div
          v-if="pr.branch"
          class="branch"
        >
          <a
            v-if="pr.state === 'open'"
            :href="branchUrl(pr)"
            target="_blank"
            rel="noopener noreferrer"
          ><code>{{ pr.branch }}</code></a>
          <code v-else>{{ pr.branch }}</code>
          <el-button
            link
            size="small"
            :icon="CopyDocument"
            :title="t('workTasks.copyBranch')"
            :aria-label="t('workTasks.copyBranch')"
            data-test="copy-branch"
            @click="copy(pr.branch)"
          />
        </div>
      </li>
    </ul>
    <el-button
      v-if="prs.length > SHOWN"
      class="more"
      link
      type="primary"
      size="small"
      data-test="all-prs"
      @click="all = !all"
    >
      {{ all ? t('workTasks.prsLess') : t('workTasks.prsMore', { n: prs.length - SHOWN }) }}
    </el-button>
  </section>
</template>

<style scoped>
/* 三种状态各一个颜色：开着绿、合并了紫、关掉了红；整行左边的色条和标签同色，扫一眼就分得开。 */
.open { --pr: #1a7f37; --pr-soft: #e6f6ea; }
.merged { --pr: #7c3aed; --pr-soft: #f3edff; }
.closed { --pr: #c9303e; --pr-soft: #fdecee; }
html.dark .open { --pr: #2ea043; --pr-soft: #1b4a2a; }
html.dark .merged { --pr: #8b5cf6; --pr-soft: #43327a; }
html.dark .closed { --pr: #d9485a; --pr-soft: #652a35; }
.head { display: flex; flex-wrap: wrap; align-items: center; gap: 6px 8px; }
.head h4 { margin: 0 auto 0 0; font-size: 15px; line-height: 1.6; font-weight: 600; }
.count { padding: 0 8px; border-radius: 999px; background: var(--pr-soft); color: var(--pr); font-size: 12px; line-height: 20px; font-weight: 600; }
html.dark .count { color: var(--el-text-color-primary); }
.prs { display: flex; flex-direction: column; gap: 8px; margin: 0; padding: 0; list-style: none; }
.prs li { padding: 8px 12px; border-left: 3px solid var(--pr); border-radius: 6px; background: var(--el-fill-color-light); }
.prs li.closed .name { color: var(--el-text-color-secondary); text-decoration: line-through; }
.line { display: flex; align-items: center; gap: 10px; min-width: 0; }
.state { display: inline-flex; flex-shrink: 0; align-items: center; gap: 4px; padding: 0 8px 0 6px; border-radius: 999px; background: var(--pr); color: #fff; font-size: 12px; line-height: 22px; font-weight: 600; }
.state svg { width: 14px; height: 14px; fill: none; stroke: currentcolor; stroke-width: 1.6; stroke-linecap: round; stroke-linejoin: round; }
.name { min-width: 0; overflow-wrap: anywhere; color: var(--el-text-color-primary); font-size: 14px; font-weight: 600; text-decoration: none; }
.name:hover, .branch a:hover { text-decoration: underline; }
.line time { flex-shrink: 0; margin-left: auto; color: var(--el-text-color-secondary); font-size: 12px; }
.branch { display: flex; align-items: center; gap: 4px; margin-top: 4px; min-width: 0; color: var(--el-text-color-secondary); font-size: 12px; }
.branch a { min-width: 0; color: var(--el-color-primary); text-decoration: none; }
.branch code { overflow-wrap: anywhere; }
.branch .el-button { flex-shrink: 0; height: 20px; min-height: 20px; padding: 0 4px; }
.more { align-self: flex-start; }
</style>
