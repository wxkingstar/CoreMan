<script setup lang="ts">
/**
 * 待选择事项：一个问题、几个选项按钮，最后固定「其他」。要写理由的选项和「其他」点了先出输入框。
 * 派给他做的事一直留着「已完成」，结果说明可以不写。飞书卡片上同时有一份，哪边先回答哪边生效。一次问好几条（items）时每条点一个选项、可写备注，
 * 默认选中推荐的，一起提交。
 */
import { computed, ref } from 'vue'
import { useI18n } from 'vue-i18n'
import { ElMessage } from 'element-plus'
import { workTasks, type AssigneeIn, type FollowUpPick, type WorkTaskAsk, type WorkTaskAskMerge, type WorkTaskDetail } from '@/api/workTasks'
import { errorMessage } from '@/utils/errors'
import { formatClock } from '@/utils/format'
import MarkdownContent from '@/components/MarkdownContent.vue'
import AssigneePicker from './AssigneePicker.vue'
import FollowUpPicks from './FollowUpPicks.vue'
import WorkTaskAskWarnings from './WorkTaskAskWarnings.vue'
import WorkTaskReleasePlan from './WorkTaskReleasePlan.vue'
import { confirmClose } from './confirmClose'

const props = defineProps<{ code: string; ask: WorkTaskAsk; onBehalf?: boolean; compact?: boolean
  /** 点「已完成」会一并叫停的子任务，先让人确认。 */
  running?: { code: string; title: string }[] }>()
const emit = defineEmits<{ answered: [detail: WorkTaskDetail] }>()
const { t } = useI18n()
const picked = ref('')
const text = ref('')
const busy = ref(false)
const items = computed(() => props.ask.items ?? [])
const picks = ref<Record<string, string>>(
  Object.fromEntries(items.value.map(item => [item.key, item.recommended])),
)
const notes = ref<Record<string, string>>({})
// 验收卡上的后续清单：没动过的按「做」算。
const follow = ref<Record<string, FollowUpPick>>({})
const options = computed(() => [
  // 逐条作答的提交按钮单独放在条目下面。
  ...props.ask.options.filter(o => o.key !== 'items'),
  ...(props.ask.other ? [{ key: 'other', label: props.ask.other_label || t('workTasks.other') }] : []),
])
const needsText = computed(() => props.ask.needs_text.includes(picked.value))
const needsAssignee = computed(() => !!props.ask.needs_assignee?.includes(picked.value))
const assignee = ref<AssigneeIn | null>(null)
// 飞书卡片上选不了人，点「转给别人」「改派」带着选项打开任务页：直接展开那一项。
const preset = new URLSearchParams(window.location.search).get('answer') ?? ''
if (!props.compact && props.ask.needs_assignee?.includes(preset) && props.ask.options.some(o => o.key === preset)) {
  picked.value = preset
}
// 派给他做的事：输入框一直在，点「已完成」时写了什么就带上什么。
const resultBox = computed(() => !props.compact && !picked.value && props.ask.options.some(o => o.key === 'done'))
function pick(option: string): void {
  // 已经在结果框里写了的，改点「不该我做」「有话要问」时留着。
  if (!resultBox.value) text.value = ''
  picked.value = option
  assignee.value = null
}

// 任务页上展示背景全文：一行一段，行首的短标题（「这次变了什么：」）加粗，网址可点。
// 列表里的紧凑卡仍用截断的那一行。
type Piece = { text: string } | { url: string }
const URL = /(https?:\/\/[^\s，。；、）)》」｜|]+)/
const LABEL = /^([^：:\s/][^：:/]{0,13})[：:](?!\/)/
function pieces(text: string): Piece[] {
  return text.split(URL).flatMap((s, i) => (!s ? [] : [i % 2 === 1 ? { url: s } : { text: s }]))
}
// 合并卡、发布卡：一张卡可能问几个 PR、几个仓库，按要做的顺序一个一段。
const merges = computed(() => props.ask.merge ? [props.ask.merge, ...(props.ask.merge.more ?? [])] : [])
const releases = computed(() => props.ask.release ? [props.ask.release, ...(props.ask.release.more ?? [])] : [])
const several = computed(() => merges.value.length > 1 || releases.value.length > 1)
// 仓库名；同一个仓库有几个 PR 的带上编号（web#12）。
const prNames = computed(() => {
  const found = merges.value.map(m => /github\.com\/[^/]+\/([^/]+)\/pull\/(\d+)/.exec(m.pr_url))
  return found.map(pr => pr && found.filter(one => one?.[1] === pr[1]).length > 1 ? `${pr[1]}#${pr[2]}` : pr?.[1] ?? '')
})
// 登记的最后一个环境写明是正式环境。
function envName(release: { env: string; last?: boolean }): string {
  return release.last ? t('workTasks.envLive', { env: release.env }) : release.env
}
function mergeThen(merge: WorkTaskAskMerge): string {
  if (merge.into) return t('workTasks.mergeInto', { branch: merge.into })
  if (!merge.release) return t('workTasks.repoMergeOnly')
  return t(merge.merged ? 'workTasks.repoMerged' : 'workTasks.repoShip', { env: envName(merge.release) })
}
// 仓库登记了发布步骤：点同意之后平台接着做什么；不是合进主干的写明不会上线。
const shipNote = computed(() => {
  const { merge } = props.ask
  if (merges.value.length > 1) {
    if (!merges.value.some(m => m.release)) return t('workTasks.shipMergeOnly')
    return t(merges.value.some(m => m.release?.verify) ? 'workTasks.shipMergeAllVerify' : 'workTasks.shipMergeAll')
  }
  if (merge?.into) return t('workTasks.mergeInto', { branch: merge.into })
  if (merge?.release) return t(merge.release.verify ? 'workTasks.shipMergeVerify' : 'workTasks.shipMerge', { env: envName(merge.release) })
  if (merge || !releases.value.length || !releases.value.every(r => r.workflow)) return ''
  return t(several.value ? 'workTasks.shipReleaseAll' : 'workTasks.shipRelease')
})

// 开头几句：要你做什么、你点了之后会怎样、为什么找你。合并、发布的「点了之后」用下面本地化的那句。
const guide = computed(() => {
  const { todo, then, why } = props.ask.guide ?? {}
  return [
    { label: t('workTasks.stepTodo'), text: todo },
    { label: t('workTasks.guideThen'), text: shipNote.value ? '' : then },
    { label: t('workTasks.guideWhy'), text: why },
  ].filter(line => line.text)
})

// 请人批准的方案：点同意之前逐项看清，列表里的紧凑卡也显示；他自己做的列方案和要他做什么、去哪做。
const proposal = computed(() => {
  const p = props.ask.proposal
  if (!p) {
    const { doing, steps } = props.ask
    return [
      { label: t('workTasks.planAction'), text: doing?.action },
      { label: t('workTasks.planImpact'), text: doing?.impact },
      { label: t('workTasks.planVerify'), text: doing?.verify },
      { label: t('workTasks.planRollback'), text: doing?.rollback },
      { label: t('workTasks.stepWhere'), text: steps?.where },
    ].filter(line => line.text)
  }
  return [
    { label: t('workTasks.planAction'), text: p.action },
    { label: t('workTasks.planBot'), text: t('workTasks.planBotAs', { name: p.bot_name }) },
    { label: t('workTasks.planImpact'), text: p.impact },
    { label: t('workTasks.planVerify'), text: p.verify },
    { label: t('workTasks.planRollback'), text: p.rollback },
  ]
})

// AI 员工交付的事：哪天自动通过，或为什么先不自动通过。
const autoPass = computed(() => {
  const { auto_pass_at: at, held } = props.ask
  if (!at) return ''
  return held ? t('workTasks.autoPassHeld', { reason: held }) : t('workTasks.autoPass', { at: formatClock(at) })
})

function acceptedBy(merge: WorkTaskAskMerge): string {
  return (merge.accepted ?? []).map(one => `${one.who} ${formatClock(one.at)}`).join('、')
}

const contextLines = computed(() => {
  if (props.compact || !props.ask.context_full) return []
  return props.ask.context_full
    .split('\n')
    .map(line => line.trim())
    .filter(Boolean)
    .map(line => {
      const label = LABEL.exec(line)?.[0] ?? ''
      return { label, pieces: pieces(line.slice(label.length)) }
    })
})

async function submitItems(): Promise<void> {
  busy.value = true
  try {
    const detail = await workTasks.answer(props.code, {
      ask_id: props.ask.id,
      option: 'items',
      text: text.value.trim(),
      picks: picks.value,
      notes: Object.fromEntries(Object.entries(notes.value).filter(([, v]) => v.trim())),
    })
    text.value = ''
    emit('answered', detail)
  } catch (e) {
    ElMessage.error(errorMessage(e))
  } finally {
    busy.value = false
  }
}

async function submit(option: string): Promise<void> {
  if (busy.value) return
  const asks = props.ask.needs_text.includes(option) || props.ask.needs_assignee?.includes(option)
  if (asks && picked.value !== option) {
    pick(option)
    return
  }
  busy.value = true
  try {
    // 点了这件事就结束的：下面没结束的会一并取消，先让他看到是哪几件。
    if ((props.ask.closes ?? ['done']).includes(option) && !(await confirmClose(props.running ?? [], t))) return
    const detail = await workTasks.answer(props.code, {
      ask_id: props.ask.id,
      option,
      text: text.value.trim(),
      ...(option === 'pass' && Object.keys(follow.value).length ? { picks: follow.value } : {}),
      ...(assignee.value && needsAssignee.value ? { assignee: assignee.value } : {}),
    })
    picked.value = ''
    text.value = ''
    emit('answered', detail)
  } catch (e) {
    ElMessage.error(errorMessage(e))
  } finally {
    busy.value = false
  }
}
</script>

<template>
  <div
    class="task-ask"
    :class="{ compact }"
    data-test="work-task-ask"
    @click.stop
  >
    <div class="task-ask-question">
      {{ ask.question }}
      <span
        v-if="onBehalf"
        class="muted"
      >（{{ t('workTasks.onBehalf', { name: ask.to?.name ?? '' }) }}）</span>
    </div>
    <div
      v-if="ask.replaces"
      data-test="ask-replaces"
    >
      {{ t('workTasks.askReplaces', { codes: ask.replaces.codes.join('、'), note: ask.replaces.note }) }}
      <span
        v-if="ask.replaces.same.length"
        class="muted"
      >{{ t('workTasks.askSame', { items: ask.replaces.same.join('、') }) }}</span>
    </div>
    <div
      v-if="ask.said"
      class="task-ask-said"
      data-test="ask-said"
    >
      {{ ask.said }}
    </div>
    <div
      v-if="ask.noted"
      class="muted"
      data-test="ask-noted"
    >
      {{ t('workTasks.askNoted', { text: ask.noted }) }}
    </div>
    <dl
      v-if="guide.length"
      class="task-ask-proposal"
      data-test="ask-guide"
    >
      <template
        v-for="line in guide"
        :key="line.label"
      >
        <dt>{{ line.label }}</dt>
        <dd>{{ line.text }}</dd>
      </template>
    </dl>
    <div
      v-else-if="ask.why"
      class="muted"
    >
      {{ ask.why }}
    </div>
    <MarkdownContent
      v-if="ask.body && !compact"
      :content="ask.body"
      data-test="ask-body"
    />
    <div
      v-if="ask.follow?.length"
      class="task-ask-said"
      data-test="ask-follow"
    >
      <strong>{{ t('workTasks.askFollow') }}</strong>
      <FollowUpPicks
        v-model="follow"
        :items="ask.follow"
        :disabled="busy"
      />
      <span class="muted">{{ t('workTasks.askFollowNote') }}</span>
    </div>
    <div
      v-if="autoPass"
      class="muted"
      data-test="ask-auto-pass"
    >
      {{ autoPass }}
    </div>
    <div
      v-if="ask.received_at"
      class="muted"
      data-test="ask-received"
    >
      {{ t('workTasks.askReceived', { at: formatClock(ask.received_at) }) }}
    </div>
    <div
      v-if="ask.auto_close_at"
      class="muted"
      data-test="ask-auto-close"
    >
      {{ t('workTasks.askAutoClose', { at: formatClock(ask.auto_close_at) }) }}
    </div>
    <dl
      v-if="proposal.length"
      class="task-ask-proposal"
      data-test="ask-proposal"
    >
      <template
        v-for="line in proposal"
        :key="line.label"
      >
        <dt>{{ line.label }}</dt>
        <dd>{{ line.text }}</dd>
      </template>
    </dl>
    <dl
      v-if="ask.watch?.length"
      class="task-ask-proposal"
      data-test="ask-watch"
    >
      <template
        v-for="line in ask.watch"
        :key="line.label"
      >
        <dt>{{ line.label }}</dt>
        <dd>{{ line.text }}</dd>
      </template>
    </dl>
    <div
      v-if="ask.proposal?.writes?.length"
      class="task-ask-writes"
      data-test="ask-proposal-writes"
    >
      {{ ask.proposal.writes.join('\n') }}
    </div>
    <div
      v-if="ask.human_only"
      class="task-ask-said"
      data-test="ask-human-only"
    >
      {{ t('workTasks.humanOnly', { reason: ask.human_only }) }}
    </div>
    <WorkTaskAskWarnings
      v-if="ask.acceptance"
      :said="ask"
    />
    <ol
      v-if="ask.checks?.length && !compact"
      class="task-ask-checks"
      data-test="ask-checks"
    >
      <li
        v-for="(check, n) in ask.checks"
        :key="n"
      >
        <a
          v-if="check.url"
          :href="check.url"
          target="_blank"
          rel="noopener noreferrer"
        >{{ check.open }}</a>
        <template v-else>
          {{ check.open }}
        </template>
        → {{ check.expect }}
      </li>
    </ol>
    <div
      v-if="contextLines.length"
      class="task-ask-context"
      data-test="ask-context-full"
    >
      <p
        v-for="(line, i) in contextLines"
        :key="i"
      >
        <strong v-if="line.label">{{ line.label }}</strong>
        <template
          v-for="(piece, j) in line.pieces"
          :key="j"
        >
          <a
            v-if="'url' in piece"
            :href="piece.url"
            target="_blank"
            rel="noopener noreferrer"
          >{{ piece.url }}</a>
          <template v-else>
            {{ piece.text }}
          </template>
        </template>
      </p>
    </div>
    <div
      v-else-if="ask.context"
      class="muted"
    >
      {{ t('workTasks.askContext') }}{{ ask.context }}
    </div>
    <div
      v-if="ask.merge"
      class="task-ask-merge"
      data-test="ask-merge"
    >
      <span>{{ several ? t('workTasks.mergeRepos', { n: merges.length }) : t('workTasks.mergeFirst') }}</span>
      <div
        v-for="(merge, n) in merges"
        :key="merge.pr_url"
        class="task-ask-repo"
        data-test="ask-merge-repo"
      >
        <strong v-if="several">{{ n + 1 }}. {{ prNames[n] }}</strong>
        <strong
          v-if="merge.accepted?.length"
          data-test="ask-merge-accepted"
        >{{ t('workTasks.mergeAccepted', { who: acceptedBy(merge) }) }}</strong>
        <a
          :href="merge.pr_url"
          target="_blank"
          rel="noopener noreferrer"
        >{{ merge.title || t('workTasks.mergePr') }}</a>
        <code v-if="merge.head">{{ merge.head.slice(0, 7) }}</code>
        <a
          v-if="merge.preview_url"
          :href="merge.preview_url"
          target="_blank"
          rel="noopener noreferrer"
        >{{ t('workTasks.mergePreview') }}</a>
        <a
          v-if="merge.report_url"
          :href="merge.report_url"
          target="_blank"
          rel="noopener noreferrer"
          data-test="ask-merge-report"
        >{{ t('workTasks.mergeReport') }}</a>
        <span
          v-if="merge.report_note"
          class="muted"
          data-test="ask-merge-note"
        >{{ merge.report_note }}</span>
        <strong
          v-if="merge.waived"
          data-test="ask-merge-waived"
        >{{ t('workTasks.mergeWaived', { reason: merge.waived }) }}</strong>
        <strong
          v-if="merge.disputed"
          data-test="ask-merge-disputed"
        >{{ t('workTasks.mergeDisputed', { reason: merge.disputed }) }}</strong>
        <template v-if="merge.light">
          <span
            class="muted"
            data-test="ask-merge-light"
          >{{ t('workTasks.mergeLight', { lines: merge.lines ?? 0, files: merge.files?.length ?? 0 }) }}</span>
          <pre class="task-ask-diff">{{ merge.patch }}</pre>
        </template>
        <span
          v-if="several"
          class="muted"
          data-test="ask-merge-then"
        >{{ mergeThen(merge) }}</span>
        <WorkTaskAskWarnings
          :said="merge"
          :merge="merge"
          :release="merge.release"
        />
        <WorkTaskReleasePlan
          v-if="merge.release?.plan && !compact"
          :plan="merge.release.plan"
          besides
        />
      </div>
      <span
        v-if="shipNote"
        class="muted task-ask-ship"
        data-test="ask-ship-note"
      >{{ shipNote }}</span>
    </div>
    <div
      v-else-if="ask.release"
      class="task-ask-merge"
      data-test="ask-release"
    >
      <span>{{ several ? t('workTasks.releaseRepos', { n: releases.length }) : t('workTasks.releaseFirst') }}</span>
      <div
        v-for="(release, n) in releases"
        :key="release.repo_url"
        class="task-ask-repo"
        data-test="ask-release-repo"
      >
        <strong v-if="several">{{ n + 1 }}.</strong>
        <a
          :href="release.repo_url"
          target="_blank"
          rel="noopener noreferrer"
        >{{ release.owner }}/{{ release.repo }}</a>
        <code>{{ envName(release) }}</code>
        <code v-if="release.tag">{{ release.tag }}</code>
        <a
          v-if="release.report_url"
          :href="release.report_url"
          target="_blank"
          rel="noopener noreferrer"
        >{{ t('workTasks.releaseReport') }}</a>
        <WorkTaskAskWarnings
          :said="release"
          :release="release"
        />
        <span
          v-if="release.evidence"
          data-test="ask-release-evidence"
        >{{ t('workTasks.releaseEvidence', { reason: release.evidence }) }}</span>
        <WorkTaskReleasePlan
          v-if="release.plan && !compact"
          :plan="release.plan"
        />
      </div>
      <span
        v-if="shipNote"
        class="muted task-ask-ship"
        data-test="ask-ship-note"
      >{{ shipNote }}</span>
    </div>
    <div
      v-if="items.length && compact"
      class="muted"
      data-test="ask-items-compact"
    >
      {{ t('workTasks.itemsCompact', { n: items.length }) }}
    </div>
    <div
      v-else-if="items.length"
      class="task-ask-items"
      data-test="ask-items"
    >
      <div
        v-for="(item, n) in items"
        :key="item.key"
        class="task-ask-item"
        :data-test="`ask-item-${item.key}`"
      >
        <div class="task-ask-item-question">
          {{ n + 1 }}. {{ item.question }}
        </div>
        <el-radio-group
          v-model="picks[item.key]"
          size="small"
        >
          <el-radio-button
            v-for="option in item.options"
            :key="option.key"
            :value="option.key"
            :data-test="`ask-item-${item.key}-${option.key}`"
          >
            {{ option.key === item.recommended ? `${option.label}（${t('workTasks.itemsRecommended')}）` : option.label }}
          </el-radio-button>
        </el-radio-group>
        <el-input
          v-model="notes[item.key]"
          size="small"
          maxlength="300"
          :placeholder="t('workTasks.itemNote')"
          :data-test="`ask-item-${item.key}-note`"
        />
      </div>
      <el-input
        v-model="text"
        type="textarea"
        :autosize="{ minRows: 2, maxRows: 6 }"
        maxlength="2000"
        :placeholder="t('workTasks.itemsExtra')"
        data-test="ask-items-extra"
      />
      <div class="task-ask-actions">
        <el-button
          size="small"
          type="primary"
          :disabled="items.some(item => !picks[item.key])"
          :loading="busy"
          data-test="ask-items-submit"
          @click="submitItems"
        >
          {{ ask.notice ? t('workTasks.itemsChange') : t('workTasks.itemsSubmit') }}
        </el-button>
      </div>
    </div>
    <el-input
      v-if="resultBox"
      v-model="text"
      type="textarea"
      :autosize="{ minRows: 1, maxRows: 6 }"
      maxlength="2000"
      :placeholder="t('workTasks.resultNote')"
      data-test="ask-result"
    />
    <div class="task-ask-options">
      <el-button
        v-for="(option, index) in options"
        :key="option.key"
        size="small"
        :type="picked === option.key || (!picked && index === 0 && !items.length) ? 'primary' : 'default'"
        :plain="picked !== option.key"
        :loading="busy && picked === option.key"
        :disabled="busy"
        :data-test="`ask-option-${option.key}`"
        @click="submit(option.key)"
      >
        {{ option.label }}
      </el-button>
    </div>
    <div
      v-if="picked"
      class="task-ask-text"
    >
      <AssigneePicker
        v-if="needsAssignee"
        :key="picked"
        v-model="assignee"
        kind="human"
        :lock-kind="picked === 'transfer'"
      />
      <el-input
        v-model="text"
        type="textarea"
        :autosize="{ minRows: 2, maxRows: 6 }"
        maxlength="2000"
        :placeholder="needsText ? (picked === 'again' || picked === 'other' ? t('workTasks.textRequired') : t('workTasks.reasonRequired')) : t('workTasks.addNote')"
        data-test="ask-text"
      />
      <div class="task-ask-actions">
        <el-button
          size="small"
          @click="pick('')"
        >
          {{ t('common.cancel') }}
        </el-button>
        <el-button
          size="small"
          type="primary"
          :disabled="(needsText && !text.trim()) || (needsAssignee && !assignee)"
          :loading="busy"
          data-test="ask-submit"
          @click="submit(picked)"
        >
          {{ t('workTasks.submitAnswer') }}
        </el-button>
      </div>
    </div>
  </div>
</template>

<style scoped>
.task-ask { display: flex; flex-direction: column; gap: 6px; padding: 10px 12px; border-radius: 6px; background: var(--el-color-primary-light-9); }
.task-ask.compact { padding: 6px 8px; margin-top: 6px; }
.task-ask-question { font-weight: 600; }
.task-ask-said { font-size: 13px; line-height: 1.6; white-space: pre-wrap; overflow-wrap: anywhere; }
.task-ask-proposal { display: grid; grid-template-columns: max-content 1fr; gap: 4px 10px; margin: 0; font-size: 13px; line-height: 1.6; }
.task-ask-writes { margin: 0; font-size: 13px; line-height: 1.6; white-space: pre-wrap; overflow-wrap: anywhere; }
.task-ask-proposal dt { color: var(--el-text-color-secondary); }
.task-ask-proposal dd { margin: 0; overflow-wrap: anywhere; }
.task-ask-merge { display: flex; flex-wrap: wrap; align-items: baseline; gap: 4px 10px; font-size: 14px; }
.task-ask-merge a { overflow-wrap: anywhere; }
.task-ask-repo { flex-basis: 100%; display: flex; flex-wrap: wrap; align-items: baseline; gap: 4px 10px; }
.task-ask-ship { flex-basis: 100%; }
.task-ask-diff { flex-basis: 100%; margin: 4px 0 0; padding: 8px; max-height: 320px; overflow: auto; font-size: 12px; background: var(--el-fill-color-light, #f5f7fa); border-radius: 4px; white-space: pre; }
.task-ask-checks { margin: 0; padding-left: 20px; font-size: 13px; line-height: 1.8; overflow-wrap: anywhere; }
.task-ask-context { display: flex; flex-direction: column; gap: 4px; font-size: 13px; line-height: 1.6; }
.task-ask-context p { margin: 0; overflow-wrap: anywhere; }
.task-ask-context strong { font-weight: 600; }
.task-ask-options { display: flex; flex-wrap: wrap; gap: 6px; }
.task-ask-options .el-button + .el-button { margin-left: 0; }
.task-ask-items { display: flex; flex-direction: column; gap: 10px; }
.task-ask-item { display: flex; flex-direction: column; gap: 4px; }
.task-ask-item-question { font-size: 13px; }
.task-ask-text { display: flex; flex-direction: column; gap: 6px; }
.task-ask-actions { display: flex; justify-content: flex-end; gap: 6px; }
.muted { color: var(--el-text-color-secondary); font-size: 12px; font-weight: normal; }
</style>
