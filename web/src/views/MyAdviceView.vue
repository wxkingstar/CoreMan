<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { useI18n } from 'vue-i18n'
import { ElMessage } from 'element-plus'
import { CopyDocument, Opportunity, Select } from '@element-plus/icons-vue'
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

// 节奏图：一天一列，一段连续对话一块，高度按条数。最忙的一天占满高度；一条的也看得见。
const rhythm = computed(() => {
  const days = advice.value?.stats.daily ?? []
  const totals = days.map(item => item.segments.reduce((sum, count) => sum + count, 0))
  const top = Math.max(...totals, 1)
  const longest = Math.max(0, ...days.flatMap(item => item.segments))
  let marked = false
  return days.map((item, index) => ({
    day: item.day.slice(5),
    label: item.segments.length
      ? t('advice.dayDetail', { day: item.day.slice(5), segments: item.segments.length, count: totals[index] })
      : t('advice.dayEmpty', { day: item.day.slice(5) }),
    blocks: item.segments.map(count => {
      const mark = longest > 1 && count === longest && !marked
      if (mark) marked = true
      return { height: `${count / top * 100}%`, mark }
    }),
  }))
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
      <div class="hero">
        <p class="period">
          {{ t('advice.period', { since: day(advice.since), until: day(advice.until), finished: minute(advice.finished_at) }) }}
        </p>
        <h2
          v-if="advice.report.headline"
          class="headline"
        >
          {{ advice.report.headline }}
        </h2>
        <p :class="advice.report.headline ? 'summary' : 'headline plain'">
          {{ advice.report.summary }}
        </p>
        <figure
          v-if="rhythm.length"
          data-test="rhythm"
        >
          <figcaption>
            <strong>{{ t('advice.rhythm') }}</strong>
            <span>{{ t('advice.rhythmHint') }}</span>
          </figcaption>
          <ol class="rhythm">
            <li
              v-for="item in rhythm"
              :key="item.day"
              :title="item.label"
            >
              <span class="sr-only">{{ item.label }}</span>
              <span
                class="column"
                aria-hidden="true"
              >
                <i
                  v-for="(block, index) in item.blocks"
                  :key="index"
                  :class="{ mark: block.mark }"
                  :style="{ height: block.height }"
                />
              </span>
              <span
                class="tick"
                aria-hidden="true"
              >{{ item.day }}</span>
            </li>
          </ol>
          <p
            v-if="advice.stats.longest_segment > 1"
            class="legend"
          >
            <i />{{ t('advice.longestMark', { count: advice.stats.longest_segment }) }}
          </p>
        </figure>
      </div>

      <section>
        <h2>{{ t('advice.improvements') }}</h2>
        <div
          v-for="(item, index) in advice.report.improvements"
          :key="index"
          class="improvement"
          :class="{ first: index === 0 }"
          data-test="improvement"
        >
          <span
            v-if="index === 0"
            class="flag"
          >{{ t('advice.first') }}</span>
          <h3>{{ item.title }}</h3>
          <p class="detail">
            {{ item.detail }}
          </p>
          <div
            class="talk"
            :class="{ single: !item.said?.length }"
          >
            <div
              v-if="item.said?.length"
              class="before"
              data-test="said"
            >
              <h4>{{ t('advice.said') }}</h4>
              <p
                v-for="(text, line) in item.said"
                :key="line"
                class="bubble"
              >
                {{ text }}
              </p>
            </div>
            <div class="after">
              <h4>{{ t('advice.tryThis') }}</h4>
              <div class="bubble">
                <p>{{ item.try_this }}</p>
                <button
                  type="button"
                  data-test="copy"
                  @click="copy(item.try_this)"
                >
                  <el-icon><CopyDocument /></el-icon>{{ t('advice.copy') }}
                </button>
              </div>
            </div>
          </div>
        </div>
      </section>

      <div class="pair">
        <section v-if="advice.report.strengths.length">
          <h2>{{ t('advice.strengths') }}</h2>
          <ul class="points good">
            <li
              v-for="(item, index) in advice.report.strengths"
              :key="index"
            >
              <el-icon><Select /></el-icon>
              <div>
                <h3>{{ item.title }}</h3>
                <p>{{ item.detail }}</p>
              </div>
            </li>
          </ul>
        </section>
        <section v-if="advice.report.opportunities.length">
          <h2>{{ t('advice.opportunities') }}</h2>
          <ul class="points">
            <li
              v-for="(item, index) in advice.report.opportunities"
              :key="index"
            >
              <el-icon><Opportunity /></el-icon>
              <div>
                <h3>{{ item.title }}</h3>
                <p>{{ item.detail }}</p>
              </div>
            </li>
          </ul>
        </section>
      </div>

      <section class="evidence">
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
          {{ t('advice.stats.bots') }}：{{ advice.stats.bots.map(bot => `${bot.name} ${t('advice.stats.messagesValue', { count: bot.messages })}`).join('，') }}
        </p>
        <p class="muted">
          {{ t('advice.aiNote') }}
        </p>
      </section>
    </article>
  </section>
</template>

<style scoped>
.advice { max-width: 1040px; margin: 0 auto; line-height: 1.75; overflow-wrap: anywhere; }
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
article { margin-top: 24px; }
h2, h3, h4, p { margin: 0; }
article section { margin-top: 56px; }
article section > h2 { margin-bottom: 20px; font-size: 22px; line-height: 1.4; }

/* 主区：深色底两种主题下都一样，文字和图块颜色写死，对比不随主题变。 */
.hero { padding: 40px 44px 32px; border-radius: 20px; background: #0E4A44; color: #EAF6F3; }
.period { color: #A9D0C9; font-size: 13px; }
.headline { max-width: 20em; margin-top: 14px; color: #FFFFFF; font-size: 38px; font-weight: 700; line-height: 1.32; letter-spacing: -.01em; text-wrap: balance; }
.headline.plain { max-width: 34em; font-size: 21px; font-weight: 600; line-height: 1.65; letter-spacing: 0; text-wrap: auto; }
.summary { max-width: 44em; margin-top: 16px; color: #D3E8E4; font-size: 16px; line-height: 1.8; }
figure { margin: 36px 0 0; }
figcaption { display: flex; flex-wrap: wrap; align-items: baseline; gap: 4px 12px; font-size: 13px; color: #A9D0C9; }
figcaption strong { color: #FFFFFF; font-size: 14px; }
.rhythm { display: grid; grid-auto-flow: column; grid-auto-columns: minmax(0, 1fr); gap: 8px; margin: 18px 0 0; padding: 0; list-style: none; }
.rhythm li { position: relative; min-width: 0; }
.column { display: flex; flex-direction: column-reverse; gap: 2px; height: 132px; border-bottom: 1px solid #3B746D; transform-origin: bottom; animation: rise .7s cubic-bezier(.2, .8, .2, 1) both; }
.column i { flex: 0 1 auto; min-height: 3px; border-radius: 4px; background: #6FBFB2; }
.column i.mark, .legend i { background: #F5B94A; }
.tick { display: block; margin-top: 6px; color: #A9D0C9; font-size: 12px; line-height: 1.4; text-align: center; white-space: nowrap; }
.legend { display: flex; align-items: center; gap: 8px; margin-top: 14px; color: #D3E8E4; font-size: 13px; }
.legend i { width: 12px; height: 12px; border-radius: 4px; }
@keyframes rise { from { transform: scaleY(0); } }
.sr-only { position: absolute; width: 1px; height: 1px; overflow: hidden; clip-path: inset(50%); white-space: nowrap; }

/* 改进点：左边是原来一句句说的，右边是一次说完的，都用聊天气泡。 */
.improvement { padding: 32px 0; border-top: 1px solid var(--el-border-color); }
.improvement h3 { font-size: 19px; line-height: 1.5; }
.improvement.first { padding: 32px 36px 36px; border: 0; border-radius: 20px; background: var(--el-bg-color); box-shadow: var(--cm-shadow); }
.improvement.first + .improvement { margin-top: 8px; border-top: 0; }
.improvement.first h3 { font-size: 26px; line-height: 1.4; }
.flag { display: inline-block; margin-bottom: 12px; padding: 2px 10px; border-radius: 6px; background: #F5B94A; color: #3A2600; font-size: 13px; font-weight: 600; }
.detail { max-width: 46em; margin-top: 8px; font-size: 15px; }
.talk { display: grid; grid-template-columns: minmax(0, 5fr) minmax(0, 7fr); gap: 32px; margin-top: 24px; }
.talk.single { grid-template-columns: minmax(0, 1fr); }
.talk h4 { margin-bottom: 10px; color: var(--el-text-color-secondary); font-size: 13px; font-weight: 600; }
.after h4 { color: var(--el-color-primary); }
.before { display: flex; flex-direction: column; align-items: flex-start; gap: 6px; }
.before h4 { margin-bottom: 4px; }
.before .bubble { max-width: 100%; padding: 6px 14px; border-radius: 14px 14px 14px 4px; background: color-mix(in srgb, var(--cm-muted) 14%, transparent); color: var(--el-text-color-regular); font-size: 14px; }
.after .bubble { padding: 20px 22px 16px; border-radius: 18px 18px 18px 4px; background: var(--el-color-primary-light-9); font-size: 15px; line-height: 1.85; }
.after .bubble p { white-space: pre-wrap; }
.after button { display: inline-flex; align-items: center; gap: 6px; margin-top: 14px; padding: 8px 16px; border: 0; border-radius: 8px; background: #16756B; color: #FFFFFF; font-size: 14px; font-weight: 600; cursor: pointer; }
.after button:hover { background: #105C54; }

.pair { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(360px, 100%), 1fr)); gap: 0 56px; }
.points { display: grid; gap: 22px; margin: 0; padding: 0; list-style: none; }
.points li { display: flex; gap: 14px; }
.points h3 { font-size: 16px; line-height: 1.6; }
.points p { margin-top: 4px; color: var(--el-text-color-secondary); }
.points .el-icon { flex: none; width: 26px; height: 26px; border-radius: 50%; background: #F5B94A; color: #3A2600; font-size: 14px; }
.points.good .el-icon { background: #16756B; color: #FFFFFF; }

dl { display: grid; grid-template-columns: repeat(auto-fit, minmax(130px, 1fr)); gap: 20px; margin: 0 0 20px; }
dt { color: var(--el-text-color-secondary); font-size: 13px; }
dd { margin: 0; font-size: 20px; font-weight: 600; }
.evidence { padding-top: 32px; border-top: 1px solid var(--el-border-color); }
@media (prefers-reduced-motion: reduce) { .column { animation: none; } }
@media (max-width: 767px) {
  .heading { flex-direction: column; gap: 12px; margin-bottom: 12px; }
  article section { margin-top: 40px; }
  .hero { padding: 26px 20px 22px; border-radius: 16px; }
  .headline { font-size: 27px; } .headline.plain { font-size: 18px; }
  .summary { font-size: 15px; }
  .rhythm { gap: 4px; } .column { height: 100px; }
  .rhythm li:nth-child(even) .tick { visibility: hidden; }
  .improvement { padding: 26px 0; }
  .improvement.first { padding: 22px 18px; border-radius: 16px; } .improvement.first h3 { font-size: 21px; }
  .talk { grid-template-columns: minmax(0, 1fr); gap: 20px; }
}
</style>
