<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import type { RuntimeTask } from '@/api/types'

/** 首页的正在执行：运行状态页「进行中」的前几条，运行最久的排前面。 */
const props = defineProps<{ tasks: RuntimeTask[]; now: number }>()
const { t, te } = useI18n()
const SHOWN = 8
const LONG_MS = 30 * 60000

const elapsedOffset = ref(0)
let tickTimer: ReturnType<typeof setInterval> | undefined
watch(() => props.now, () => { elapsedOffset.value = 0 })
onMounted(() => {
  tickTimer = setInterval(() => { elapsedOffset.value += 15000 }, 15000)
})
onUnmounted(() => { if (tickTimer) clearInterval(tickTimer) })

const currentNow = computed(() => props.now + elapsedOffset.value)
const sorted = computed(() => [...props.tasks].sort((a, b) => started(a) - started(b)))
const visible = computed(() => sorted.value.slice(0, SHOWN))

function started(task: RuntimeTask) {
  const at = task.started_at ?? task.claimed_at
  return at ? Date.parse(at) : currentNow.value
}
function elapsedMs(task: RuntimeTask) {
  return Math.max(0, currentNow.value - started(task))
}
function isLong(task: RuntimeTask) {
  return task.status === 'running' && elapsedMs(task) > LONG_MS
}
function elapsed(task: RuntimeTask) {
  const minutes = Math.floor(elapsedMs(task) / 60000)
  return minutes < 60 ? `${minutes}m` : `${Math.floor(minutes / 60)}h ${minutes % 60}m`
}

const displayName = (task: RuntimeTask) => task.bot_name || task.bot_key || task.bot_id
function avatarChar(task: RuntimeTask) {
  const name = displayName(task).trim()
  const parts = name.split(/[-_/\s]+/).filter(Boolean)
  const target = parts.length > 1 ? parts[parts.length - 1] : name
  const ch = Array.from(target)[0] ?? '?'
  return /[a-z]/.test(ch) ? ch.toUpperCase() : ch
}

type VisualState = 'running' | 'waiting' | 'queued' | 'long' | 'canceling'
function stateOf(task: RuntimeTask): VisualState {
  if (task.cancel_requested_at) return 'canceling'
  if (task.status !== 'running') return 'queued'
  if (isLong(task)) return 'long'
  if (task.kind === 'background_watch') return 'waiting'
  return 'running'
}

const kind = (k: string) => te(`bots.activeDialog.kinds.${k}`) ? t(`bots.activeDialog.kinds.${k}`) : k
function kindTone(k: string) {
  if (k === 'chat') return 'chat'
  if (k === 'background_watch') return 'wait'
  if (k === 'cron_run') return 'cron'
  if (k === 'assistant_subtask') return 'subtask'
  return 'other'
}

const hasActiveRunning = computed(() => props.tasks.some(tk => tk.status === 'running' && tk.kind !== 'background_watch'))
const summaryParts = computed(() => {
  let running = 0, waiting = 0, queued = 0
  for (const task of props.tasks) {
    if (task.status !== 'running') queued++
    else if (task.kind === 'background_watch') waiting++
    else running++
  }
  const parts: string[] = []
  if (running) parts.push(t('home.tasks.runningCount', { n: running }))
  if (waiting) parts.push(t('home.tasks.waitingCount', { n: waiting }))
  if (queued) parts.push(t('home.tasks.queuedCount', { n: queued }))
  return parts
})

const peakMs = computed(() => Math.max(60000, ...visible.value.filter(tk => tk.status === 'running').map(elapsedMs)))
function barWidth(task: RuntimeTask) {
  if (task.status !== 'running') return '0%'
  return `${Math.max(12, Math.min(100, Math.round(elapsedMs(task) / peakMs.value * 100)))}%`
}
</script>
<template>
  <section
    class="cm-panel active-tasks-panel"
    data-test="home-active-tasks"
  >
    <div class="panel-heading">
      <div class="heading-main">
        <span
          class="live-dot"
          :class="{ live: hasActiveRunning, idle: !tasks.length }"
          aria-hidden="true"
        />
        <h3>{{ t('home.tasks.title') }}</h3>
        <span
          class="count-badge"
          :class="{ empty: !tasks.length }"
        >{{ tasks.length }}</span>
        <span
          v-if="summaryParts.length"
          class="summary-meta"
        >{{ summaryParts.join(' · ') }}</span>
      </div>
      <router-link
        to="/runtime"
        class="view-all"
      >
        {{ t('workspace.viewAll') }} →
      </router-link>
    </div>

    <div
      v-if="!tasks.length"
      class="empty-state"
    >
      <svg
        class="empty-icon"
        viewBox="0 0 20 20"
        fill="none"
        aria-hidden="true"
      >
        <circle
          cx="10"
          cy="10"
          r="7.5"
          stroke="currentColor"
          stroke-width="1.4"
        />
        <path
          d="M7 10.2 9.1 12.2 13.2 8"
          stroke="currentColor"
          stroke-width="1.5"
          stroke-linecap="round"
          stroke-linejoin="round"
        />
      </svg>
      <span>{{ t('home.tasks.empty') }}</span>
    </div>

    <div
      v-else
      class="task-list"
    >
      <router-link
        v-for="task in visible"
        :key="task.id"
        :to="`/bots/${task.bot_id}`"
        class="task-row"
        :class="`is-${stateOf(task)}`"
      >
        <div class="who">
          <span
            class="avatar"
            aria-hidden="true"
          >
            <span class="avatar-char">{{ avatarChar(task) }}</span>
            <span
              class="status-dot"
              :class="`state-${stateOf(task)}`"
            />
          </span>
          <span class="identity">
            <span class="bot">{{ displayName(task) }}</span>
            <span
              v-if="task.cancel_requested_at"
              class="meta-tag canceling"
            >{{ t('home.tasks.canceling') }}</span>
            <span
              v-else-if="task.claimed_by"
              class="meta"
            >{{ task.claimed_by }}</span>
          </span>
        </div>

        <span
          class="kind-pill"
          :class="`tone-${kindTone(task.kind)}`"
        >
          <svg
            v-if="task.kind === 'chat'"
            viewBox="0 0 16 16"
            fill="none"
            aria-hidden="true"
          >
            <path
              d="M3 4.5A2.5 2.5 0 0 1 5.5 2h5A2.5 2.5 0 0 1 13 4.5v4A2.5 2.5 0 0 1 10.5 11H7l-2.8 2.2A.4.4 0 0 1 3.5 12.9V11A2.5 2.5 0 0 1 3 9.5v-5Z"
              stroke="currentColor"
              stroke-width="1.35"
              stroke-linejoin="round"
            />
          </svg>
          <svg
            v-else-if="task.kind === 'background_watch'"
            viewBox="0 0 16 16"
            fill="none"
            aria-hidden="true"
          >
            <circle
              cx="8"
              cy="8"
              r="5.5"
              stroke="currentColor"
              stroke-width="1.35"
            />
            <path
              d="M8 5.2V8l2 1.4"
              stroke="currentColor"
              stroke-width="1.35"
              stroke-linecap="round"
              stroke-linejoin="round"
            />
          </svg>
          <svg
            v-else-if="task.kind === 'cron_run'"
            viewBox="0 0 16 16"
            fill="none"
            aria-hidden="true"
          >
            <path
              d="M12.5 8a4.5 4.5 0 1 1-1.3-3.2M12.5 3.5v2.2h-2.2"
              stroke="currentColor"
              stroke-width="1.35"
              stroke-linecap="round"
              stroke-linejoin="round"
            />
          </svg>
          <svg
            v-else
            viewBox="0 0 16 16"
            fill="none"
            aria-hidden="true"
          >
            <circle
              cx="8"
              cy="8"
              r="2.6"
              fill="currentColor"
            />
          </svg>
          <span class="kind">{{ kind(task.kind) }}</span>
        </span>

        <div
          class="bar"
          :class="{ queued: task.status !== 'running' }"
          aria-hidden="true"
        >
          <i
            :class="`state-${stateOf(task)}`"
            :style="{ width: barWidth(task) }"
          />
        </div>

        <div class="tail">
          <span
            class="elapsed"
            :class="{ long: isLong(task), queued: task.status !== 'running' }"
          >{{ task.status === 'running' ? elapsed(task) : t('home.tasks.queued') }}</span>
          <span
            class="chevron"
            aria-hidden="true"
          >›</span>
        </div>
      </router-link>
    </div>

    <p
      v-if="tasks.length > SHOWN"
      class="more-row"
    >
      <router-link to="/runtime">
        {{ t('home.tasks.more', { n: tasks.length - SHOWN }) }}
      </router-link>
    </p>
  </section>
</template>
<style scoped>
.panel-heading { display: flex; justify-content: space-between; align-items: center; gap: 12px; margin-bottom: 12px; }
.heading-main { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; min-width: 0; }
.panel-heading h3 { margin: 0; }
.view-all { flex-shrink: 0; font-size: 13px; }

.live-dot { position: relative; width: 8px; height: 8px; border-radius: 50%; background: var(--cm-muted); flex-shrink: 0; }
.live-dot.idle { opacity: .45; }
.live-dot.live { background: var(--el-color-primary); }
.live-dot.live::after {
  content: '';
  position: absolute;
  inset: -4px;
  border-radius: 50%;
  background: var(--el-color-primary);
  opacity: .32;
  animation: cm-task-pulse 2.2s ease-out infinite;
}

.count-badge {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  min-width: 22px;
  height: 20px;
  padding: 0 7px;
  border-radius: 999px;
  background: var(--cm-brand-soft);
  color: var(--el-color-primary);
  font-size: 12px;
  font-weight: 600;
  font-variant-numeric: tabular-nums;
}
.count-badge.empty { background: var(--cm-bg); color: var(--cm-muted); }
.summary-meta { color: var(--cm-muted); font-size: 12px; margin-left: 2px; }

.empty-state {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 14px 12px;
  border-radius: 8px;
  background: var(--cm-bg);
  color: var(--cm-muted);
  font-size: 13px;
}
.empty-icon { width: 18px; height: 18px; flex-shrink: 0; opacity: .75; }

.task-list { display: flex; flex-direction: column; }
.task-row {
  display: grid;
  grid-template-columns: minmax(0, 1.55fr) auto minmax(56px, 0.9fr) auto;
  gap: 12px;
  align-items: center;
  margin: 0 -8px;
  padding: 9px 8px;
  border-top: 1px solid var(--cm-border);
  border-radius: 8px;
  color: var(--cm-text);
  font-size: 13px;
  transition: background-color .16s ease, border-color .16s ease;
}
.task-row:hover {
  text-decoration: none;
  background: var(--cm-brand-soft);
  border-top-color: transparent;
}
.task-row:hover + .task-row { border-top-color: transparent; }

.who { display: flex; align-items: center; gap: 10px; min-width: 0; }
.avatar {
  position: relative;
  width: 28px;
  height: 28px;
  border-radius: 8px;
  display: grid;
  place-items: center;
  background: var(--cm-brand-soft);
  color: var(--el-color-primary);
  font-size: 12px;
  font-weight: 600;
  flex-shrink: 0;
}
.is-waiting .avatar, .is-queued .avatar { background: var(--cm-bg); color: var(--cm-muted); }
.is-long .avatar { background: color-mix(in srgb, var(--el-color-warning) 14%, transparent); color: var(--el-color-warning); }
.is-canceling .avatar { background: color-mix(in srgb, var(--el-color-danger) 14%, transparent); color: var(--el-color-danger); }

.status-dot {
  position: absolute;
  right: -2px;
  bottom: -2px;
  width: 9px;
  height: 9px;
  border-radius: 50%;
  border: 2px solid var(--cm-surface);
  background: var(--el-color-primary);
}
.status-dot.state-waiting { background: var(--cm-muted); }
.status-dot.state-queued { background: var(--cm-surface); box-shadow: inset 0 0 0 1.5px var(--cm-muted); }
.status-dot.state-long { background: var(--el-color-warning); }
.status-dot.state-canceling { background: var(--el-color-danger); }

.identity { display: flex; align-items: baseline; gap: 8px; min-width: 0; flex-wrap: nowrap; }
.bot {
  font-weight: 500;
  color: var(--cm-text);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  transition: color .16s ease;
}
.task-row:hover .bot { color: var(--el-color-primary); }
.meta {
  color: var(--cm-muted);
  font-size: 11.5px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  flex-shrink: 1;
}
.meta-tag.canceling {
  padding: 1px 6px;
  border-radius: 4px;
  font-size: 11px;
  font-weight: 500;
  background: color-mix(in srgb, var(--el-color-danger) 12%, transparent);
  color: var(--el-color-danger);
  flex-shrink: 0;
}

.kind-pill {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 2px 8px;
  border-radius: 999px;
  font-size: 11.5px;
  line-height: 1.5;
  white-space: nowrap;
  justify-self: start;
}
.kind-pill svg { width: 12px; height: 12px; flex-shrink: 0; }
.kind-pill.tone-chat { background: var(--cm-brand-soft); color: var(--el-color-primary); }
.kind-pill.tone-wait { background: var(--cm-bg); color: var(--cm-muted); }
.kind-pill.tone-cron { background: color-mix(in srgb, #2563EB 11%, transparent); color: #2563EB; }
.kind-pill.tone-subtask { background: color-mix(in srgb, #7C3AED 11%, transparent); color: #7C3AED; }
.kind-pill.tone-other { background: var(--cm-bg); color: var(--cm-muted); }
:global(html.dark .kind-pill.tone-cron) { color: #7FB2FF; }
:global(html.dark .kind-pill.tone-subtask) { color: #B99BFF; }

.bar {
  height: 6px;
  border-radius: 999px;
  background: var(--cm-border);
  overflow: hidden;
}
.bar.queued {
  background: repeating-linear-gradient(90deg, var(--cm-border) 0 4px, transparent 4px 8px);
}
.bar i {
  display: block;
  height: 100%;
  border-radius: 999px;
  background: linear-gradient(90deg, var(--el-color-primary-light-3), var(--el-color-primary));
  transition: width .3s ease;
}
.bar i.state-waiting { background: color-mix(in srgb, var(--cm-muted) 55%, transparent); }
.bar i.state-long { background: var(--el-color-warning); }
.bar i.state-canceling { background: var(--el-color-danger); }

.tail { display: flex; align-items: center; justify-content: flex-end; gap: 6px; min-width: 56px; }
.elapsed {
  text-align: right;
  font-weight: 500;
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}
.elapsed.queued { color: var(--cm-muted); font-weight: 400; font-size: 12px; }
.elapsed.long { color: var(--el-color-warning); font-weight: 600; }
.chevron {
  color: var(--cm-muted);
  font-size: 15px;
  line-height: 1;
  opacity: .45;
  transform: translateX(0);
  transition: opacity .16s ease, transform .16s ease, color .16s ease;
}
.task-row:hover .chevron { opacity: 1; color: var(--el-color-primary); transform: translateX(2px); }

.more-row { margin: 10px 0 0; font-size: 12px; color: var(--cm-muted); }

@keyframes cm-task-pulse {
  0% { transform: scale(.85); opacity: .45; }
  70% { transform: scale(1.75); opacity: 0; }
  100% { transform: scale(1.75); opacity: 0; }
}

@media (max-width: 767px) {
  .summary-meta { display: none; }
  .task-row {
    grid-template-columns: minmax(0, 1fr) auto;
    row-gap: 6px;
  }
  .who { grid-column: 1 / -1; }
  .bar { display: none; }
  .tail { justify-self: end; }
}
</style>
