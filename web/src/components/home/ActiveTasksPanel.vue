<script setup lang="ts">
import { computed } from 'vue'
import { useI18n } from 'vue-i18n'
import type { RuntimeTask } from '@/api/types'

/** 首页的正在执行：运行状态页「进行中」的前几条，运行最久的排前面。 */
const props = defineProps<{ tasks: RuntimeTask[]; now: number }>()
const { t, te } = useI18n()
const SHOWN = 8
const sorted = computed(() => [...props.tasks].sort((a, b) => started(a) - started(b)))
function started(task: RuntimeTask) {
  const at = task.started_at ?? task.claimed_at
  return at ? Date.parse(at) : props.now
}
function elapsed(task: RuntimeTask) {
  const minutes = Math.max(0, Math.floor((props.now - started(task)) / 60000))
  return minutes < 60 ? `${minutes}m` : `${Math.floor(minutes / 60)}h ${minutes % 60}m`
}
const kind = (k: string) => te(`bots.activeDialog.kinds.${k}`) ? t(`bots.activeDialog.kinds.${k}`) : k
</script>
<template>
  <section
    class="cm-panel"
    data-test="home-active-tasks"
  >
    <div class="panel-heading">
      <h3>{{ t('home.tasks.title') }} <small>{{ tasks.length }}</small></h3>
      <router-link to="/runtime">
        {{ t('workspace.viewAll') }} →
      </router-link>
    </div>
    <p
      v-if="!tasks.length"
      class="muted"
    >
      {{ t('home.tasks.empty') }}
    </p>
    <div
      v-for="task in sorted.slice(0, SHOWN)"
      :key="task.id"
      class="task-row"
    >
      <router-link
        :to="`/bots/${task.bot_id}`"
        class="bot"
      >
        {{ task.bot_name || task.bot_key || task.bot_id }}
      </router-link>
      <span class="kind">{{ kind(task.kind) }}</span>
      <span
        class="elapsed"
        :class="{ long: now - started(task) > 30 * 60000 }"
      >{{ task.status === 'running' ? elapsed(task) : t('home.tasks.queued') }}</span>
    </div>
    <p
      v-if="tasks.length > SHOWN"
      class="muted"
    >
      <router-link to="/runtime">
        {{ t('home.tasks.more', { n: tasks.length - SHOWN }) }}
      </router-link>
    </p>
  </section>
</template>
<style scoped>
.panel-heading { display: flex; justify-content: space-between; gap: 12px; margin-bottom: 8px; } .panel-heading h3 { margin: 0; } .panel-heading small { color: var(--cm-muted); font-weight: 400; margin-left: 6px; }
.muted { color: var(--cm-muted); font-size: 12px; }
.task-row { display: grid; grid-template-columns: minmax(0, 1fr) auto 64px; gap: 12px; align-items: center; padding: 9px 0; border-top: 1px solid var(--cm-border); font-size: 13px; }
.bot { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.kind { color: var(--cm-muted); font-size: 12px; }
.elapsed { text-align: right; font-variant-numeric: tabular-nums; } .elapsed.long { color: var(--el-color-warning); font-weight: 600; }
</style>
