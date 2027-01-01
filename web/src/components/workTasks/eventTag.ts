/** 「经过」里每条记录句首的类型标签：按记录类型（kind）认，不从文字里猜；不认识的类型不打标签。 */
export type EventTagType = 'primary' | 'success' | 'warning' | 'danger' | 'info'

const TAGS: Record<string, [label: string, type: EventTagType]> = {
  created: ['created', 'info'],
  mirrored: ['created', 'info'],
  handoff: ['handoff', 'primary'],
  pick: ['handoff', 'primary'],
  claimed: ['claimed', 'primary'],
  accept: ['claimed', 'primary'],
  accept_try_ai: ['handoff', 'primary'],
  card_passed: ['handoff', 'primary'],
  handle: ['claimed', 'primary'],
  local_take: ['claimed', 'primary'],
  local_ready: ['delivered', 'success'],
  local_return: ['handoff', 'primary'],
  rerun: ['claimed', 'primary'],
  started: ['started', 'info'],
  progress: ['progress', 'primary'],
  stage: ['progress', 'primary'],
  plan: ['progress', 'primary'],
  test_write: ['progress', 'primary'],
  test_items: ['progress', 'primary'],
  approved_write: ['progress', 'primary'],
  comment: ['comment', 'info'],
  asked: ['asked', 'warning'],
  question: ['asked', 'warning'],
  approval_request: ['asked', 'warning'],
  ask_reminded: ['reminded', 'warning'],
  answer: ['answer', 'success'],
  approved: ['answer', 'success'],
  approve_decline: ['answer', 'success'],
  approve_other: ['answer', 'success'],
  approve_self: ['answer', 'success'],
  waiting: ['waiting', 'warning'],
  submitted: ['review', 'warning'],
  review: ['review', 'warning'],
  delivered: ['delivered', 'success'],
  done: ['done', 'success'],
  stuck: ['stuck', 'danger'],
  failed: ['failed', 'danger'],
  start_failed: ['failed', 'danger'],
  resume_failed: ['failed', 'danger'],
  approve_failed: ['failed', 'danger'],
  approval_unsent: ['failed', 'danger'],
  rerun_failed: ['failed', 'danger'],
  missing_report: ['failed', 'danger'],
  card_unreached: ['failed', 'danger'],
  write_card: ['reminded', 'warning'],
  due_soon: ['dueSoon', 'warning'],
  overdue: ['overdue', 'danger'],
  reopened: ['reopened', 'warning'],
  cancelled: ['cancelled', 'info'],
  cascade: ['cancelled', 'info'],
}

// 拆出来问人的子任务（「问王五（T-9）：……」）也是提问；别的拆子任务是「拆分」。
const ASKED_PERSON = /^问.+（T-\d+）：/

export function eventTag(kind: string, text = ''): { label: string; type: EventTagType } | null {
  if (kind === 'subtask') return ASKED_PERSON.test(text) ? { label: 'asked', type: 'warning' } : { label: 'subtask', type: 'info' }
  const hit = TAGS[kind]
  return hit ? { label: hit[0], type: hit[1] } : null
}

/**
 * 把一句「动作：内容」拆开（如「卡住了：缺权限」「张三问李雷：要不要……」），页面上动作淡一些、内容正常。
 * 冒号前太长的不拆，免得把正文里的冒号当分隔。
 */
export function splitLead(text: string): [lead: string, body: string] {
  const at = text.indexOf('：')
  if (at <= 0 || at > 24 || at === text.length - 1) return ['', text]
  return [text.slice(0, at + 1), text.slice(at + 1)]
}
