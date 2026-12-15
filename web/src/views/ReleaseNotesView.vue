<script setup lang="ts">
import { computed, ref } from 'vue'
import { useI18n } from 'vue-i18n'
import { Search } from '@element-plus/icons-vue'
import { RELEASE_NOTES, versionsOf, type ChangeArea, type ChangeType, type ReleaseDay } from '@/content/releaseNotes'

const { t, locale } = useI18n()
const REPO = 'https://github.com/wxkingstar/CoreMan'
const TYPES: ChangeType[] = ['new', 'improved', 'fixed']
const AREAS: ChangeArea[] = ['feishu', 'wecom', 'runtime', 'skills', 'systems', 'assistant', 'tasks', 'console', 'platform']

const type = ref<ChangeType | ''>('')
const area = ref<ChangeArea | ''>('')
const keyword = ref('')

const totals = computed(() => {
  const items = RELEASE_NOTES.flatMap(day => day.items)
  return {
    days: RELEASE_NOTES.length,
    new: items.filter(item => item.type === 'new').length,
    improved: items.filter(item => item.type === 'improved').length,
    fixed: items.filter(item => item.type === 'fixed').length,
    since: RELEASE_NOTES[RELEASE_NOTES.length - 1]?.date ?? '',
  }
})

// 每天的补丁版本号是推算的，不写在记录里；写明 version 的那天（版本发布）另有样式
const versions = versionsOf(RELEASE_NOTES)

const filtered = computed<ReleaseDay[]>(() => {
  const word = keyword.value.trim().toLowerCase()
  return RELEASE_NOTES.map(day => ({
    ...day,
    items: day.items.filter(item =>
      (!type.value || item.type === type.value)
      && (!area.value || item.area === area.value)
      && (!word || item.text.toLowerCase().includes(word) || day.title.toLowerCase().includes(word) || item.prs?.some(pr => `#${pr}` === word || String(pr) === word))),
  })).filter(day => day.items.length)
})

const months = computed(() => {
  const groups: { month: string, days: ReleaseDay[] }[] = []
  for (const day of filtered.value) {
    const month = day.date.slice(0, 7)
    const last = groups[groups.length - 1]
    if (last?.month === month) last.days.push(day)
    else groups.push({ month, days: [day] })
  }
  return groups
})

function localDate(offsetDays = 0) {
  const date = new Date(Date.now() - offsetDays * 86_400_000)
  return `${date.getFullYear()}-${String(date.getMonth() + 1).padStart(2, '0')}-${String(date.getDate()).padStart(2, '0')}`
}
function relative(date: string) {
  if (date === localDate()) return t('releaseNotes.today')
  if (date === localDate(1)) return t('releaseNotes.yesterday')
  return ''
}
function weekday(date: string) {
  return new Date(`${date}T12:00:00`).toLocaleDateString(locale.value, { weekday: 'short' })
}
function monthLabel(month: string) {
  return new Date(`${month}-15T12:00:00`).toLocaleDateString(locale.value, { year: 'numeric', month: 'long' })
}
function reset() { type.value = ''; area.value = ''; keyword.value = '' }
</script>

<template>
  <section class="release-notes">
    <header class="cm-page-header">
      <h2>{{ t('menu.releaseNotes') }}</h2>
      <p class="cm-page-intro">
        {{ t('releaseNotes.intro') }}
      </p>
    </header>

    <div class="summary">
      <div class="stat">
        <strong>{{ totals.days }}</strong><span>{{ t('releaseNotes.days') }}</span>
      </div>
      <div
        v-for="kind in TYPES"
        :key="kind"
        class="stat"
        :class="kind"
      >
        <strong>{{ totals[kind] }}</strong><span>{{ t('releaseNotes.types.' + kind) }}</span>
      </div>
      <div class="stat">
        <strong class="since">{{ totals.since }}</strong><span>{{ t('releaseNotes.since') }}</span>
      </div>
    </div>

    <div class="filters">
      <el-radio-group
        v-model="type"
        :aria-label="t('releaseNotes.type')"
      >
        <el-radio-button value="">
          {{ t('releaseNotes.all') }}
        </el-radio-button>
        <el-radio-button
          v-for="kind in TYPES"
          :key="kind"
          :value="kind"
        >
          {{ t('releaseNotes.types.' + kind) }}
        </el-radio-button>
      </el-radio-group>
      <el-select
        v-model="area"
        clearable
        :placeholder="t('releaseNotes.allAreas')"
        :aria-label="t('releaseNotes.area')"
        class="area-select"
      >
        <el-option
          v-for="key in AREAS"
          :key="key"
          :label="t('releaseNotes.areas.' + key)"
          :value="key"
        />
      </el-select>
      <el-input
        v-model="keyword"
        clearable
        :prefix-icon="Search"
        :placeholder="t('releaseNotes.search')"
        :aria-label="t('releaseNotes.search')"
        class="search"
      />
    </div>

    <p
      v-if="locale !== 'zh'"
      class="language-note"
    >
      {{ t('releaseNotes.languageNote') }}
    </p>

    <div
      v-if="!months.length"
      class="empty"
    >
      <p>{{ t('releaseNotes.empty') }}</p>
      <el-button @click="reset">
        {{ t('releaseNotes.reset') }}
      </el-button>
    </div>

    <section
      v-for="group in months"
      :key="group.month"
      class="month"
    >
      <h3 class="month-title">
        {{ monthLabel(group.month) }}
      </h3>
      <ol class="timeline">
        <li
          v-for="day in group.days"
          :key="day.date"
          class="day"
          :class="{ release: day.version }"
          :data-test="'day-' + day.date"
        >
          <div class="day-date">
            <time :datetime="day.date">{{ day.date.slice(5) }}</time>
            <span>{{ weekday(day.date) }}</span>
            <em v-if="relative(day.date)">{{ relative(day.date) }}</em>
          </div>
          <div class="day-card">
            <header>
              <el-tag
                v-if="day.version || versions.get(day.date)"
                :effect="day.version ? 'dark' : 'plain'"
                size="small"
              >
                {{ day.version || versions.get(day.date) }}
              </el-tag>
              <h4>{{ day.title }}</h4>
            </header>
            <ul>
              <li
                v-for="(item, index) in day.items"
                :key="index"
              >
                <span
                  class="badge"
                  :class="item.type"
                >{{ t('releaseNotes.types.' + item.type) }}</span>
                <span class="area">{{ t('releaseNotes.areas.' + item.area) }}</span>
                <span class="text">{{ item.text }}</span>
                <span
                  v-if="item.prs?.length"
                  class="prs"
                >
                  <a
                    v-for="pr in item.prs"
                    :key="pr"
                    :href="`${REPO}/pull/${pr}`"
                    target="_blank"
                    rel="noopener noreferrer"
                  >#{{ pr }}</a>
                </span>
              </li>
            </ul>
          </div>
        </li>
      </ol>
    </section>
  </section>
</template>

<style scoped>
.release-notes { max-width: 1080px; }
.summary { display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); gap: 12px; margin-bottom: 20px; }
.stat { background: var(--cm-surface); border: 1px solid var(--cm-border); border-radius: 10px; padding: 14px 16px; display: flex; flex-direction: column; gap: 2px; }
.stat strong { font-size: 26px; line-height: 1.2; font-variant-numeric: tabular-nums; }
.stat strong.since { font-size: 18px; line-height: 31px; white-space: nowrap; }
.stat span { color: var(--cm-muted); font-size: 12px; }
.stat.new strong { color: var(--el-color-primary); }
.stat.improved strong { color: var(--el-color-warning); }
.stat.fixed strong { color: var(--el-color-danger); }
.filters { display: flex; flex-wrap: wrap; gap: 12px; align-items: center; margin-bottom: 20px; }
.area-select { width: 160px; }
.search { width: 260px; max-width: 100%; }
.language-note { color: var(--cm-muted); font-size: 12px; margin: -8px 0 16px; }
.empty { text-align: center; padding: 48px 0; color: var(--cm-muted); }
.month { margin-bottom: 8px; }
.month-title { position: sticky; top: 0; z-index: 1; margin: 0; padding: 10px 0; font-size: 15px; background: var(--cm-bg); }
.timeline { list-style: none; margin: 0 0 16px; padding: 0; }
.day { display: grid; grid-template-columns: 92px minmax(0, 1fr); gap: 0 20px; position: relative; padding-bottom: 16px; }
.day::before { content: ''; position: absolute; left: 101px; top: 14px; bottom: -2px; width: 2px; background: var(--cm-border); }
.day:last-child::before { bottom: 16px; }
.day::after { content: ''; position: absolute; left: 97px; top: 10px; width: 10px; height: 10px; border-radius: 50%; background: var(--cm-surface); border: 2px solid var(--el-color-primary); }
.day.release::after { background: var(--el-color-primary); }
.day-date { text-align: right; padding-top: 2px; display: flex; flex-direction: column; line-height: 1.4; }
.day-date time { font-weight: 600; font-size: 15px; font-variant-numeric: tabular-nums; }
.day-date span { color: var(--cm-muted); font-size: 12px; }
.day-date em { font-style: normal; font-size: 12px; color: var(--el-color-primary); font-weight: 600; }
.day-card { margin-left: 16px; background: var(--cm-surface); border: 1px solid var(--cm-border); border-radius: 10px; padding: 14px 18px; }
.day.release .day-card { border-color: var(--el-color-primary-light-5); box-shadow: var(--cm-shadow); }
.day-card header { display: flex; align-items: center; gap: 8px; margin-bottom: 8px; }
.day-card h4 { margin: 0; font-size: 15px; line-height: 1.5; }
.day-card ul { list-style: none; margin: 0; padding: 0; display: flex; flex-direction: column; gap: 8px; }
.day-card li { line-height: 1.7; font-size: 13.5px; }
.badge { display: inline-block; font-size: 11px; line-height: 18px; padding: 0 6px; border-radius: 4px; margin-right: 6px; font-weight: 600; vertical-align: 1px; }
.badge.new { color: var(--el-color-primary); background: var(--el-color-primary-light-9); }
.badge.improved { color: var(--el-color-warning); background: color-mix(in srgb, var(--el-color-warning) 14%, transparent); }
.badge.fixed { color: var(--el-color-danger); background: color-mix(in srgb, var(--el-color-danger) 12%, transparent); }
.area { color: var(--cm-muted); font-size: 12px; margin-right: 6px; }
.area::after { content: '·'; margin-left: 6px; }
.prs { margin-left: 6px; }
.prs a { font-size: 12px; margin-right: 6px; color: var(--cm-muted); white-space: nowrap; }
.prs a:hover { color: var(--el-color-primary); }
@media (max-width: 720px) {
  .summary { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .stat:last-child { grid-column: 1 / -1; }
  .day { grid-template-columns: minmax(0, 1fr); }
  .day::before, .day::after { display: none; }
  .day-date { flex-direction: row; gap: 8px; text-align: left; align-items: baseline; margin-bottom: 6px; }
  .day-card { margin-left: 0; }
  .area-select, .search { width: 100%; }
}
</style>
