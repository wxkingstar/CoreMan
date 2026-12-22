<script setup lang="ts">
import { useI18n } from 'vue-i18n'
import { ArrowDown, Grid, Warning } from '@element-plus/icons-vue'

const { t } = useI18n()

function revealGuide(event: Event) {
  const details = event.currentTarget as HTMLDetailsElement
  if (details.open && details.closest('.el-dialog')) details.scrollIntoView({ block: 'nearest' })
}

const groups = [
  { chat: 'private', identity: 'member', modes: [
    { silent: false, newSession: null, scene: 'review' },
    { silent: true, newSession: null, scene: 'draft' },
  ] },
  { chat: 'group', identity: 'service', modes: [
    { silent: false, newSession: false, scene: 'investigate' },
    { silent: true, newSession: false, scene: 'supplement' },
    { silent: false, newSession: true, scene: 'notify' },
    { silent: true, newSession: true, scene: 'audit' },
  ] },
  { chat: 'none', identity: 'service', modes: [
    { silent: true, newSession: null, scene: 'writeback' },
  ] },
]
</script>

<template>
  <details
    class="mode-guide"
    @toggle="revealGuide"
  >
    <summary>
      <el-icon><Grid /></el-icon>
      <strong>{{ t('apiModes.title') }}</strong>
      <span class="description">{{ t('apiModes.hint') }}</span>
      <span class="toggle">
        <span class="expand">{{ t('apiModes.expand') }}</span>
        <span class="collapse">{{ t('apiModes.collapse') }}</span>
        <el-icon><ArrowDown /></el-icon>
      </span>
    </summary>
    <div class="inner">
      <div class="matrix">
        <table :aria-label="t('apiModes.title')">
          <thead>
            <tr>
              <th scope="col">
                {{ t('apiModes.destination') }}
              </th>
              <th scope="col">
                <code>silent</code>
              </th>
              <th scope="col">
                <code>new_session</code>
              </th>
              <th scope="col">
                {{ t('apiModes.send') }}
              </th>
              <th scope="col">
                {{ t('apiModes.read') }}
              </th>
              <th scope="col">
                {{ t('apiModes.write') }}
              </th>
              <th
                scope="col"
                class="scene"
              >
                {{ t('apiModes.scene') }}
              </th>
            </tr>
          </thead>
          <tbody
            v-for="group in groups"
            :key="group.chat"
          >
            <tr
              v-for="(mode, i) in group.modes"
              :key="mode.scene"
              :class="{ highlight: mode.silent && mode.newSession === false }"
            >
              <th
                v-if="i === 0"
                scope="rowgroup"
                :rowspan="group.modes.length"
              >
                {{ t('apiModes.' + group.chat) }}
                <small>{{ t('apiModes.' + group.identity) }}</small>
              </th>
              <td><code :class="{ on: mode.silent }">{{ mode.silent }}</code></td>
              <td>
                <span v-if="mode.newSession === null">{{ t('apiModes.omit') }}</span>
                <code
                  v-else
                  :class="{ on: mode.newSession }"
                >{{ mode.newSession }}</code>
              </td>
              <td
                v-for="(yes, column) in [!mode.silent, mode.newSession === false, mode.newSession === false]"
                :key="column"
              >
                <svg
                  viewBox="0 0 16 16"
                  role="img"
                  :class="{ yes }"
                  :aria-label="t(yes ? 'common.yes' : 'common.no')"
                >
                  <title>{{ t(yes ? 'common.yes' : 'common.no') }}</title>
                  <path :d="yes ? 'M2.4 8.1 6.2 12 13.8 4.2' : 'M4 4 12 12M12 4 4 12'" />
                </svg>
              </td>
              <td class="scene">
                {{ t('apiModes.' + mode.scene) }}
                <span
                  v-if="!mode.silent && !mode.newSession"
                  class="default"
                >{{ t('apiModes.default') }}</span>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
      <div class="tip">
        <el-icon><Warning /></el-icon>
        <div><strong>{{ t('apiModes.warning') }}</strong> {{ t('apiModes.isolate') }}</div>
      </div>
      <div class="notes">
        <span>{{ t('apiModes.fallback') }}</span>
        <span>{{ t('apiModes.defaults') }}</span>
        <span>{{ t('apiModes.model') }}</span>
      </div>
    </div>
  </details>
</template>

<style scoped>
.mode-guide { container-type: inline-size; margin: 16px 0; border: 1px solid var(--cm-border); border-radius: 10px; background: var(--cm-surface); color: var(--cm-text); line-height: 1.6; }
summary, .toggle, .tip { display: flex; align-items: center; gap: 8px; }
summary { padding: 15px 18px; list-style: none; cursor: pointer; font-size: 15px; }
summary::-webkit-details-marker { display: none; }
summary .el-icon, .toggle, summary:hover strong { color: var(--el-color-primary); }
.description { margin-left: 6px; color: var(--cm-muted); font-size: 13px; }
.toggle { margin-left: auto; font-size: 13px; gap: 4px; }
details:not([open]) .collapse, details[open] .expand { display: none; }
details[open] .toggle .el-icon { transform: rotate(180deg); }
.inner { padding: 0 18px 14px; }
.matrix { overflow-x: auto; border: 1px solid var(--cm-border); border-radius: 7px; }
table { width: 100%; border-collapse: collapse; font-size: 13px; }
th, td { padding: 8px 10px; text-align: center; vertical-align: middle; }
thead th { font-weight: 500; color: var(--cm-muted); background: var(--cm-bg); }
tbody :is(th,td) { border-top: 1px solid var(--cm-border); }
tbody th { width: 14%; border-right: 1px solid var(--cm-border); }
small { display: block; font-size: 12px; color: var(--cm-muted); font-weight: 400; }
th:first-child, .scene { text-align: left; padding-left: 16px; }
.scene { width: 24%; }
.highlight td { background: color-mix(in srgb, var(--el-color-warning) 7%, var(--cm-surface)); }
.highlight .scene { color: var(--el-color-warning); font-weight: 600; }
code { font: 12.5px ui-monospace, SFMono-Regular, Consolas, monospace; }
td { color: var(--cm-muted); }
td.scene { color: var(--cm-text); }
.on { color: var(--el-color-primary); font-weight: 600; }
.default { margin-left: 6px; padding: 1px 5px; font-size: 11px; border: 1px solid var(--cm-border); border-radius: 4px; color: var(--cm-muted); white-space: nowrap; }
td svg { display: block; margin: auto; width: 16px; height: 16px; fill: none; stroke: color-mix(in srgb, var(--cm-muted) 78%, var(--cm-surface)); stroke-linecap: round; stroke-linejoin: round; stroke-width: 1.8; }
td svg.yes { stroke: var(--el-color-primary); stroke-width: 2.3; }
.tip { align-items: flex-start; margin: 11px 0 7px; font-size: 13px; }
.tip .el-icon { color: var(--el-color-warning); font-size: 16px; margin-top: 2px; }
.notes { display: flex; flex-direction: column; align-items: flex-start; gap: 4px; font-size: 12px; color: var(--cm-muted); }
@container (max-width: 760px) {
  summary { padding: 11px 12px; font-size: 14px; }
  .description, small { display: none; }
  .inner { padding: 0 10px 10px; }
  th, td { padding: 7px 5px; font-size: 12px; }
  th:first-child, .scene { width: auto; padding-left: 6px; }
  code, .tip { font-size: 12px; }
}
@container (max-width: 600px) {
  .scene { display: none; }
  th, td, th:first-child { padding: 8px 2px; line-height: 1.4; text-align: center; text-wrap: balance; }
  th:first-child { min-width: 30px; }
  code { font-size: 11.5px; }
}
</style>
