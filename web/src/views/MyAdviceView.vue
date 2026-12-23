<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { useI18n } from 'vue-i18n'
import { ElMessage } from 'element-plus'
import { adviceApi, type AdviceState } from '@/api/advice'
import { errorMessage } from '@/utils/errors'
import { formatDateTime } from '@/utils/format'

const POLL_MS = 5000
const { t, te } = useI18n()
const state = ref<AdviceState | null>(null)
const error = ref('')
const busy = ref(false)
let timer: ReturnType<typeof setTimeout> | undefined
let closed = false

const working = computed(() => state.value?.status === 'pending' || state.value?.status === 'running')
const advice = computed(() => state.value?.advice ?? null)
const failure = computed(() => {
  if (state.value?.status !== 'failed') return ''
  const key = `advice.errors.${state.value.error}`
  return t(te(key) ? key : 'advice.errors.failed')
})
const action = computed(() => t(failure.value ? 'advice.retry' : advice.value ? 'advice.regenerate' : 'advice.generate'))
const day = (value: string) => formatDateTime(value).slice(0, 10)
const minute = (value: string) => formatDateTime(value).slice(0, 16)
const facts = computed(() => {
  const stats = advice.value?.stats
  if (!stats) return []
  const fact = (key: string, count: number) => ({ label: t(`advice.stats.${key}`), value: t(`advice.stats.${key}Value`, { count }) })
  const seconds = stats.median_seconds
  return [
    fact('messages', stats.messages),
    fact('activeDays', stats.active_days),
    { label: t('advice.stats.median'), value: seconds < 60 ? t('advice.stats.seconds', { count: seconds }) : t('advice.stats.minutes', { count: Math.round(seconds / 60) }) },
    fact('longest', stats.longest_segment),
    fact('tasks', stats.tasks),
    fact('schedules', stats.schedules),
  ]
})

function schedule() {
  clearTimeout(timer)
  if (!closed && working.value) timer = setTimeout(load, POLL_MS)
}
async function run(action: () => Promise<AdviceState>) {
  busy.value = true
  try { state.value = await action(); error.value = '' }
  catch (e) { error.value = errorMessage(e) }
  finally { busy.value = false; schedule() }
}
const load = () => run(adviceApi.get)
const generate = () => run(adviceApi.request)
async function copy(text: string) {
  try { await navigator.clipboard.writeText(text); ElMessage.success(t('common.copied')) }
  catch { ElMessage.info(t('advice.copyFailed')) }
}
onMounted(load)
onBeforeUnmount(() => { closed = true; clearTimeout(timer) })
</script>

<template>
  <section class="advice">
    <header class="heading">
      <div>
        <h1>{{ t('menu.myAdvice') }}</h1>
        <p v-if="state">
          {{ t('advice.hint', { days: state.days }) }}
        </p>
      </div>
      <el-button
        v-if="state && !working"
        type="primary"
        :loading="busy"
        :disabled="!state.enough || !!state.next_at"
        data-test="generate"
        @click="generate"
      >
        {{ action }}
      </el-button>
    </header>
    <p class="muted">
      {{ t('advice.privacy') }}
    </p>
    <p
      v-if="state?.next_at && !working"
      class="muted"
      data-test="next-at"
    >
      {{ t('advice.nextAt', { time: minute(state.next_at) }) }}
    </p>
    <el-alert
      v-if="error || failure"
      class="notice"
      :title="error || failure"
      type="error"
      :closable="false"
    />
    <el-alert
      v-if="state && !working && !state.enough"
      class="notice"
      :title="t('advice.notEnough', { days: state.days, count: state.min_messages })"
      type="info"
      :closable="false"
      data-test="not-enough"
    />
    <div
      v-if="state && working"
      class="working"
      role="status"
      data-test="working"
    >
      <span class="dot" />
      <div>
        {{ t(state.notify ? 'advice.runningNotify' : 'advice.running') }}
        <div
          v-if="advice"
          class="muted"
        >
          {{ t('advice.updating') }}
        </div>
      </div>
    </div>
    <el-skeleton
      v-if="!state && busy"
      :rows="6"
      animated
    />
    <el-empty
      v-if="state && !advice && !working && !failure && state.enough"
      :description="t('advice.empty')"
    />

    <article
      v-if="advice"
      data-test="report"
    >
      <p class="period muted">
        {{ t('advice.period', { since: day(advice.since), until: day(advice.until), finished: minute(advice.finished_at) }) }}
      </p>
      <p class="summary">
        {{ advice.report.summary }}
      </p>

      <section v-if="advice.report.strengths.length">
        <h2>{{ t('advice.strengths') }}</h2>
        <ul class="points">
          <li
            v-for="(item, index) in advice.report.strengths"
            :key="index"
          >
            <h3>{{ item.title }}</h3>
            <p>{{ item.detail }}</p>
          </li>
        </ul>
      </section>

      <section>
        <h2>{{ t('advice.improvements') }}</h2>
        <div
          v-for="(item, index) in advice.report.improvements"
          :key="index"
          class="improvement"
          data-test="improvement"
        >
          <h3>{{ item.title }}</h3>
          <p>{{ item.detail }}</p>
          <div class="try">
            <div class="try-heading">
              <span>{{ t('advice.tryThis') }}</span>
              <el-button
                size="small"
                data-test="copy"
                @click="copy(item.try_this)"
              >
                {{ t('advice.copy') }}
              </el-button>
            </div>
            <p>{{ item.try_this }}</p>
          </div>
        </div>
      </section>

      <section v-if="advice.report.opportunities.length">
        <h2>{{ t('advice.opportunities') }}</h2>
        <ul class="points">
          <li
            v-for="(item, index) in advice.report.opportunities"
            :key="index"
          >
            <h3>{{ item.title }}</h3>
            <p>{{ item.detail }}</p>
          </li>
        </ul>
      </section>

      <section>
        <h2>{{ t('advice.evidence') }}</h2>
        <dl>
          <div
            v-for="fact in facts"
            :key="fact.label"
          >
            <dt>{{ fact.label }}</dt>
            <dd>{{ fact.value }}</dd>
          </div>
        </dl>
        <p
          v-if="advice.stats.bots.length"
          class="muted"
        >
          {{ t('advice.stats.bots') }}：{{ advice.stats.bots.map(bot => `${bot.name} ${t('advice.stats.messagesValue', { count: bot.messages })}`).join(' · ') }}
        </p>
      </section>
      <p class="muted">
        {{ t('advice.aiNote') }}
      </p>
    </article>
  </section>
</template>

<style scoped>
.advice { max-width: 820px; margin: 0 auto; line-height: 1.75; overflow-wrap: anywhere; }
.heading { display: flex; align-items: flex-start; justify-content: space-between; gap: 24px; }
.heading h1 { margin: 0; }
.heading p { margin: 8px 0 0; color: var(--el-text-color-regular); }
.heading .el-button { flex-shrink: 0; }
.muted { color: var(--el-text-color-secondary); font-size: 13px; }
.notice { margin: 16px 0; }
.working { display: flex; gap: 12px; margin: 20px 0; padding: 16px 20px; border-radius: 12px; background: var(--el-color-primary-light-9); }
.dot { flex: none; width: 8px; height: 8px; margin-top: 10px; border-radius: 50%; background: var(--el-color-primary); animation: pulse 1.6s ease-in-out infinite; }
@keyframes pulse { 50% { opacity: .25; } }
@media (prefers-reduced-motion: reduce) { .dot { animation: none; } }
article { margin-top: 28px; }
.period { margin: 0; }
.summary { margin: 8px 0 0; font-size: 18px; line-height: 1.7; }
h2 { margin: 36px 0 12px; font-size: 18px; }
h3 { margin: 0; font-size: 15px; line-height: 1.6; }
.points { margin: 0; padding: 0; list-style: none; }
.points li { padding: 14px 0; border-top: 1px solid var(--el-border-color-lighter); }
.points li:first-child { padding-top: 0; border-top: 0; }
.points p, .improvement > p { margin: 4px 0 0; color: var(--el-text-color-regular); }
.improvement { padding: 20px; border: 1px solid var(--el-border-color); border-radius: 12px; background: var(--el-bg-color); }
.improvement + .improvement { margin-top: 12px; }
.try { margin-top: 14px; padding: 12px 14px; border-radius: 8px; background: var(--el-fill-color-light); }
.try-heading { display: flex; align-items: center; justify-content: space-between; gap: 12px; color: var(--el-color-primary); font-size: 13px; font-weight: 600; }
.try p { margin: 6px 0 0; white-space: pre-wrap; }
dl { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 16px; margin: 0; }
dt { color: var(--el-text-color-secondary); font-size: 13px; }
dd { margin: 0; font-size: 18px; font-weight: 600; }
@media (max-width: 767px) {
  .heading { flex-direction: column; gap: 12px; margin-bottom: 12px; }
  .improvement { padding: 16px; }
  dl { grid-template-columns: repeat(2, minmax(0, 1fr)); }
}
</style>
