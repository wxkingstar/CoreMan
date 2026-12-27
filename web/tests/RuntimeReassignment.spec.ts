import type { VueWrapper } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { afterEach, beforeEach, describe, expect, it } from 'vitest'
import RuntimeEvacuateDialog from '@/components/RuntimeEvacuateDialog.vue'
import RuntimeRebalanceDialog from '@/components/RuntimeRebalanceDialog.vue'
import RuntimeSeatsDialog from '@/components/RuntimeSeatsDialog.vue'
import { i18n } from '@/i18n'
import { httpFailure, recordHttp, type SentRequest } from './httpRecorder'
import { all, answerBox, button, cleanPage, click, notices, open, q, type } from './pageDom'

// 这里的操作都会让员工换运行时或换账号：看的是真正发出去的请求，不替换接口模块。
const t = i18n.global.t
let wrapper: VueWrapper | undefined
afterEach(() => { wrapper?.unmount(); wrapper = undefined; cleanPage() })

const writes = (sent: SentRequest[]) => sent.filter(r => !r.line.startsWith('GET'))

describe('moving everyone off a runtime', () => {
  const item = (name: string, status: string, reason: string | null = null) => ({
    bot_id: name, bot_key: name, bot_name: name, from_runtime: 'node-1 / claude', status, reason, task_id: null,
    target: status === 'planned' || status === 'queued'
      ? { relay_id: 'r2', runtime: 'node-2 / claude', provider: 'claude', account: 'b@example.com', tier: 3, lossy: false, capacity: 'ok' } : null,
  })
  const report = (dryRun: boolean, items: ReturnType<typeof item>[]) => ({
    node: { id: 'n1', name: 'node-1' }, provider: null, dry_run: dryRun, cross_backend: false, items, assistants: 0, cross_only: 0,
    left_behind: { sessions: 0, background_runs: 0 },
    counts: Object.fromEntries(items.map(i => [i.status, items.filter(x => x.status === i.status).length])),
  })
  const PREVIEW = 'POST /api/admin/runtime-nodes/n1/evacuate?dry_run=true'
  const EXECUTE = 'POST /api/admin/runtime-nodes/n1/evacuate'
  const node = { id: 'n1', name: 'node-1', capabilities: {}, backends: [{ id: 'r1', model_provider: 'claude', bot_count: 1 }] }
  const confirm = () => q<HTMLButtonElement>('[data-test="evacuate-confirm"]')
  /** 后端没收到 dry_run 就当真的执行，与实际接口一致。 */
  async function show(execute: () => unknown) {
    const sent = recordHttp(r => r.line === PREVIEW ? report(true, [item('demo-bot', 'planned')]) : execute())
    wrapper = await open(RuntimeEvacuateDialog, { node, visible: true })
    return sent
  }

  it('only previews when opened and moves people after the confirmation', async () => {
    const sent = await show(() => report(false, [item('demo-bot', 'queued')]))
    expect(sent.map(r => r.line)).toEqual([PREVIEW])
    await click(confirm())
    expect(sent.map(r => r.line)).toEqual([PREVIEW, EXECUTE])
    expect(notices()).toEqual([`success: ${t('autoSwitch.evacuate.queued', { n: 1 })}`])
  })

  it('warns instead of reporting success when nobody was queued', async () => {
    await show(() => report(false, [item('demo-bot', 'skipped', '已有切换在进行')]))
    await click(confirm())
    expect(notices()).toEqual([`warning: ${t('autoSwitch.evacuate.noneQueued')}`])
  })

  it('reports a failed move and lets it be tried again', async () => {
    let failing = true
    const sent = await show(() => {
      if (failing) throw httpFailure(503, '服务暂不可用')
      return report(false, [item('demo-bot', 'queued')])
    })
    await click(confirm())
    expect(notices()).toEqual(['error: 服务暂不可用'])
    expect(wrapper!.emitted('changed')).toBeUndefined()
    expect(confirm()!.disabled).toBe(false)
    failing = false
    await click(confirm())
    expect(writes(sent).filter(r => r.line === EXECUTE)).toHaveLength(2)
    expect(wrapper!.emitted('changed')).toHaveLength(1)
  })
})

describe('reassigning runtimes by remaining quota', () => {
  const side = (n: number) => ({ relay_id: `r${n}`, runtime: `node-${n} / claude`, provider: 'claude', model: 'claude-demo' })
  const item = (name: string, extra: object = {}) => ({
    bot_id: `id-${name}`, bot_key: name, name, avatar_url: null, model_pinned: false, weekly_tokens: 1000, messages: 9,
    changed: true, movable: true, reason: 'over', lossy: false, from: side(1), to: side(2), ...extra,
  })
  const plan = {
    computed_at: '2026-01-01T00:00:00Z', target_pct: 90, fill_pct: 70, priority: ['claude'], assistants: 0, pools: [],
    items: [item('first'), item('second'), item('stays', { changed: false, reason: 'fits', to: side(1) })],
  }
  const PLAN = 'GET /api/admin/runtime-rebalance'
  const APPLY = 'POST /api/admin/runtime-rebalance/apply'
  const move = (name: string) => ({ bot_id: `id-${name}`, from_relay_id: 'r1', to_relay_id: 'r2', model: 'claude-demo' })
  const save = () => q<HTMLButtonElement>('[data-test="rebalance-save"]')!
  const box = (name: string) => all('[data-test="rebalance-items"] .el-table__body tr')
    .find(row => row.querySelector('a')?.textContent?.trim() === name)!.querySelector<HTMLInputElement>('.el-checkbox__original')!
  async function show(apply: () => unknown = () => ({ items: [], counts: { queued: 2 } })) {
    const sent = recordHttp(r => r.line === PLAN ? structuredClone(plan) : apply())
    wrapper = await open(RuntimeRebalanceDialog, { visible: true })
    return sent
  }

  it('changes nothing when the confirmation is cancelled', async () => {
    const sent = await show()
    await click(save())
    await answerBox('cancel')
    expect(writes(sent)).toEqual([])
    expect(wrapper!.emitted('changed')).toBeUndefined()
    expect(wrapper!.emitted('update:visible')).toBeUndefined()
  })

  it('keeps the unchecked employee unchecked after showing everyone and back', async () => {
    const sent = await show()
    await click(box('second'))
    const toggle = q<HTMLInputElement>('[data-test="runtime-rebalance-dialog"] .el-switch__input')!
    await click(toggle)
    expect(all('[data-test="rebalance-items"] .el-table__body a').map(a => a.textContent!.trim())).toEqual(['first', 'second', 'stays'])
    expect([box('first').checked, box('second').checked]).toEqual([true, false])
    await click(toggle)
    expect([box('first').checked, box('second').checked]).toEqual([true, false])
    expect(save().textContent!.trim()).toBe(t('runtimeRebalance.save', { n: 1 }))
    await click(save())
    await answerBox('confirm')
    expect(writes(sent)).toMatchObject([{ line: APPLY, body: { moves: [move('first')] } }])
  })

  // 没权限、正在切换的都不会报错，只在结果里带着原因：不列出来就会被当成全部换好了。
  it.each(['denied', 'skipped', 'failed'])('names the employee whose move was %s and computes again', async (status) => {
    const sent = await show(() => ({
      items: [{ bot_id: 'id-first', status: 'queued', reason: null, task_id: 7 }, { bot_id: 'id-second', status, reason: '这位员工排不上', task_id: null }],
      counts: { queued: 1, [status]: 1 },
    }))
    await click(save())
    await answerBox('confirm')
    expect(notices()).toEqual([`success: ${t('runtimeRebalance.queued', { n: 1 })}`])
    const shown = all('.el-message-box__message').pop()!.textContent!.trim().split('\n')
    expect(shown).toEqual([t('runtimeRebalance.partial', { n: 1 }), 'second：这位员工排不上'])
    await answerBox('confirm')
    expect(sent.map(r => r.line)).toEqual([PLAN, APPLY, PLAN])
    expect(wrapper!.emitted('changed')).toHaveLength(1)
    expect(wrapper!.emitted('update:visible')).toBeUndefined()
  })

  it('does not report success when nobody was queued', async () => {
    await show(() => ({
      items: ['first', 'second'].map(name => ({ bot_id: `id-${name}`, status: 'denied', reason: '没有权限', task_id: null })), counts: { denied: 2 },
    }))
    await click(save())
    await answerBox('confirm')
    expect(notices()).toEqual([])
    expect(all('.el-message-box__message').pop()!.textContent!.trim().split('\n'))
      .toEqual([t('runtimeRebalance.partial', { n: 2 }), 'first：没有权限', 'second：没有权限'])
  })

  it('reports a failed submission and can be submitted again', async () => {
    const sent = await show(() => { throw httpFailure(503, '服务暂不可用') })
    await click(save())
    await answerBox('confirm')
    expect(notices()).toEqual(['error: 服务暂不可用'])
    expect(save().classList.contains('is-loading')).toBe(false)
    expect(wrapper!.emitted('changed')).toBeUndefined()
    expect(wrapper!.emitted('update:visible')).toBeUndefined()
    await click(save())
    await answerBox('confirm')
    expect(writes(sent)).toHaveLength(2)
  })

  it('shows why no plan could be computed and computes on request', async () => {
    let failing = true
    recordHttp(() => {
      if (failing) throw httpFailure(503, '算不出方案')
      return structuredClone(plan)
    })
    wrapper = await open(RuntimeRebalanceDialog, { visible: true })
    const dialog = q('[data-test="runtime-rebalance-dialog"]')!
    expect(dialog.querySelector('.el-alert')!.textContent).toContain('算不出方案')
    expect(save().disabled).toBe(true)
    failing = false
    await click(button(t('runtimeRebalance.recompute')))
    expect(dialog.querySelector('.el-alert')).toBeNull()
    expect(save().textContent!.trim()).toBe(t('runtimeRebalance.save', { n: 2 }))
  })
})

describe('login seats of a runtime', () => {
  const seat = (id: string, active: boolean) => ({ id, label: id, account: `${id}@example.com`, login: 'ready', active })
  const seats = [seat('default', true), seat('aaaaaaaaaaaa', false), seat('bbbbbbbbbbbb', false)]
  const node = { id: 'n1', name: 'node-1', backends: [], capabilities: { claude: { installed: true, login: 'ready', seat_switch_v1: true, seats } } }
  const at = (test: string) => q<HTMLButtonElement>(`[data-test="${test}"]`)
  beforeEach(() => { setActivePinia(createPinia()) })

  it('removes the chosen seat after the confirmation', async () => {
    const sent = recordHttp(() => ({ seats: [seats[0], seats[2]] }))
    wrapper = await open(RuntimeSeatsDialog, { node, visible: true })
    await click(at('remove-aaaaaaaaaaaa'))
    // 确认框写明是哪个席位，这时还没有发出请求。
    expect(q('.el-message-box')!.textContent).toContain(t('runtimeSeats.removeConfirm', { name: 'aaaaaaaaaaaa' }))
    expect(sent).toEqual([])
    await answerBox('confirm')
    expect(sent.map(r => r.line)).toEqual(['DELETE /api/admin/runtime-nodes/n1/claude/seats/aaaaaaaaaaaa'])
    expect(at('remove-aaaaaaaaaaaa')).toBeNull()
    expect(at('remove-bbbbbbbbbbbb')).not.toBeNull()
    expect(notices()).toEqual([`success: ${t('runtimeSeats.removed')}`])
    expect(wrapper.emitted('changed')).toHaveLength(1)
  })

  // 刚添加的席位会在本页补着显示，移除后不能再补回来。
  it('does not bring back a seat that was just added and then removed', async () => {
    const added = { ...seat('cccccccccccc', false), account: '', login: 'required' }
    recordHttp(r => r.line.startsWith('DELETE') ? { seats } : { seat_id: added.id, seats: [...seats, added] })
    wrapper = await open(RuntimeSeatsDialog, { node, visible: true })
    await type(q<HTMLInputElement>('input[data-test="seat-label-claude"], [data-test="seat-label-claude"] input'), 'spare')
    await click(at('seat-add-claude'))
    await click(at('remove-cccccccccccc'))
    await answerBox('confirm')
    expect(at('remove-cccccccccccc')).toBeNull()
    expect(at('remove-aaaaaaaaaaaa')).not.toBeNull()
  })

  it('keeps the seat listed when removing it fails', async () => {
    recordHttp(() => { throw httpFailure(409, '席位正在使用') })
    wrapper = await open(RuntimeSeatsDialog, { node, visible: true })
    await click(at('remove-aaaaaaaaaaaa'))
    await answerBox('confirm')
    expect(notices()).toEqual(['error: 席位正在使用'])
    expect(at('remove-aaaaaaaaaaaa')).not.toBeNull()
    expect(wrapper.emitted('changed')).toBeUndefined()
  })

  it.each(['activate', 'pause', 'remove'])('does not %s the seat when the confirmation is cancelled', async (action) => {
    const sent = recordHttp(() => ({ seats, moving: true, auto_switch_mode: 'on' }))
    wrapper = await open(RuntimeSeatsDialog, { node, visible: true })
    await click(at(`${action}-aaaaaaaaaaaa`))
    await answerBox('cancel')
    expect(sent).toEqual([])
    expect(wrapper.emitted('changed')).toBeUndefined()
  })
})
