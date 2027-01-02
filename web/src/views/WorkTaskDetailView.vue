<script setup lang="ts">
/**
 * 单个任务的独立页面（`/work-tasks/:code`）：不套管理台布局，飞书里点开就是这一页，加载快；
 * 顶部可以回到任务列表。首屏是全貌（和群里的进展卡同一套分块），往下是经过和评论；
 * 任务信息、给 AI 看的细节收在底部、默认折叠。
 * 地址带 `?format=md` 时只输出纯文本（Markdown），给 AI 读。
 */
import { computed, nextTick, onBeforeUnmount, ref, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import { useRoute, useRouter } from 'vue-router'
import { ElMessage } from 'element-plus'
import { ArrowLeft } from '@element-plus/icons-vue'
import LoadState from '@/components/LoadState.vue'
import MarkdownContent from '@/components/MarkdownContent.vue'
import AssigneePicker from '@/components/workTasks/AssigneePicker.vue'
import WorkTaskActor from '@/components/workTasks/WorkTaskActor.vue'
import WorkTaskCode from '@/components/workTasks/WorkTaskCode.vue'
import WorkTaskOverview from '@/components/workTasks/WorkTaskOverview.vue'
import WorkTaskPriorityIcon from '@/components/workTasks/WorkTaskPriorityIcon.vue'
import WorkTaskPrs from '@/components/workTasks/WorkTaskPrs.vue'
import WorkTaskTerm from '@/components/workTasks/WorkTaskTerm.vue'
import WorkTaskStatusIcon from '@/components/workTasks/WorkTaskStatusIcon.vue'
import WorkTaskText from '@/components/workTasks/WorkTaskText.vue'
import { confirmClose } from '@/components/workTasks/confirmClose'
import WorkTaskWrites from '@/components/workTasks/WorkTaskWrites.vue'
import { eventTag, splitLead, type EventTagType } from '@/components/workTasks/eventTag'
import { workTasks, type AssigneeIn, type FollowUpPick, type HandoverIn, type WorkTask, type WorkTaskDetail, type WorkTaskEvent, type WorkTaskRun } from '@/api/workTasks'
import { usePageMemory } from '@/composables/usePageMemory'
import { useAuthStore } from '@/stores/auth'
import { errorMessage } from '@/utils/errors'
import { formatClock, formatDateTime, localizeUtcStamps } from '@/utils/format'

const { t, te } = useI18n()

/** 这一轮用的模型；和按档位算的不一样时，写上应该用的和原因。 */
function runModel(run: WorkTaskRun): string {
  const used = [run.model, run.effort].filter(Boolean).join(' ')
  const planned = [run.planned_model, run.planned_effort].filter(Boolean).join(' ')
  const note = run.model_note ? t(`workTasks.modelNotes.${run.model_note}`, run.model_note) : ''
  if (!planned || planned === used) return [used, note].filter(Boolean).join(' · ')
  return `${used} · ${t('workTasks.tierPlanned')} ${planned}（${note}）`
}

const route = useRoute(), router = useRouter()
const auth = useAuthStore()
const code = computed(() => String(route.params.code ?? ''))
const plain = computed(() => route.query.format === 'md')
const detail = ref<WorkTaskDetail | null>(null)
const text = ref('')
const loadError = ref('')
const loading = ref(false)
const busy = ref(false)
const assigning = ref<'any' | 'bot' | null>(null)
const assignee = ref<AssigneeIn | null>(null)
const assignNote = ref('')
// 交给 AI 员工时默认马上开工。
const assignStart = ref(true)
// AI 员工牵头的事转交给人：默认只换个人点那张卡，AI 继续牵头；没有在等人的卡时只能整件事交给他。
const handMode = ref<'card' | 'whole'>('card')
const handCard = ref('')
const handLeft = ref<'' | 'stop' | 'keep'>('')
// 交付、取消、重开都要先写一句话：和指派一样在按钮下面出一个框，提交失败时框和写的内容都留着，可以直接再点。
type NoteAction = 'complete' | 'cancel' | 'reopen' | 'ready' | 'giveBack'
const NOTE_PROMPTS: Record<NoteAction, string> = {
  complete: 'workTasks.deliverPrompt', cancel: 'workTasks.cancelPrompt', reopen: 'workTasks.reopenPrompt',
  ready: 'workTasks.localDev.readyPrompt', giveBack: 'workTasks.localDev.returnPrompt',
}
const noting = ref<NoteAction | null>(null)
const noteText = ref('')
const noteInput = ref<{ focus: () => void } | null>(null)
/** 取消理由必填；结果说明、重开的理由可以不写。 */
const noteMissing = computed(() => noting.value === 'cancel' && !noteText.value.trim())
const commentText = ref('')
const allEvents = ref(false)
const agentOpen = ref<string[]>([])
const infoOpen = ref<string[]>([])
// 点进别的任务再返回：展开过的「显示全部」、任务信息和给 AI 看的细节原样恢复，滚回原处、闪一下刚才点的地方。
const memory = usePageMemory(() => ({ allEvents: allEvents.value, agentOpen: agentOpen.value, infoOpen: infoOpen.value }))
// 够宽时分两栏，任务信息在右边那一栏里，默认展开；一栏时（手机、窄窗口）收起来。
const wideQuery = window.matchMedia?.('(min-width: 1100px)')
const wide = ref(!!wideQuery?.matches)
const onWide = (e: MediaQueryListEvent): void => { wide.value = e.matches }
wideQuery?.addEventListener?.('change', onWide)
onBeforeUnmount(() => wideQuery?.removeEventListener?.('change', onWide))

let generation = 0
async function load(): Promise<void> {
  const request = ++generation
  loadError.value = ''
  loading.value = true
  try {
    if (plain.value) {
      const data = await workTasks.markdown(code.value)
      if (request === generation) text.value = data
    } else {
      const data = await workTasks.get(code.value, undefined, EVENTS_FIRST)
      if (request === generation) detail.value = data
    }
  } catch (e) {
    if (request === generation) loadError.value = errorMessage(e)
  } finally {
    if (request === generation) loading.value = false
  }
  // 等待期间换了任务：这一次的结果不要了，后面那次自己收尾。
  if (request !== generation) return
  await nextTick()
  memory.ready()
}
watch([code, plain], () => {
  detail.value = null
  text.value = ''
  assigning.value = null
  noting.value = null
  const saved = memory.recall()
  allEvents.value = saved?.allEvents ?? false
  agentOpen.value = saved?.agentOpen ?? []
  infoOpen.value = saved?.infoOpen ?? (wide.value ? ['info'] : [])
  void load()
}, { immediate: true })
watch([detail, code], () => {
  document.title = detail.value ? `${detail.value.code} ${detail.value.title}` : code.value
}, { immediate: true })

/** 从列表点进来的就退回去（保留原来那一栏和筛选），直接打开链接的跳到列表。 */
function back(): void {
  const from = (window.history.state as { back?: string } | null)?.back ?? ''
  if (from.startsWith('/work-tasks') && !from.startsWith(`/work-tasks/`)) router.back()
  else void router.push({ name: 'work-tasks' })
}

function statusLabel(value: string): string {
  const key = `workTasks.statuses.${value}`
  return te(key) ? t(key) : value
}
function outcomeLabel(value: string): string {
  const key = `groupObserve.outcomes.${value}`
  return te(key) ? t(key) : value
}
function statusType(value: string): 'info' | 'warning' | 'success' | 'danger' | 'primary' {
  if (value === 'done') return 'success'
  if (value === 'review' || value === 'waiting') return 'warning'
  if (value === 'shadow' || value === 'cancelled') return 'info'
  return 'primary'
}
function startTag(row: WorkTask): { text: string; type: 'warning' | 'info' | 'success'; term: string } | null {
  if (row.assignee?.type !== 'bot' || ['done', 'cancelled', 'shadow'].includes(row.status)) return null
  if (row.needs_drive) return { text: t('workTasks.needsDrive'), type: 'warning', term: 'needsDrive' }
  if (row.start_mode === 'auto') return { text: t('workTasks.autoStart'), type: 'info', term: 'autoStart' }
  return { text: t('workTasks.claimed'), type: 'success', term: 'claimed' }
}
function pretty(value: unknown): string { return JSON.stringify(value, null, 2) }

// 长任务的经过上千条：首屏只取最近一段，更早的在「经过」底下按需往前翻。
const EVENTS_FIRST = 100
const EVENTS_PAGE = 200
const loadingOlder = ref(false)
async function loadOlder(): Promise<void> {
  const d = detail.value
  const first = d?.events[0]?.id
  if (!d || first === undefined || loadingOlder.value) return
  loadingOlder.value = true
  try {
    const page = await workTasks.events(d.code, first, EVENTS_PAGE)
    // 等待期间页面可能已整份换过（换了任务、操作后拿回了全量），对不上就不接。
    const now = detail.value
    if (!now || now.code !== d.code || now.events[0]?.id !== first) return
    detail.value = { ...now, events: [...page.events.filter(e => e.id < first), ...now.events], events_more: page.events_more }
  } catch (e) {
    ElMessage.error(errorMessage(e))
  } finally {
    loadingOlder.value = false
  }
}

/** 返回这一页改成没有：失败时调用方要留着已经填的内容，不能清空输入、关掉表单；等待期间换了任务也算没有。 */
async function act(run: () => Promise<WorkTaskDetail>, done?: string): Promise<boolean> {
  const current = code.value
  busy.value = true
  try {
    const data = await run()
    if (done) ElMessage.success(done)
    if (code.value !== current) return false
    detail.value = data
    return true
  } catch (e) {
    ElMessage.error(errorMessage(e))
    return false
  } finally {
    busy.value = false
  }
}

function startAssign(kind: 'any' | 'bot'): void {
  noting.value = null
  assignee.value = null
  assignNote.value = ''
  assignStart.value = true
  const cards = detail.value?.handover?.cards ?? []
  handMode.value = cards.length ? 'card' : 'whole'
  // 有几张时先选中自己的那张；没有自己的就让人选。
  handCard.value = (cards.length === 1 ? cards[0] : cards.find(c => c.to?.id === auth.user?.id))?.code ?? ''
  handLeft.value = ''
  assigning.value = kind
}
/** 转交给人时要选的；交给 AI 员工、不是 AI 牵头的没有。 */
const handing = computed(() => (assignee.value?.type === 'human' ? detail.value?.handover ?? null : null))
const left = computed(() => [...(handing.value?.steps ?? []), ...(handing.value?.questions ?? [])])
/** 选中的是合并卡、发布卡，而这个人不在放行名单里。 */
const notAllowed = computed(() => {
  const only = handMode.value === 'card' ? handing.value?.cards.find(c => c.code === handCard.value)?.only : null
  return !!only && !!assignee.value && !only.includes(assignee.value.id)
})
const handMissing = computed(() => {
  if (!handing.value) return false
  return handMode.value === 'card' ? !handCard.value || notAllowed.value : left.value.length > 0 && !handLeft.value
})
function handover(): HandoverIn {
  if (!handing.value) return {}
  if (handMode.value === 'card') return { mode: 'card', card: handCard.value }
  return { mode: 'whole', ...(handLeft.value ? { children: handLeft.value } : {}) }
}

async function submitAssign(): Promise<void> {
  const d = detail.value
  if (!d || busy.value || !assignee.value) return
  const target = assignee.value
  const start = target.type === 'bot' && assignStart.value
  if (!(await act(() => workTasks.assign(d.code, { assignee: target, note: assignNote.value.trim(), start, ...handover() })))) return
  if (detail.value?.start_error) {
    ElMessage.warning({ message: t('workTasks.startFailed', { reason: detail.value.start_error }), duration: 8000 })
  }
  assigning.value = null
}
/** 叫 AI 员工开工或接着做：和在飞书里对它说「做 编号」一样，以点的人的身份做。 */
async function startTask(): Promise<void> {
  const d = detail.value
  if (d) await act(() => workTasks.start(d.code), t('workTasks.started'))
}
/** 交付后安排给 AI 员工的按选的办，以点的人的身份做；没开成的写在经过里。 */
async function startFollowUps(picks: Record<string, FollowUpPick>): Promise<void> {
  const d = detail.value
  if (d && await act(() => workTasks.startFollowUps(d.code, picks))) {
    // 选了「以后再说」的也还在清单上，不是没开成。
    const failed = (detail.value?.overview.follow ?? []).filter(item => !item.choice)
    if (failed.length) ElMessage.warning(t('workTasks.followUpsLeft', { n: failed.length }))
  }
}

const confirmRunning = (d: WorkTaskDetail): Promise<boolean> => confirmClose(d.running_descendants ?? [], t)

function startNote(action: NoteAction): void {
  // 框已经开着时再点同一个按钮，不清掉写了一半的内容。
  if (noting.value === action) return
  assigning.value = null
  noteText.value = ''
  noting.value = action
  void nextTick(() => noteInput.value?.focus())
}
async function complete(): Promise<void> {
  const d = detail.value
  if (d && (await confirmRunning(d))) startNote('complete')
}
async function cancelTask(): Promise<void> {
  const d = detail.value
  if (d && (await confirmRunning(d))) startNote('cancel')
}
async function submitNote(): Promise<void> {
  const d = detail.value, action = noting.value
  if (!d || !action || busy.value || noteMissing.value) return
  const value = noteText.value.trim()
  if (await act(() => workTasks[action](d.code, value))) noting.value = null
}
/** 答的是这件事自己的问题就直接换成返回的详情；答的是下面某一步的问题，重新取这一页。 */
function answered(answeredCode: string, next: WorkTaskDetail): void {
  if (answeredCode === detail.value?.code) detail.value = next
  else void load()
}
async function comment(): Promise<void> {
  const d = detail.value
  if (!d || busy.value || !commentText.value.trim()) return
  const value = commentText.value.trim()
  await act(async () => {
    const next = await workTasks.comment(d.code, value)
    // 发出去了就清掉；等待期间改写过的留着。
    if (commentText.value.trim() === value) commentText.value = ''
    return next
  })
}

const mine = computed(() => !!detail.value && detail.value.assignee?.type === 'human' && detail.value.assignee.id === auth.user?.id)
/** 标题前的状态图标：在等子任务、而子任务都在跑时，对人来说就是「进行中」，和首屏的状态一致。 */
const headStatus = computed(() => {
  const d = detail.value
  if (!d) return ''
  return d.status === 'waiting' && d.overview.state === 'running' ? 'in_progress' : d.status
})
const closed = computed(() => !!detail.value && ['done', 'cancelled', 'shadow'].includes(detail.value.status))

// 页面开着时每 15 秒悄悄取一次最新的：盯进展的人不用手动刷新。已经结束的任务、没在看的标签页、
// 正在提交操作或正在选人指派时不取；取回来的和现在一样就不动页面。
const REFRESH_MS = 15_000
/** 把增量取回的经过接到已有的后面；等待期间页面可能已整份换过，按编号去重。 */
function mergeEvents(base: WorkTaskDetail, fetched: WorkTaskDetail): WorkTaskDetail {
  if (fetched.events_after === undefined) return fetched
  const last = base.events[base.events.length - 1]?.id ?? 0
  const merged: WorkTaskDetail = { ...fetched, events: [...base.events, ...fetched.events.filter(e => e.id > last)] }
  delete merged.events_after
  // 增量只管新的，首屏没取的更早经过照旧标着。
  if (base.events_more) merged.events_more = true
  return merged
}
// 详情可能有上百 KB，慢网络下一次取超过 15 秒时，不再叠发新请求把连接越堵越慢。
let refreshing = false
async function refresh(): Promise<void> {
  if (plain.value || !detail.value || closed.value || busy.value || loading.value || assigning.value) return
  if (document.hidden || refreshing) return
  const current = code.value
  refreshing = true
  try {
    // 经过只追加不改：只取最后一条之后的，长任务不用每次拉回上千条。
    const fetched = await workTasks.get(current, detail.value.events[detail.value.events.length - 1]?.id)
    if (code.value !== current || busy.value || assigning.value || !detail.value) return
    const next = mergeEvents(detail.value, fetched)
    if (JSON.stringify(next) !== JSON.stringify(detail.value)) detail.value = next
  } catch {
    // 悄悄取失败不打扰人，下一次再取。
  } finally {
    refreshing = false
  }
}
const refreshTimer = window.setInterval(() => void refresh(), REFRESH_MS)
// 切回这个标签页时马上取一次，不用等下一个 15 秒。
const onVisible = (): void => { if (!document.hidden) void refresh() }
document.addEventListener('visibilitychange', onVisible)
onBeforeUnmount(() => {
  window.clearInterval(refreshTimer)
  document.removeEventListener('visibilitychange', onVisible)
})
const humanEvents = computed(() => (detail.value?.events ?? []).filter(e => e.human_text))
/** 「经过」默认只放里程碑；AI 员工开始/继续处理、拆子任务（表里有）这类流水点「显示全部」才出来。 */
const hiddenEvents = computed(() => humanEvents.value.length - humanEvents.value.filter(e => e.milestone).length)
/** 叫 AI 员工开工的那几条：评论、补充、领取、转交和人做的动作。 */
function triggers(e: WorkTaskEvent): boolean {
  return e.actor_type === 'human' || ['comment', 'claimed', 'handoff'].includes(e.kind)
}
/**
 * 「经过」按轮分组：AI 员工每开工一次算一轮，叫它开工的评论、领取跟着这一轮。
 * 整体倒序：最新的一轮排最上面，轮内也是最新的在上，最先看到刚发生的事。
 * 上一轮之后刚发的评论（AI 员工还没开工）也先单独算新的一轮，不然刚评论完会被归进上一轮。
 */
const eventGroups = computed(() => {
  const groups: WorkTaskEvent[][] = [[]]
  const splitTriggers = (): void => {
    const current = groups[groups.length - 1]
    if (!current.some(x => x.kind === 'started')) return
    let cut = current.length
    while (cut > 0 && triggers(current[cut - 1])) cut--
    if (cut < current.length) groups.push(current.splice(cut))
  }
  for (const e of humanEvents.value) {
    if (e.kind === 'started') splitTriggers()
    groups[groups.length - 1].push(e)
  }
  splitTriggers()
  return groups
    .map(g => (allEvents.value ? g : g.filter(e => e.milestone)).reverse())
    .filter(g => g.length)
    .reverse()
})
/** 这件事里出现过的人和 AI 员工（名字 → 类型）：「经过」里提到他们时画成带图标的胶囊。 */
const people = computed(() => {
  const d = detail.value
  const map: Record<string, 'human' | 'bot'> = {}
  const add = (name: string | undefined, type: string | undefined): void => {
    if (name && (type === 'human' || type === 'bot') && !(name in map)) map[name] = type
  }
  if (!d) return map
  for (const a of [d.requester, d.principal, d.assignee, d.reviewer]) add(a?.name, a?.type)
  add(d.dispatcher?.name, 'bot')
  for (const w of d.watchers) add(w.name, 'human')
  for (const e of d.events) add(e.actor_name, e.actor_type)
  const o = d.overview
  for (const s of [...o.doing, ...o.done]) add(s.assignee?.name, s.assignee?.type)
  for (const a of o.asks) add(a.to?.name, a.to?.type)
  return map
})
function eventLabel(e: WorkTaskEvent): { label: string; type: EventTagType } | null {
  const tag = eventTag(e.kind, e.human_text)
  return tag && { label: t(`workTasks.eventTags.${tag.label}`), type: tag.type }
}
/** 评论框里 ⌘/Ctrl + Enter 发出去；单按 Enter 换行。 */
function commentKey(e: KeyboardEvent): void {
  if ((e.metaKey || e.ctrlKey) && !e.isComposing) {
    e.preventDefault()
    void comment()
  }
}
</script>

<template>
  <pre
    v-if="plain"
    class="plain"
    data-test="work-task-plain"
  >{{ loadError || text }}</pre>
  <div
    v-else
    class="task-page"
    data-test="work-task-detail"
  >
    <header class="task-head">
      <el-button
        text
        :icon="ArrowLeft"
        data-test="back-to-list"
        @click="back"
      >
        {{ t('workTasks.backToList') }}
      </el-button>
      <div class="task-title-row">
        <div class="task-title">
          <h1>
            <WorkTaskStatusIcon
              v-if="detail"
              :status="headStatus"
            /><span class="head-code">{{ detail ? detail.code : code }}</span><span v-if="detail">{{ detail.title }}</span>
          </h1>
          <p
            v-if="detail"
            class="task-meta"
            data-test="work-task-meta"
          >
            <span class="pair"><WorkTaskTerm term="assignee" /><WorkTaskActor
              :actor="detail.assignee"
              :empty="detail.returned_to ? t('workTasks.returnedTo', { name: detail.returned_to.name }) : undefined"
            /></span>
            <WorkTaskTerm
              v-if="detail.needs_drive"
              term="needsDrive"
              bare
            >
              <el-tag
                size="small"
                type="warning"
                effect="plain"
                disable-transitions
              >
                {{ t('workTasks.needsDrive') }}
              </el-tag>
            </WorkTaskTerm>
            <span class="pair"><WorkTaskTerm term="requester" /><WorkTaskActor
              :actor="detail.requester"
              :empty="detail.requester_name || '—'"
            /></span>
            <span
              v-if="detail.local_dev"
              class="pair"
              data-test="local-dev"
            ><span>{{ t('workTasks.localDev.label') }}</span><span class="value">{{ t(`workTasks.localDev.${detail.local_dev.state}`, { name: detail.local_dev.name, at: formatDateTime(detail.local_dev.at) }) }}</span></span>
            <span
              class="pair"
              data-test="priority"
            ><WorkTaskPriorityIcon :priority="detail.priority" /><span>{{ t('workTasks.priority') }} {{ t(`workTasks.priorities.${detail.priority}`) }}</span></span>
            <span
              v-if="detail.due_at"
              class="pair"
            ><span>{{ t('workTasks.due') }}</span><span class="value">{{ formatDateTime(detail.due_at) }}</span></span>
            <WorkTaskCode
              v-if="detail.parent"
              :code="detail.parent.code"
              :prefix="t('workTasks.parent')"
              :status="detail.linked[detail.parent.code]?.status"
              :title="detail.parent.title"
            />
          </p>
        </div>
        <!-- 操作按钮：够宽时在标题右边；一栏时挪到全貌下面，不占手机的第一屏。 -->
        <Teleport
          v-if="detail"
          to="#work-task-actions-slot"
          defer
          :disabled="wide"
        >
          <div class="task-actions-wrap">
            <div class="task-actions">
              <template v-if="detail.local_dev?.can_act">
                <el-button
                  v-if="detail.local_dev.state === 'working'"
                  size="small"
                  type="primary"
                  data-test="local-ready"
                  @click="startNote('ready')"
                >
                  {{ t('workTasks.localDev.readyButton') }}
                </el-button>
                <el-button
                  size="small"
                  data-test="local-return"
                  @click="startNote('giveBack')"
                >
                  {{ t('workTasks.localDev.returnButton') }}
                </el-button>
              </template>
              <template v-if="!closed && detail.can_manage && !detail.mirror">
                <el-button
                  size="small"
                  data-test="assign"
                  @click="startAssign('any')"
                >
                  {{ detail.assignee ? t('workTasks.handoff') : t('workTasks.assign') }}
                </el-button>
                <!-- 问人的问题只能换个人答，不能交给 AI 员工。 -->
                <el-button
                  v-if="detail.assignee?.type !== 'bot' && detail.ask?.kind !== 'question'"
                  size="small"
                  data-test="to-ai"
                  @click="startAssign('bot')"
                >
                  {{ t('workTasks.toAi') }}
                </el-button>
              </template>
              <el-button
                v-if="mine && !detail.mirror && ['todo', 'in_progress', 'waiting'].includes(detail.status) && !detail.ask"
                size="small"
                type="primary"
                data-test="deliver"
                @click="complete"
              >
                {{ t('workTasks.deliver') }}
              </el-button>
              <el-button
                v-if="!closed && detail.can_manage && !detail.mirror"
                size="small"
                data-test="cancel-task"
                @click="cancelTask"
              >
                {{ t('workTasks.cancel') }}
              </el-button>
              <el-button
                v-if="['done', 'cancelled'].includes(detail.status) && detail.can_manage && !detail.mirror && !detail.continued_in"
                size="small"
                data-test="reopen"
                @click="startNote('reopen')"
              >
                {{ t('workTasks.reopen') }}
              </el-button>
              <el-button
                size="small"
                @click="act(() => workTasks.watch(detail!.code, !detail!.watching))"
              >
                {{ detail.watching ? t('workTasks.unwatch') : t('workTasks.watch') }}
              </el-button>
            </div>
            <div
              v-if="assigning"
              class="assign-box"
              data-test="assign-box"
            >
              <AssigneePicker
                v-model="assignee"
                :kind="assigning === 'bot' ? 'bot' : 'human'"
                :lock-kind="assigning === 'bot'"
              />
              <div
                v-if="handing"
                class="handover"
                data-test="handover"
              >
                <el-radio-group v-model="handMode">
                  <el-radio
                    value="card"
                    :disabled="!handing.cards.length"
                    data-test="handover-card"
                  >
                    {{ t('workTasks.handCard') }}
                  </el-radio>
                  <el-radio
                    value="whole"
                    data-test="handover-whole"
                  >
                    {{ t('workTasks.handWhole') }}
                  </el-radio>
                </el-radio-group>
                <template v-if="handMode === 'card'">
                  <p class="muted">
                    {{ t('workTasks.handCardHint') }}
                  </p>
                  <el-radio-group
                    v-model="handCard"
                    data-test="handover-cards"
                  >
                    <el-radio
                      v-for="card in handing.cards"
                      :key="card.code"
                      :value="card.code"
                    >
                      {{ card.code }} {{ card.question }}{{ card.to ? t('workTasks.handNow', { name: card.to.name }) : '' }}
                    </el-radio>
                  </el-radio-group>
                  <p
                    v-if="notAllowed"
                    class="not-allowed"
                    data-test="handover-not-allowed"
                  >
                    {{ t('workTasks.handNotAllowed') }}
                  </p>
                </template>
                <template v-else>
                  <p class="muted">
                    {{ t('workTasks.handWholeHint') }}
                  </p>
                  <template v-if="left.length">
                    <ul
                      class="handover-left"
                      data-test="handover-left"
                    >
                      <li
                        v-for="item in left"
                        :key="item.code"
                      >
                        {{ item.code }} {{ item.title }}（{{ item.who || t('workTasks.unassigned') }}，{{ statusLabel(item.status) }}）
                      </li>
                    </ul>
                    <el-radio-group v-model="handLeft">
                      <el-radio
                        value="stop"
                        data-test="handover-stop"
                      >
                        {{ t('workTasks.handStop') }}
                      </el-radio>
                      <el-radio
                        value="keep"
                        data-test="handover-keep"
                      >
                        {{ t('workTasks.handKeep') }}
                      </el-radio>
                    </el-radio-group>
                  </template>
                </template>
              </div>
              <el-input
                v-model="assignNote"
                type="textarea"
                :autosize="{ minRows: 2, maxRows: 8 }"
                :placeholder="t('workTasks.handoffNote')"
              />
              <template v-if="assignee?.type === 'bot'">
                <el-switch
                  v-model="assignStart"
                  :active-text="t('workTasks.startNow')"
                  data-test="assign-start"
                />
                <p class="muted">
                  {{ assignStart ? t('workTasks.startNowHint') : t('workTasks.manualStartHint') }}
                </p>
              </template>
              <div class="assign-actions">
                <el-button
                  size="small"
                  @click="assigning = null"
                >
                  {{ t('common.cancel') }}
                </el-button>
                <el-button
                  size="small"
                  type="primary"
                  :disabled="busy || !assignee || handMissing"
                  data-test="assign-submit"
                  @click="submitAssign"
                >
                  {{ t('workTasks.confirmAssign') }}
                </el-button>
              </div>
            </div>
            <div
              v-if="noting"
              class="assign-box"
              data-test="note-box"
            >
              <div>{{ t(NOTE_PROMPTS[noting]) }}</div>
              <el-input
                ref="noteInput"
                v-model="noteText"
                type="textarea"
                :autosize="{ minRows: 2, maxRows: 8 }"
                :aria-label="t(NOTE_PROMPTS[noting])"
              />
              <div class="assign-actions">
                <el-button
                  size="small"
                  @click="noting = null"
                >
                  {{ t('common.cancel') }}
                </el-button>
                <el-button
                  size="small"
                  type="primary"
                  :disabled="busy || noteMissing"
                  data-test="note-submit"
                  @click="submitNote"
                >
                  {{ t('workTasks.confirmAssign') }}
                </el-button>
              </div>
            </div>
          </div>
        </Teleport>
      </div>
    </header>
    <LoadState
      :error="loadError"
      @retry="load()"
    />
    <div
      v-if="!detail && loading"
      v-loading="true"
      class="task-loading"
    />
    <!-- 够宽时两栏：左边是全貌，右边是经过、评论和任务信息；窄屏从上到下排成一列。 -->
    <div
      v-if="detail"
      v-loading="busy"
      class="task-body"
    >
      <section class="task-detail cm-panel task-main">
        <WorkTaskWrites
          v-if="!detail.mirror"
          :code="detail.code"
          :stamp="detail.updated_at"
        />
        <WorkTaskOverview
          :detail="detail"
          @answered="answered"
          @start="startTask"
          @follow="startFollowUps"
        />
      </section>
      <div
        id="work-task-actions-slot"
        class="task-actions-slot"
      />
      <aside class="task-side">
        <WorkTaskPrs
          v-if="detail.prs?.length"
          :key="detail.code"
          class="task-detail cm-panel"
          :prs="detail.prs"
        />
        <section class="task-detail cm-panel">
          <div class="timeline-head">
            <h4>{{ t('workTasks.timeline') }}</h4>
            <el-button
              v-if="hiddenEvents"
              link
              type="primary"
              size="small"
              data-test="all-events"
              @click="allEvents = !allEvents"
            >
              {{ allEvents ? t('workTasks.milestonesOnly') : t('workTasks.allEvents', { n: hiddenEvents }) }}
            </el-button>
          </div>
          <!-- 评论框在最上面，紧挨着最新的经过；平时一行，写多了自己长高，按钮跟在右下角。 -->
          <div class="comment-box">
            <el-input
              v-model="commentText"
              type="textarea"
              :autosize="{ minRows: 1, maxRows: 6 }"
              maxlength="4000"
              :placeholder="t('workTasks.commentPlaceholder')"
              data-test="comment-input"
              @keydown.enter="commentKey"
            />
            <el-button
              :disabled="busy || !commentText.trim()"
              data-test="comment-submit"
              @click="comment"
            >
              {{ t('workTasks.comment') }}
            </el-button>
          </div>
          <div
            v-if="eventGroups.length"
            class="event-groups"
            data-test="work-task-timeline"
          >
            <ol
              v-for="(group, gi) in eventGroups"
              :key="group[0].id"
              class="events"
              data-test="event-group"
            >
              <li
                v-for="(event, ei) in group"
                :key="event.id"
                class="event"
                :class="{ latest: gi === 0 && ei === 0 }"
              >
                <time
                  class="event-at"
                  :datetime="event.created_at"
                  :title="formatDateTime(event.created_at)"
                >{{ formatClock(event.created_at) }}</time>
                <div class="event-text">
                  <el-tag
                    v-if="eventLabel(event)"
                    class="event-tag"
                    :class="`tag-${eventTag(event.kind, event.human_text)!.label}`"
                    :type="eventLabel(event)!.type"
                    size="small"
                    effect="light"
                    disable-transitions
                    data-test="event-tag"
                  >
                    {{ eventLabel(event)!.label }}
                  </el-tag><strong
                    v-if="event.actor_type === 'bot' && event.actor_name"
                    class="event-actor"
                  ><WorkTaskActor
                    :actor="{ type: 'bot', name: event.actor_name }"
                    chip
                  />：</strong><span
                    v-if="splitLead(localizeUtcStamps(event.human_text, event.created_at))[0]"
                    class="event-lead"
                    data-test="event-lead"
                  ><WorkTaskText
                    :text="splitLead(localizeUtcStamps(event.human_text, event.created_at))[0]"
                    :linked="detail.linked"
                    :people="people"
                    :avatars="detail.avatars"
                  /></span><WorkTaskText
                    :text="splitLead(localizeUtcStamps(event.human_text, event.created_at))[1]"
                    :linked="detail.linked"
                    :people="people"
                    :avatars="detail.avatars"
                  />
                </div>
              </li>
            </ol>
          </div>
          <el-empty
            v-else
            :description="t('workTasks.noEvents')"
          />
          <div
            v-if="detail.events_more"
            class="older-events"
          >
            <el-button
              link
              type="primary"
              size="small"
              :loading="loadingOlder"
              data-test="older-events"
              @click="loadOlder"
            >
              {{ t('workTasks.olderEvents') }}
            </el-button>
          </div>
        </section>
        <section class="task-detail cm-panel">
          <!-- 任务信息：谁发起、代表谁、谁验收这些，平时用不上：一栏时收起来，两栏时在右边展开。 -->
          <el-collapse
            v-model="infoOpen"
            class="task-info"
            data-test="task-info"
          >
            <el-collapse-item
              :title="t('workTasks.overview.info')"
              name="info"
            >
              <dl class="info">
                <div class="info-row">
                  <dt>{{ t('workTasks.status') }}</dt>
                  <dd>
                    <el-tag
                      :type="statusType(headStatus)"
                      size="small"
                      disable-transitions
                    >
                      {{ statusLabel(headStatus) }}
                    </el-tag>
                    <WorkTaskTerm
                      v-if="startTag(detail)"
                      :term="startTag(detail)!.term"
                      bare
                    >
                      <el-tag
                        size="small"
                        :type="startTag(detail)?.type"
                        effect="plain"
                        disable-transitions
                      >
                        {{ startTag(detail)?.text }}
                      </el-tag>
                    </WorkTaskTerm>
                  </dd>
                </div>
                <div class="info-row">
                  <dt><WorkTaskTerm term="assignee" /></dt>
                  <dd>
                    <WorkTaskActor
                      :actor="detail.assignee"
                      :empty="detail.returned_to ? t('workTasks.returnedTo', { name: detail.returned_to.name }) : undefined"
                    />
                  </dd>
                </div>
                <div class="info-row">
                  <dt><WorkTaskTerm term="requester" /></dt>
                  <dd>
                    <WorkTaskActor
                      :actor="detail.requester"
                      :empty="detail.requester_name || '—'"
                    />
                  </dd>
                </div>
                <div class="info-row">
                  <dt><WorkTaskTerm term="principal" /></dt>
                  <dd>
                    <WorkTaskActor
                      :actor="detail.principal"
                      empty="—"
                    />
                  </dd>
                </div>
                <div class="info-row">
                  <dt><WorkTaskTerm term="reviewer" /></dt>
                  <dd>{{ detail.review_required ? (detail.reviewer?.name ?? detail.principal?.name ?? '—') : t('workTasks.noReview') }}</dd>
                </div>
                <div
                  v-if="detail.dispatcher"
                  class="info-row"
                >
                  <dt><WorkTaskTerm term="dispatcher" /></dt>
                  <dd><WorkTaskActor :actor="{ type: 'bot', name: detail.dispatcher.name }" /></dd>
                </div>
                <div class="info-row">
                  <dt>{{ t('workTasks.due') }}</dt>
                  <dd>{{ detail.due_at ? formatDateTime(detail.due_at) : '—' }}</dd>
                </div>
                <div class="info-row">
                  <dt>{{ t('workTasks.created') }}</dt>
                  <dd>{{ formatDateTime(detail.created_at) }}</dd>
                </div>
                <div
                  v-if="detail.related_codes.length"
                  class="info-row"
                >
                  <dt>{{ t('workTasks.related') }}</dt>
                  <dd>
                    <WorkTaskCode
                      v-for="item in detail.related_codes"
                      :key="item"
                      :code="item"
                      :status="detail.linked[item]?.status"
                      :title="detail.linked[item]?.title"
                    />
                  </dd>
                </div>
              </dl>
            </el-collapse-item>
          </el-collapse>
        </section>
      </aside>
      <section class="task-detail cm-panel task-agent">
        <h4>{{ t('workTasks.agentLayer') }}</h4>
        <p class="muted">
          {{ t('workTasks.agentLayerHint') }}
          <router-link
            :to="{ name: 'work-task', params: { code: detail.code }, query: { format: 'md' } }"
            target="_blank"
            data-test="plain-link"
          >
            {{ t('workTasks.plainText') }}
          </router-link>
        </p>
        <!-- 给 AI 看的细节：每次打开都收起，AI 员工自己会读。 -->
        <el-collapse
          v-model="agentOpen"
          data-test="agent-layer"
        >
          <el-collapse-item
            v-if="detail.agent.report"
            :title="t('workTasks.report')"
            name="report"
            data-test="agent-report"
          >
            <pre>{{ detail.agent.report }}</pre>
          </el-collapse-item>
          <el-collapse-item
            v-if="detail.agent.brief"
            :title="t('workTasks.brief')"
            name="brief"
          >
            <MarkdownContent :content="detail.agent.brief" />
          </el-collapse-item>
          <el-collapse-item
            v-if="detail.agent.digest"
            :title="t('workTasks.digest')"
            name="digest"
          >
            <pre>{{ detail.agent.digest }}</pre>
          </el-collapse-item>
          <el-collapse-item
            v-if="detail.agent.runs.length"
            :title="t('workTasks.runs', { n: detail.agent.runs.length })"
            name="runs"
          >
            <div
              v-if="detail.agent.tier"
              class="muted"
            >
              {{ t('workTasks.tier') }}{{ t(`workTasks.tiers.${detail.agent.tier}`) }}{{ detail.agent.tier_reason ? ` · ${detail.agent.tier_reason}` : '' }}
            </div>
            <ol class="runs">
              <li
                v-for="run in detail.agent.runs"
                :key="run.id"
              >
                {{ formatDateTime(run.started_at) }} · {{ run.bot?.name }} ·
                {{ t(`workTasks.triggers.${run.trigger}`, run.trigger) }} ·
                {{ t(`workTasks.runStatuses.${run.status}`, run.status) }}
                <div
                  v-if="run.outcome"
                  class="muted"
                >
                  {{ run.outcome }}
                </div>
                <div
                  v-if="run.model"
                  class="muted"
                >
                  {{ runModel(run) }}
                </div>
                <div class="muted">
                  {{ run.session_key }} · #{{ run.chat_task_id }}
                </div>
              </li>
            </ol>
          </el-collapse-item>
          <el-collapse-item
            :title="t('workTasks.fullEvents')"
            name="events"
          >
            <div
              v-for="event in detail.events"
              :key="event.id"
              class="raw-event"
            >
              <div class="muted">
                {{ formatDateTime(event.created_at) }} · {{ event.kind }}
              </div>
              <div v-if="event.human_text">
                {{ localizeUtcStamps(event.human_text, event.created_at) }}
              </div>
              <pre v-if="Object.keys(event.agent_detail).length">{{ pretty(event.agent_detail) }}</pre>
            </div>
          </el-collapse-item>
          <el-collapse-item
            v-if="detail.agent.decision"
            :title="t('workTasks.decision')"
            name="decision"
          >
            <p>
              {{ outcomeLabel(detail.agent.decision.outcome) }} ·
              {{ t('workTasks.probability') }}
              {{ detail.agent.decision.probability === null ? '—' : detail.agent.decision.probability.toFixed(2) }}
            </p>
            <h5>{{ t('workTasks.recentMessages') }}</h5>
            <ol class="task-messages">
              <li
                v-for="(line, index) in detail.agent.decision.recent_messages"
                :key="index"
              >
                <strong>{{ line.sender }}</strong>：{{ line.text }}
              </li>
            </ol>
            <h5>{{ t('workTasks.dispatchRaw') }}</h5>
            <pre>{{ pretty(detail.agent.decision.dispatch) }}</pre>
          </el-collapse-item>
        </el-collapse>
      </section>
    </div>
  </div>
</template>

<style scoped>
.plain { margin: 0; padding: 16px; white-space: pre-wrap; word-break: break-word; font-size: 14px; line-height: 1.7; }
/*
 * 字号：标题 22，栏目标题 15（加粗），正文 15，次要信息 13；数字等宽。
 * 够宽就铺开，两边留白随屏宽变化。
 */
.task-page {
  max-width: 1760px; margin: 0 auto; padding: 16px clamp(12px, 3vw, 48px) 40px;
  min-height: 100vh; box-sizing: border-box; font-size: 15px; line-height: 1.7; font-variant-numeric: tabular-nums;
}
.task-head { display: flex; flex-direction: column; align-items: flex-start; gap: 6px; margin-bottom: 16px; }
.task-head > .el-button { margin-left: -8px; }
.task-title-row { display: flex; flex-wrap: wrap; align-items: flex-start; justify-content: space-between; gap: 8px 16px; width: 100%; }
.task-title { display: flex; flex-direction: column; gap: 6px; min-width: 0; }
.task-head h1 { display: flex; align-items: baseline; gap: 10px; margin: 0; font-size: 22px; line-height: 1.4; font-weight: 650; letter-spacing: -.01em; }
.task-head h1 :deep(.task-status-icon) { align-self: center; flex-shrink: 0; }
.head-code { color: var(--el-text-color-secondary); font-weight: 500; white-space: nowrap; }
.task-meta { display: flex; flex-wrap: wrap; align-items: center; gap: 6px 20px; margin: 0; font-size: 13px; color: var(--el-text-color-secondary); }
.task-meta .pair { display: inline-flex; align-items: center; gap: 8px; }
.task-meta .pair > :last-child { color: var(--el-text-color-primary); }
.task-loading { height: 240px; }

.task-body { display: grid; grid-template-columns: minmax(0, 1fr); gap: 16px; align-items: start; }
.task-body > *, .task-side > * { margin-bottom: 0; min-width: 0; }
.task-side { display: flex; flex-direction: column; gap: 16px; }
/* 够宽：全貌占左边大半，经过和任务信息在右边；给 AI 看的细节接在全貌下面。右栏比左栏高时，多出来的高度留给下面那一行。 */
@media (min-width: 1100px) {
  .task-body { grid-template-columns: minmax(0, 1.7fr) minmax(360px, 1fr); grid-template-rows: auto 1fr; }
  .task-main { grid-column: 1; grid-row: 1; }
  .task-side { grid-column: 2; grid-row: 1 / span 2; }
  .task-agent { grid-column: 1; grid-row: 2; }
  /* 指派框从按钮下面弹出来，不把下面的内容往下挤。 */
  .task-actions-wrap { position: relative; align-items: flex-end; }
  .task-actions-wrap .assign-box {
    position: absolute; top: calc(100% + 8px); right: 0; z-index: 10; width: 440px; max-width: 90vw;
    box-sizing: border-box; background: var(--cm-surface); box-shadow: var(--cm-shadow);
  }
}
.task-detail { display: flex; flex-direction: column; gap: 14px; padding: 20px 24px; }
.task-detail h4 { margin: 0; font-size: 15px; line-height: 1.6; font-weight: 600; }
.task-detail pre { white-space: pre-wrap; word-break: break-word; margin: 0; font-size: 13px; line-height: 1.65; }
.muted { margin: 0; color: var(--el-text-color-secondary); font-size: 13px; }

/* 经过：时间一列靠右对齐，中间一条细线串起来，右边是内容。 */
.timeline-head { display: flex; align-items: baseline; justify-content: space-between; gap: 12px; }
.events { display: grid; grid-template-columns: max-content minmax(0, 1fr); column-gap: 14px; margin: 0; padding: 0; list-style: none; }
.event { display: grid; grid-template-columns: subgrid; grid-column: 1 / -1; }
.event-at { padding-top: 1px; text-align: right; font-size: 13px; color: var(--el-text-color-secondary); white-space: nowrap; }
.event-text { position: relative; padding: 0 0 14px 18px; border-left: 1px solid var(--el-border-color); line-height: 1.6; }
.event-text::before {
  content: ''; position: absolute; left: -4px; top: 8px; width: 7px; height: 7px; border-radius: 50%;
  background: var(--el-bg-color); border: 1.5px solid var(--el-text-color-placeholder); box-sizing: border-box;
}
.event:last-child .event-text { padding-bottom: 2px; border-left-color: transparent; }
.event.latest .event-text::before { background: var(--el-color-primary); border-color: var(--el-color-primary); }
.event-actor { display: inline-flex; align-items: center; font-weight: 600; }
.event-tag { margin-right: 6px; vertical-align: 1px; }
/* 常见的几类各用一个颜色，一眼分开；其余沿用按轻重分的颜色。 */
.event-tag.tag-progress { --el-tag-text-color: #2563eb; --el-tag-bg-color: #eff6ff; --el-tag-border-color: #bfdbfe; }
.event-tag.tag-claimed { --el-tag-text-color: #7c3aed; --el-tag-bg-color: #f5f3ff; --el-tag-border-color: #ddd6fe; }
.event-tag.tag-handoff { --el-tag-text-color: #0e7490; --el-tag-bg-color: #ecfeff; --el-tag-border-color: #a5f3fc; }
.event-tag.tag-comment { --el-tag-text-color: #b45309; --el-tag-bg-color: #fffbeb; --el-tag-border-color: #fde68a; }
.event-tag.tag-started { --el-tag-text-color: #0f766e; --el-tag-bg-color: #f0fdfa; --el-tag-border-color: #99f6e4; }
.event-tag.tag-subtask { --el-tag-text-color: #4f46e5; --el-tag-bg-color: #eef2ff; --el-tag-border-color: #c7d2fe; }
html.dark .event-tag.tag-progress { --el-tag-text-color: #93c5fd; --el-tag-bg-color: #172554; --el-tag-border-color: #1e3a8a; }
html.dark .event-tag.tag-claimed { --el-tag-text-color: #c4b5fd; --el-tag-bg-color: #2e1065; --el-tag-border-color: #4c1d95; }
html.dark .event-tag.tag-handoff { --el-tag-text-color: #67e8f9; --el-tag-bg-color: #083344; --el-tag-border-color: #155e75; }
html.dark .event-tag.tag-comment { --el-tag-text-color: #fcd34d; --el-tag-bg-color: #451a03; --el-tag-border-color: #78350f; }
html.dark .event-tag.tag-started { --el-tag-text-color: #5eead4; --el-tag-bg-color: #042f2e; --el-tag-border-color: #115e59; }
html.dark .event-tag.tag-subtask { --el-tag-text-color: #a5b4fc; --el-tag-bg-color: #1e1b4b; --el-tag-border-color: #3730a3; }
.event-lead { color: var(--el-text-color-secondary); }
/* 一轮一段：新的一轮在上面，段与段之间留一道细分隔。 */
.event-groups { display: flex; flex-direction: column; }
.older-events { margin-top: 10px; text-align: center; }
.event-groups > .events + .events { margin-top: 12px; padding-top: 12px; border-top: 1px dashed var(--el-border-color-lighter); }
.comment-box { display: flex; gap: 8px; align-items: flex-end; }
.comment-box .el-input { flex: 1; min-width: 0; }

/* 折叠块在面板里：不再套一层边距和边线，标题和栏目标题一样。 */
.task-detail :deep(.el-collapse) { padding: 0; border: 0; --el-collapse-header-height: 44px; }
.task-detail :deep(.el-collapse-item__header) { font-size: 14px; }
.task-detail :deep(.el-collapse-item__content) { font-size: 14px; padding-bottom: 14px; }
.task-detail :deep(.el-collapse-item:last-child .el-collapse-item__header),
.task-detail :deep(.el-collapse-item:last-child .el-collapse-item__wrap) { border-bottom: 0; }
.task-info :deep(.el-collapse-item__header) { height: auto; min-height: 0; line-height: 1.6; font-size: 15px; border-bottom: 0; }
.task-info :deep(.el-collapse-item__content) { padding: 10px 0 0; font-size: 15px; }
.info { display: grid; grid-template-columns: max-content minmax(0, 1fr); gap: 10px 20px; margin: 0; }
.info-row { display: grid; grid-template-columns: subgrid; grid-column: 1 / -1; align-items: baseline; }
.info dt { color: var(--el-text-color-secondary); font-size: 13px; }
.info dd { display: flex; flex-wrap: wrap; align-items: center; gap: 6px 8px; margin: 0; min-width: 0; }

.task-actions-wrap { display: flex; flex-direction: column; gap: 8px; }
.task-actions-slot:empty { display: none; }
.task-actions { display: flex; flex-wrap: wrap; gap: 8px; }
.task-actions .el-button + .el-button { margin-left: 0; }
.assign-box { display: flex; flex-direction: column; gap: 8px; padding: 12px; border: 1px solid var(--el-border-color); border-radius: 10px; }
.handover { display: flex; flex-direction: column; gap: 4px; }
.handover .el-radio { height: auto; min-height: 28px; margin-right: 20px; white-space: normal; }
.handover-left { margin: 0; padding-left: 18px; font-size: 13px; line-height: 1.7; }
.not-allowed { margin: 0; color: var(--el-color-danger); font-size: 13px; }
.assign-actions { display: flex; justify-content: flex-end; gap: 8px; }
.task-messages, .runs { padding-left: 20px; margin: 4px 0; }
.runs li + li { margin-top: 8px; }
.raw-event { padding: 8px 0; border-bottom: 1px dashed var(--el-border-color-lighter); }
@media (max-width: 640px) {
  .task-detail.cm-panel { padding: 14px; }
  .task-body, .task-side { gap: 12px; }
  /* 手机上编号和标题连着排，标题长了自然折行。 */
  .task-head h1 { display: block; font-size: 19px; }
  .task-head h1 :deep(.task-status-icon) { margin-right: 6px; }
  .head-code { margin-right: 8px; }
}
</style>
