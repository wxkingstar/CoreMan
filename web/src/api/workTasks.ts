import { call, callRaw, http } from './client'

export type WorkTaskStatus = 'shadow' | 'todo' | 'in_progress' | 'waiting' | 'review' | 'done' | 'cancelled'
export type WorkTaskView = 'needs_me' | 'created' | 'watching' | 'all'
export interface WorkTaskBot { id: string; name: string }
export interface WorkTaskActor { type: 'human' | 'bot'; id: string; name: string }
export interface WorkTaskOption { key: string; label: string }
/** 待选择事项：网页和飞书卡片上是同一份，任一处先回答即生效。 */
export interface WorkTaskAskItem {
  key: string; question: string; options: WorkTaskOption[]
  /** 推荐的选项 key；没有推荐时是空字符串。 */
  recommended: string
}
export interface WorkTaskPlanPr {
  number: number; title: string; url: string; by: string
  /** 那件任务的放行人同意的是复测通过后再上线，现在还没通过。 */
  untested?: boolean
}

export interface WorkTaskReleasePlan {
  prs?: WorkTaskPlanPr[]
  count?: number
  rolled_back?: WorkTaskPlanPr[]
  rolled_back_count?: number
  /** 会撤下的提交查不到对应的 PR 时：有几个。 */
  rolled_back_commits?: number
  online?: string
  target?: string
  /** 拿不到线上版本、或没查成：原因。 */
  unknown?: string
  error?: string
  same?: boolean
  unrecorded?: boolean
  /** 主干上看不出是哪个 PR 的提交；改动太多、没有列全。 */
  others?: string[]
  others_count?: number
  incomplete?: boolean
}

/** 合并卡上的一个 PR：GitHub 链接、分支测试环境、评审报告（旧卡没有）、平台读到的标题和提交。 */
export interface WorkTaskAskMerge {
  pr_url: string
  /** 轻量通道可以不给。 */
  preview_url?: string
  report_url?: string
  report_commit?: string
  title: string
  head: string
  /** 报告不是当前提交的、之后只同步了主干或只改了测试时：报告基于哪个提交。 */
  report_note?: string
  /** 没有人验收过、AI 员工自己定的免验收：它写的理由。 */
  waived?: string
  /** 有人验收时说有问题、还没复验通过：谁说了什么。 */
  disputed?: string
  /** 轻量通道：小改动，平台从 GitHub 读的 diff 直接放在卡上。 */
  light?: boolean
  lines?: number
  files?: string[]
  patch?: string
  /** 仓库登记了发布步骤：点一次同意，合并后接着发到这个环境；直接上线的列出一起上线的改动。 */
  release?: { env: string; plan?: WorkTaskReleasePlan; verify?: boolean } & WorkTaskReleaseWarnings
  /** 登记了发布步骤、但这次只合并：表结构改动（schema）、涉及钱和价格（money）的另外问，或等别的仓库发正式时一起发（with）。 */
  held?: { repo: string; env: string; why: 'schema' | 'money' | 'with' | 'wait'; after?: string[]
    /** wait：要等别的 PR 先上线，等什么。 */
    wait?: string }
  /** 涉及钱、价格、预约报价的一句说明；不涉及是空的，以前的卡没有。 */
  money?: string
  /** 员工写给放行人看的两句：改了什么、影响谁；哪些没测到。没写的没有。 */
  changes?: string
  untested?: string
  /** 改到的数据库迁移文件；没能读到改了哪些文件的写 migrations_unknown。 */
  migrations?: string[]
  migrations_unknown?: boolean
  /** 上次同意之后变了哪几个文件，所以重新问。 */
  changed?: string
  /** 不是合进默认分支的 PR：合进哪个分支。合并后不会上线。 */
  into?: string
  /** 谁在什么时候验收通过的：平台按验收记录写。 */
  accepted?: { who: string; at: string }[]
  /** 发卡前已经合并了，只差发布。 */
  merged?: boolean
  /** 一张卡问几个 PR 时的其余 PR，按要做的顺序。 */
  more?: WorkTaskAskMerge[]
}

/** 点同意发布之前要看到的：是不是正式环境、主干构建没过、带哪几个 PR 的表结构改动。 */
export interface WorkTaskReleaseWarnings {
  /** 登记的最后一个环境，就是正式环境。 */
  last?: boolean
  broken?: { sha: string; note: string }
  /** 合并后在测试环境的复测没通过、没等到结论。 */
  retest?: string
  schema?: { prs: { number: number; title: string; url: string }[]; unknown?: boolean }
  /** 登记了执行表结构改动用的输入：点了同意，发布时一起执行。 */
  migrate?: Record<string, string>
}

/** 发布卡上的一个仓库：发哪个仓库、哪个环境（和版本），测试报告。 */
export interface WorkTaskAskRelease extends WorkTaskReleaseWarnings {
  repo_url: string
  owner: string
  repo: string
  env: string
  tag?: string
  report_url?: string
  /** 平台发卡前查的发布范围：这次会一起上线哪些 PR（没配查询时没有）。 */
  plan?: WorkTaskReleasePlan
  /** 平台看着线上已经包含、调度员查到其实没有：依据。 */
  evidence?: string
  /** 员工写给放行人看的两句：改了什么、影响谁；哪些没测到。 */
  changes?: string
  untested?: string
  /** 仓库登记的发布流程：有的话平台触发、跟到跑完。 */
  workflow?: string
  /** 一张卡问几个仓库时的其余仓库，按要做的顺序。 */
  more?: WorkTaskAskRelease[]
}

export interface WorkTaskAsk {
  id: string; kind: string; to: WorkTaskActor | null; question: string; why: string
  /** 和飞书卡片开头一样的几句：要他做什么、点了之后会怎样、为什么找他；没有的不带。 */
  guide?: { todo?: string; then?: string; why?: string }
  /** 派给他做的事的正文（步骤、链接），Markdown。 */
  body?: string
  /** 问的员工写的背景（太长的截断）。 */
  context?: string
  /** 背景全文，保留原来的分行；任务页上展示这一份。 */
  context_full?: string
  /** 点「同意，交给 AI 做」之前要看清的方案：谁、做什么、影响、怎么核对和回滚。 */
  proposal?: {
    bot_id: string; bot_name: string; action: string; impact: string; verify: string; rollback: string
    /** 同意后 AI 直接执行、不再另发确认卡的业务系统操作，给人看的几行；老的批准没有。 */
    writes?: string[]
  } | null
  /** 只能由人动手的事：为什么 AI 员工做不了。 */
  human_only?: string
  /** 他自己做时照着做的方案；AI 卡住要他处理时写明的要做什么、去哪做。 */
  doing?: { action: string; impact?: string; verify?: string; rollback?: string } | null
  steps?: { todo?: string; where?: string } | null
  merge?: WorkTaskAskMerge | null
  release?: WorkTaskAskRelease | null
  /** 点「通过」会一起开工的事；AI 员工交付的到什么时候自动通过，`held` 是为什么先不自动通过。 */
  follow?: WorkTaskFollowUp[]
  auto_pass_at?: string | null; held?: string
  /** 他什么时候点的「收到」；说「不用做」的到什么时候没回应就自动关闭。 */
  received_at?: string | null; auto_close_at?: string | null
  /** 点了这几个选项这件事就结束、下面没结束的一并取消。 */
  closes?: string[]
  /** 线上验收：发布卡写上线后盯什么，或为什么不做。 */
  watch?: { label: string; text: string }[]
  /** 验收卡：选项是「验收通过」，不通过的写哪里有问题。 */
  acceptance?: boolean
  /** 验收卡逐条照着看的：打开哪里（可能没有链接）、应该看到什么；改了什么、哪些没测到，没写的是空的。 */
  checks?: { open: string; url?: string; expect: string }[]
  changes?: string; untested?: string
  /** 调度员先定下、不等人答的：每条默认是它定的那样，还能改。 */
  notice?: boolean
  options: WorkTaskOption[]; other: boolean; needs_text: string[]; mine: boolean
  /** 选了还要选交给谁的选项（转给别人、改派）。 */
  needs_assignee?: string[]
  /** 「其他」叫什么：要不要接时是「有话要问」。 */
  other_label?: string
  /** 对方附的话；选「其他」写过、已经收到的话。 */
  said?: string; noted?: string
  /** 代替了哪几张旧卡、改了什么、第几条和之前一样。 */
  replaces?: { codes: string[]; note: string; same: number[] } | null
  /** 一次问好几条：每条点一个选项、可写备注，用选项 `items` 一起提交；没有时是空数组。 */
  items?: WorkTaskAskItem[]
  /** 被问的人自己，或代表人、平台管理员代答。 */
  can_answer: boolean
}
/** 给人看的那一层。 */
export interface WorkTask {
  code: string; title: string; summary: string; status: WorkTaskStatus; source: string
  /** 自动记下的账本记录（API 任务、求助）：只读。 */
  mirror: boolean
  platform: string | null; chat_id: string | null; requester_name: string
  requester: WorkTaskActor | null; principal: WorkTaskActor | null
  assignee: WorkTaskActor | null; returned_to?: WorkTaskActor | null; reviewer: WorkTaskActor | null; dispatcher: WorkTaskBot | null
  review_required: boolean; priority: 'normal' | 'high' | 'urgent'; due_at: string | null
  start_mode: 'auto' | 'manual'; claimed_at: string | null; needs_drive: boolean
  /** 现在在谁手上、等什么：一句话。 */
  now: string
  ask: WorkTaskAsk | null; can_manage: boolean; related_codes: string[]
  /** 在等子任务：能管这件事的人可以叫 AI 员工看一下。 */
  can_wake?: boolean
  /** 人暂停了：能管这件事的人可以点「继续推进」。 */
  can_resume?: boolean
  /** 产出物（给人看）。 */
  artifacts: { title: string; url: string }[]
  created_at: string; updated_at: string; closed_at: string | null
  /** 列表里才有：这件事下面拆了几步、做完几步，几个要人定的决策点、还有几个没定。 */
  steps?: number; steps_done?: number; decisions?: number; decisions_open?: number
}
/** 这件事的一个 PR；`name` 是「仓库#编号」，`branch` 看不到时是空的。 */
export interface WorkTaskPr { name: string; url: string; branch: string; at: string | null; state: 'open' | 'merged' | 'closed' }
export interface WorkTaskEvent {
  id: number; kind: string; actor_type: 'human' | 'bot' | 'system'; actor_name: string
  human_text: string; agent_detail: Record<string, unknown>; created_at: string
  /** 给人看的里程碑；其余是 AI 员工的流水，「经过」里默认不显示。 */
  milestone: boolean
}
export interface WorkTaskRun {
  id: number; bot: WorkTaskBot | null; trigger: string; triggered_by: Record<string, unknown>
  status: string; outcome: string; session_key: string; chat_task_id: number
  started_at: string; ended_at: string | null
  /** 这一轮用的模型；带档位的任务另有按档位应该用的，和不一致的原因。 */
  model: string | null; effort: string | null; tier: string | null
  planned_model: string | null; planned_effort: string | null; model_note: string | null
}
/** 全貌里的一步：一件子任务，或一个问过人的问题。 */
export interface WorkTaskStep {
  code: string; title: string; status: WorkTaskStatus
  kind: 'running' | 'waiting_human' | 'done' | 'cancelled'
  question: boolean; assignee: WorkTaskActor | null
  /** 开始时间（没领取过的是创建时间）。 */
  since: string; closed_at: string | null
  /** 后面跟的一句：做完的是结果，在等人的是等谁，在做的是最近一次进展（`note_at` 是它的时间）。 */
  note: string; note_at: string | null
  /** 牵头员工拆步骤时写的阶段；没写是空。 */
  phase: string
  /** 看着在做、其实没在动：排队太久、上一轮结束没接着做、运行心跳断了。 */
  stalled: WorkTaskStalled | null
}
export interface WorkTaskStalled { kind: 'queued' | 'idle' | 'lost'; since: string }
/** 任务页首屏的全貌，和群里的进展卡同一套分块。 */
/** 交付后安排给 AI 员工、等人选做不做的一条；code 是已经建成的任务（没开成的才有）。 */
export interface WorkTaskFollowUp { key?: string; code: string; to_name: string; text: string; start_at?: string; choice?: string }
export type FollowUpPick = 'do' | 'skip' | 'later'

export interface WorkTaskOverview {
  state: 'need_human' | 'running' | 'todo' | 'done' | 'cancelled' | 'shadow'
  /** 这件事自己（没拆步骤时）是不是没在动。 */
  stalled: WorkTaskStalled | null
  steps_done: number; steps_total: number
  /** 这件事自己和它下面各层还没人答的问题。 */
  asks: (WorkTaskAsk & { code: string; title: string })[]
  doing: WorkTaskStep[]; plan: string[]; done: WorkTaskStep[]
  /** 办完后还要人处理的事：每件带上办没办、谁勾的，或者建成了哪个任务。 */
  aftercare: { kind: 'check' | 'decide' | 'todo' | 'ai' | 'notice'; to_name: string; text: string; code: string; status: string; choice?: 'open' | 'skip' | 'later' | 'archived' | '' }[]
  /** 其中安排给 AI 员工、还没开工的清单，逐条选做不做。 */
  follow?: WorkTaskFollowUp[]
  /** 这件事上上下下定过的事：谁、什么时候、答了什么；`notice` 是调度员先定下、没人改的。 */
  decisions: { code: string; question: string; by: string; at: string | null; answer: string; notice?: boolean }[]
  latest: { text: string; at: string; actor_name: string } | null
}
/** AI 员工牵头的事转交给人时：能换人的卡（`only` 是只能换给谁，null 不限），没结束的子任务和没答的问题。 */
export interface WorkTaskHandover {
  cards: { code: string; question: string; to: WorkTaskActor | null; only: string[] | null }[]
  steps: WorkTaskLeft[]; questions: WorkTaskLeft[]
}
export interface WorkTaskLeft { code: string; title: string; status: WorkTaskStatus; who: string }
export interface WorkTaskDetail extends WorkTask {
  watching: boolean; watchers: { id: string; name: string }[]
  /** 提到的成员名字 → 头像地址（没头像的不在里面）。 */
  avatars?: Record<string, string>
  parent: { code: string; title: string } | null; children: WorkTask[]
  /** 按批交付的：没做完的和后来报的接着在哪件里做。 */
  continued_in?: string | null
  /** 下面还在执行的任务：关这件时会被一并叫停、取消，关之前提示。 */
  running_descendants?: { code: string; title: string }[]
  handover?: WorkTaskHandover | null
  local_dev?: WorkTaskLocalDev | null
  /** 这件事的 PR 和分支，开着的在前；子任务只有它自己开的。 */
  prs?: WorkTaskPr[]
  overview: WorkTaskOverview
  /** 新建或指派时选了现在开工但没开成的原因（只在那一次的返回里有）。 */
  start_error?: string
  /** 页面上出现的别的任务编号 → 标题和状态（编号可点、旁边标状态）。 */
  linked: Record<string, { title: string; status: WorkTaskStatus }>
  events: WorkTaskEvent[]
  /** 按 after_event 只取了之后的经过时回带那个编号：events 是增量，要接在已有的后面。 */
  events_after?: number
  /** 按 events_limit 只给了最近一段经过时为 true：更早的用 events() 往前翻。 */
  events_more?: boolean
  /** 给 Agent 看的那一层：页面上默认折叠。 */
  agent: {
    brief: string; digest: string; report: string
    waiting_on: Record<string, unknown> | null; tier: string | null; tier_reason: string | null
    runs: WorkTaskRun[]
    decision: {
      id: number; probability: number | null; outcome: string
      recent_messages: { sender: string; sender_kind: string; text: string }[]
      dispatch: Record<string, unknown> | null; created_at: string
    } | null
  }
}
/** 等本人确认（或刚处理过）的业务系统写操作全文：群里的确认卡只写摘要，这里只给本人看。 */
export interface WorkTaskWrite {
  id: string; systems: string; count: number
  status: 'open' | 'submitted' | 'cancelled' | 'expired'; text: string
}
export interface WorkTaskQuery {
  view?: WorkTaskView; status?: string; q?: string; include_shadow?: boolean; before_id?: number; limit?: number
  /** 把自动记下的接口任务、求助也列出来（默认不列）。 */
  records?: boolean
  /** 只看还没结束的。 */
  unfinished?: boolean
}
/** 有人把开发接到自己电脑上做：谁、到哪一步；`can_act` 是我能不能说改好了、交回 AI 员工。 */
export interface WorkTaskLocalDev { user_id: string; name: string; at: string; state: 'working' | 'ready'; can_act: boolean }
/** AI 员工牵头的事转交给人：只换个人点某张卡（`card` 是那件的编号），或整件事由他负责、没结束的停掉还是继续。 */
export interface HandoverIn { mode?: 'card' | 'whole'; card?: string; children?: 'stop' | 'keep' }
export interface AssigneeIn { type: 'human' | 'bot'; id: string }
export interface WorkTaskCreate {
  title: string; summary?: string; brief?: string; assignee?: AssigneeIn | null
  reviewer_user_id?: string | null; review_required?: boolean | null
  priority?: string; due_at?: string | null
  /** 交给 AI 员工时建好就开工。 */
  start?: boolean
}
export interface WorkTaskPatch {
  title?: string; summary?: string; brief?: string; priority?: string; due_at?: string | null
  reviewer_user_id?: string | null; review_required?: boolean
}
export interface WorkTaskStats {
  days: number
  backlog: { assignee: WorkTaskActor | null; open: number; overdue: number }[]
  by_source: { source: string; record: boolean; created: number; done: number; avg_hours: number | null }[]
  handoffs_per_task: number | null; agent_first_pass_rate: number | null; agent_reviewed: number
}
/** 任务附件：群里发给这件事的、任务页上传的。 */
export interface WorkTaskAttachment {
  id: number; filename: string; content_type: string; size: number; from: string; added_at: string | null
  /** 当前用户能不能删：上传的人，或发起人、代表人、执行人、验收人、管理员。 */
  can_delete?: boolean
}
/** `repo` 有值：存的令牌对这个仓库没有权限；空：还没有能用的令牌。 */
export interface WorkTaskSameCause { kind: string; repo: string; tasks: { code: string; title: string; repos: string[] }[] }
const base = '/api/admin/work-tasks'
const one = (code: string) => `${base}/${encodeURIComponent(code)}`
export const workTasks = {
  list: (params: WorkTaskQuery = {}) =>
    call<{
      items: (WorkTask & { id: number })[]; counts: Record<string, number>; needs_me: number
      /** 「待我处理」才有：还在进行的事里，后续步骤点到我名字的。 */
      upcoming?: { code: string; title: string; step: string }[]
      /** 「待我处理」才有：同一份 GitHub 令牌挡住的几件，在 needs_me 里只算一件。 */
      same_cause?: WorkTaskSameCause[]
    }>(http.get(base, { params })),
  /**
   * afterEvent：只要这条之后的经过（events_after 会回带它），其余字段照旧全量；定时刷新用。
   * eventsLimit：经过只给最近这么多条（更早的还有时 events_more 为 true）；首屏用。
   */
  get: (code: string, afterEvent?: number, eventsLimit?: number) =>
    call<WorkTaskDetail>(http.get(
      one(code),
      afterEvent === undefined && eventsLimit === undefined
        ? undefined
        : { params: { after_event: afterEvent, events_limit: eventsLimit } },
    )),
  /** 编号在 before 之前的最近 limit 条经过（正序）；events_more 表示再往前还有。 */
  events: (code: string, before: number, limit: number) =>
    call<{ events: WorkTaskEvent[]; events_more: boolean }>(http.get(`${one(code)}/events`, { params: { before, limit } })),
  /** 给 AI 读的纯文本（Markdown）版。 */
  markdown: (code: string) =>
    callRaw(http.get<string>(one(code), { params: { format: 'md' }, responseType: 'text' })),
  stats: (days = 30) => call<WorkTaskStats>(http.get(`${base}/stats`, { params: { days } })),
  create: (body: WorkTaskCreate) => call<WorkTaskDetail>(http.post(base, body)),
  assign: (code: string, body: { assignee: AssigneeIn; note?: string; review_required?: boolean | null; start?: boolean } & HandoverIn) =>
    call<WorkTaskDetail>(http.post(`${one(code)}/assign`, body)),
  /** 交付后还要人处理的事：勾成办了、改回没办，或者建成一件新任务。 */
  /** 叫任务上的 AI 员工开工或接着做：以点的人的身份做。 */
  start: (code: string) => call<WorkTaskDetail>(http.post(`${one(code)}/start`)),
  /** 交付后安排给 AI 员工、还没开工的按选的办；没选的算做。 */
  startFollowUps: (code: string, picks: Record<string, FollowUpPick> = {}) =>
    call<WorkTaskDetail>(http.post(`${one(code)}/start-follow-ups`, { picks })),
  answer: (
    code: string,
    body: {
      ask_id: string; option: string; text?: string
      picks?: Record<string, string>; notes?: Record<string, string>; assignee?: AssigneeIn
    },
  ) =>
    call<WorkTaskDetail>(http.post(`${one(code)}/answer`, body)),
  comment: (code: string, text: string) => call<WorkTaskDetail>(http.post(`${one(code)}/comment`, { text })),
  complete: (code: string, text: string) => call<WorkTaskDetail>(http.post(`${one(code)}/complete`, { text })),
  cancel: (code: string, text: string) => call<WorkTaskDetail>(http.post(`${one(code)}/cancel`, { text })),
  reopen: (code: string, text: string) => call<WorkTaskDetail>(http.post(`${one(code)}/reopen`, { text })),
  /** 本地这一轮改好了：叫 AI 员工安排复测、验收。 */
  ready: (code: string, text: string) => call<WorkTaskDetail>(http.post(`${one(code)}/ready`, { text })),
  /** 不在本地做了，开发交回 AI 员工。 */
  giveBack: (code: string, text: string) => call<WorkTaskDetail>(http.post(`${one(code)}/return`, { text })),
  update: (code: string, body: WorkTaskPatch) => call<WorkTaskDetail>(http.patch(one(code), body)),
  watch: (code: string, on: boolean) => call<WorkTaskDetail>(http.post(`${one(code)}/watch`, { on })),
  writes: (code: string) => call<WorkTaskWrite[]>(http.get(`${one(code)}/writes`)),
  attachments: (code: string) => call<WorkTaskAttachment[]>(http.get(`${one(code)}/attachments`)),
  attachmentUrl: (code: string, id: number) => `${one(code)}/attachments/${id}/download`,
  attachmentThumbUrl: (code: string, id: number) => `${one(code)}/attachments/${id}/thumbnail`,
  uploadAttachment: (code: string, file: File) => {
    const form = new FormData()
    form.append('file', file)
    return call<WorkTaskAttachment>(http.post(`${one(code)}/attachments`, form))
  },
  deleteAttachment: (code: string, id: number) => call<null>(http.delete(`${one(code)}/attachments/${id}`)),
}
