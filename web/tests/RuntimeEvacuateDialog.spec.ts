import { flushPromises, mount, RouterLinkStub } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { beforeEach, describe, expect, it, vi } from 'vitest'

const { item, report } = vi.hoisted(() => {
  const item = (name: string, status: string, target: Record<string, unknown> | null, reason: string | null = null) => ({
    bot_id: name, bot_key: name, bot_name: name, from_runtime: 'node-1 / claude', status, reason, task_id: null,
    target: target && { relay_id: 'r2', runtime: 'node-2 / claude', provider: 'claude', account: 'b@example.com', tier: 3, lossy: false, capacity: 'ok', ...target },
  })
  const report = (dryRun: boolean, items: ReturnType<typeof item>[], assistants = 0, extra: Record<string, unknown> = {}) => ({
    node: { id: 'n1', name: 'node-1' }, provider: null, dry_run: dryRun, cross_backend: false, items, assistants,
    cross_only: 0, left_behind: { sessions: 0, background_runs: 0 }, ...extra,
    counts: items.reduce<Record<string, number>>((all, row) => ({ ...all, [row.status]: (all[row.status] ?? 0) + 1 }), {}),
  })
  return { item, report }
})

vi.mock('@/api/runtimeNodes', () => ({ runtimeNodes: { evacuate: vi.fn() } }))
import { runtimeNodes } from '@/api/runtimeNodes'
import RuntimeEvacuateDialog from '@/components/RuntimeEvacuateDialog.vue'
import { i18n } from '@/i18n'

const node = { id: 'n1', name: 'node-1', capabilities: {}, backends: [{ id: 'r1', model_provider: 'claude', bot_count: 3 }, { id: 'r9', model_provider: 'codex', bot_count: 0 }] }
const plan = [
  item('演示00', 'planned', {}),
  item('演示01', 'planned', { runtime: 'node-3 / codex', provider: 'codex', tier: 5, lossy: true }),
  item('演示02', 'no_candidate', null, '别的节点上没有这位员工能用、且有余量的运行时'),
]

// el-dialog 渲染到 body 下，元素都从 document 里找。
const q = <T extends Element = HTMLElement>(selector: string) => document.querySelector(selector) as T | null
function open() {
  return mount(RuntimeEvacuateDialog, {
    props: { node: node as never, visible: true },
    global: { plugins: [ElementPlus, i18n], stubs: { RouterLink: RouterLinkStub } },
    attachTo: document.body,
  })
}

describe('RuntimeEvacuateDialog', () => {
  beforeEach(() => {
    document.body.innerHTML = ''
    vi.mocked(runtimeNodes.evacuate).mockReset()
  })

  it('shows where every employee would go before anything is changed', async () => {
    vi.mocked(runtimeNodes.evacuate).mockResolvedValueOnce(report(true, plan, 2) as never)
    const wrapper = open()
    await flushPromises()
    // 打开就是预览：只发 dry_run。
    expect(runtimeNodes.evacuate).toHaveBeenCalledTimes(1)
    expect(runtimeNodes.evacuate).toHaveBeenLastCalledWith('n1', { provider: null, cross_backend: false }, true)
    const text = q('[data-test="evacuate-items"]')!.textContent!
    expect(text).toContain('演示00')
    expect(text).toContain('node-2 / claude · b@example.com')
    expect(text).toContain(i18n.global.t('autoSwitch.tiers.3'))
    expect(text).toContain(i18n.global.t('autoSwitch.evacuate.status.planned'))
    expect(text).toContain(i18n.global.t('autoSwitch.evacuate.status.no_candidate'))
    expect(text).toContain('别的节点上没有这位员工能用、且有余量的运行时')
    // 要换到另一种 AI 的单独提醒；个人助理只报个数。
    expect(q('[data-test="evacuate-lossy"]')!.textContent).toContain(i18n.global.t('autoSwitch.evacuate.lossyWarning', { n: 1 }))
    expect(q('[data-test="evacuate-assistants"]')!.textContent).toContain(i18n.global.t('autoSwitch.evacuate.assistants', { n: 2 }))
    const confirm = q<HTMLButtonElement>('[data-test="evacuate-confirm"]')!
    expect(confirm.textContent).toContain(i18n.global.t('autoSwitch.evacuate.confirm', { n: 2 }))
    expect(confirm.disabled).toBe(false)
    expect(wrapper.emitted('changed')).toBeUndefined()
    wrapper.unmount()
  })

  it('queues the jobs on confirm and then shows the result instead of the button', async () => {
    vi.mocked(runtimeNodes.evacuate)
      .mockResolvedValueOnce(report(true, plan) as never)
      .mockResolvedValueOnce(report(false, [item('演示00', 'queued', {}), item('演示01', 'skipped', null, '已有切换或工作目录操作在进行')]) as never)
    const wrapper = open()
    await flushPromises()
    q<HTMLButtonElement>('[data-test="evacuate-confirm"]')!.click()
    await flushPromises()
    expect(runtimeNodes.evacuate).toHaveBeenLastCalledWith('n1', { provider: null, cross_backend: false }, false)
    expect(wrapper.emitted('changed')).toHaveLength(1)
    const text = q('[data-test="evacuate-items"]')!.textContent!
    expect(text).toContain(i18n.global.t('autoSwitch.evacuate.status.queued'))
    expect(text).toContain('已有切换或工作目录操作在进行')
    // 执行之后不能再点一次；给出去看记录的入口（带上「手动迁出」的筛选）。
    expect(q('[data-test="evacuate-confirm"]')).toBeNull()
    expect(q('[data-test="evacuate-done"]')).not.toBeNull()
    expect(wrapper.getComponent(RouterLinkStub).props('to')).toEqual({ path: '/auto-switch', query: { trigger: 'manual_evacuate' } })
    expect(q('[data-test="evacuate-close"]')!.textContent).toContain(i18n.global.t('common.close'))
    wrapper.unmount()
  })

  it('previews again when the scope is narrowed to one AI', async () => {
    vi.mocked(runtimeNodes.evacuate).mockResolvedValue(report(true, plan) as never)
    const wrapper = open()
    await flushPromises()
    const select = wrapper.findComponent('[data-test="evacuate-provider"]') as unknown as { vm: { $emit: (name: string, value: string) => void } }
    select.vm.$emit('update:modelValue', 'codex')
    select.vm.$emit('change', 'codex')
    await flushPromises()
    expect(runtimeNodes.evacuate).toHaveBeenLastCalledWith('n1', { provider: 'codex', cross_backend: false }, true)
    q<HTMLButtonElement>('[data-test="evacuate-confirm"]')!.click()
    await flushPromises()
    expect(runtimeNodes.evacuate).toHaveBeenLastCalledWith('n1', { provider: 'codex', cross_backend: false }, false)
    wrapper.unmount()
  })

  // 换到另一种 AI 要先勾选：默认不带，勾了重新预览，执行时照这次预览的范围。
  it('only moves employees to another AI after the box is ticked', async () => {
    const stuck = item('演示03', 'no_candidate', null, '别的节点上只有另一种 AI 的运行时可去（换过去模型会变），这次没有允许')
    vi.mocked(runtimeNodes.evacuate)
      .mockResolvedValueOnce(report(true, [plan[0], stuck], 0, { cross_only: 1 }) as never)
      .mockResolvedValue(report(true, [plan[0], plan[1]], 0, { cross_backend: true }) as never)
    const wrapper = open()
    await flushPromises()
    expect(q('[data-test="evacuate-cross-only"]')!.textContent).toContain(i18n.global.t('autoSwitch.evacuate.crossOnly', { n: 1 }))
    const box = wrapper.findComponent('[data-test="evacuate-cross-backend"]') as unknown as { vm: { $emit: (name: string, value: boolean) => void } }
    box.vm.$emit('update:modelValue', true)
    box.vm.$emit('change', true)
    await flushPromises()
    expect(runtimeNodes.evacuate).toHaveBeenLastCalledWith('n1', { provider: null, cross_backend: true }, true)
    expect(q('[data-test="evacuate-cross-only"]')).toBeNull()
    expect(q('[data-test="evacuate-lossy"]')).not.toBeNull()
    q<HTMLButtonElement>('[data-test="evacuate-confirm"]')!.click()
    await flushPromises()
    expect(runtimeNodes.evacuate).toHaveBeenLastCalledWith('n1', { provider: null, cross_backend: true }, false)
    wrapper.unmount()
  })

  // 已经只改绑定换走的员工还留在这台节点上的会话与后台任务：提醒停机之前先看一眼。
  it('warns about what employees that already left still keep on the runtime', async () => {
    vi.mocked(runtimeNodes.evacuate).mockResolvedValueOnce(report(true, [plan[0]]) as never)
    let wrapper = open()
    await flushPromises()
    expect(q('[data-test="evacuate-left-behind"]')).toBeNull()
    wrapper.unmount()
    document.body.innerHTML = ''
    vi.mocked(runtimeNodes.evacuate).mockResolvedValueOnce(report(true, [plan[0]], 0, { left_behind: { sessions: 3, background_runs: 1 } }) as never)
    wrapper = open()
    await flushPromises()
    expect(q('[data-test="evacuate-left-behind"]')!.textContent).toContain(i18n.global.t('autoSwitch.evacuate.leftBehind', { sessions: 3, runs: 1 }))
    wrapper.unmount()
  })

  // 节点没在排空：别的切换仍可能把员工换进来。平台不替管理员排空，只提醒。
  it('warns when the node is not draining', async () => {
    vi.mocked(runtimeNodes.evacuate).mockResolvedValueOnce(report(true, [plan[0]], 0, { draining: false }) as never)
    let wrapper = open()
    await flushPromises()
    expect(q('[data-test="evacuate-not-draining"]')!.textContent).toContain(i18n.global.t('autoSwitch.evacuate.notDraining'))
    wrapper.unmount()
    document.body.innerHTML = ''
    vi.mocked(runtimeNodes.evacuate).mockResolvedValueOnce(report(true, [plan[0]], 0, { draining: true }) as never)
    wrapper = open()
    await flushPromises()
    expect(q('[data-test="evacuate-not-draining"]')).toBeNull()
    wrapper.unmount()
    // 旧版本的接口不报这一项：不提醒。
    document.body.innerHTML = ''
    vi.mocked(runtimeNodes.evacuate).mockResolvedValueOnce(report(true, [plan[0]]) as never)
    wrapper = open()
    await flushPromises()
    expect(q('[data-test="evacuate-not-draining"]')).toBeNull()
    wrapper.unmount()
  })

  it('cannot be confirmed when nobody can move or the preview failed', async () => {
    vi.mocked(runtimeNodes.evacuate).mockResolvedValueOnce(report(true, [plan[2]]) as never)
    let wrapper = open()
    await flushPromises()
    expect(q<HTMLButtonElement>('[data-test="evacuate-confirm"]')!.disabled).toBe(true)
    wrapper.unmount()
    document.body.innerHTML = ''
    vi.mocked(runtimeNodes.evacuate).mockResolvedValueOnce(report(true, []) as never)
    wrapper = open()
    await flushPromises()
    expect(q('[data-test="evacuate-items"]')!.textContent).toContain(i18n.global.t('autoSwitch.evacuate.empty'))
    expect(q<HTMLButtonElement>('[data-test="evacuate-confirm"]')!.disabled).toBe(true)
    wrapper.unmount()
    document.body.innerHTML = ''
    vi.mocked(runtimeNodes.evacuate).mockRejectedValueOnce(new Error('没有权限执行该操作'))
    wrapper = open()
    await flushPromises()
    expect(q('[data-test="evacuate-error"]')!.textContent).toContain('没有权限执行该操作')
    expect(q('[data-test="evacuate-items"]')).toBeNull()
    expect(q<HTMLButtonElement>('[data-test="evacuate-confirm"]')!.disabled).toBe(true)
    expect(runtimeNodes.evacuate).toHaveBeenCalledTimes(3)
    wrapper.unmount()
  })
})
