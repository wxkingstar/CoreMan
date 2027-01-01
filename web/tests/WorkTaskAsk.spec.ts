import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus, { ElMessage, ElMessageBox } from 'element-plus'
import { describe, expect, it, vi } from 'vitest'
import { i18n } from '@/i18n'

vi.mock('@/api/admin', () => ({ bots: { list: vi.fn(async () => ({ items: [] })) }, users: { list: vi.fn(async () => ({ items: [] })) } }))
vi.mock('@/api/workTasks', () => ({ workTasks: { answer: vi.fn() } }))

import { workTasks } from '@/api/workTasks'
import AssigneePicker from '@/components/workTasks/AssigneePicker.vue'
import WorkTaskAsk from '@/components/workTasks/WorkTaskAsk.vue'

const FULL = [
  'ERP 已取消履约：https://erp.example.com/oms/fulfillments/1001 ｜拒收：https://selling.example.com/recycle/DEMO0001',
  '这次变了什么：又合入一次最新代码，退回逻辑没改。',
  '只需复看：1）第一个链接：撤回的退回在 ERP 显示已取消；2）第二个链接：拒收的退回显示失败。',
  '评审报告：https://s.example.com/review-demo-01',
  '你确认后马上请张三确认合并。',
].join('\n')

function ask(extra: Record<string, unknown> = {}) {
  return {
    id: 'a1', kind: 'question', to: { type: 'human', id: 'u1', name: '李明' }, question: '确认仍通过？', why: '',
    context: 'ERP 已取消履约：https://erp.example.com/oms/fulfillments/1001 ｜拒收…', context_full: FULL,
    options: [{ key: 'o1', label: '验收通过' }], other: true, needs_text: [], mine: true, can_answer: true, ...extra,
  }
}

function mountIt(props: Record<string, unknown> = {}) {
  return mount(WorkTaskAsk, { props: { code: 'T-1-Q1', ask: ask(), ...props } as never, global: { plugins: [ElementPlus, i18n] } })
}

describe('WorkTaskAsk', () => {
  it('任务页上展示背景全文：一行一段，行首短标题加粗，网址可点', () => {
    const lines = mountIt().findAll('[data-test="ask-context-full"] p')
    expect(lines).toHaveLength(5)
    expect(lines.map(l => l.find('strong').exists() ? l.find('strong').text() : '')).toEqual(
      ['ERP 已取消履约：', '这次变了什么：', '只需复看：', '评审报告：', ''],
    )
    expect(lines[0].findAll('a').map(a => a.attributes('href'))).toEqual([
      'https://erp.example.com/oms/fulfillments/1001', 'https://selling.example.com/recycle/DEMO0001',
    ])
    expect(lines[3].find('a').attributes('href')).toBe('https://s.example.com/review-demo-01')
    expect(lines[4].text()).toBe('你确认后马上请张三确认合并。')
  })

  it('合并卡写明谁验收通过、为什么先只合并；没有记录的旧卡不写', () => {
    const merge = {
      pr_url: 'https://github.com/example-org/web/pull/7', accepted: [{ who: '李明', at: '2026-01-05T02:00:00Z' }],
      held: { repo: 'web', env: 'prod', why: 'wait', wait: '要先等接口上线' },
    }
    const wrapper = mountIt({ ask: ask({ merge }) })
    expect(wrapper.get('[data-test="ask-merge-accepted"]').text()).toMatch(/^已验收：李明 .+ 通过$/)
    expect(wrapper.text()).toContain('web 先只合并，不上线：要先等接口上线')
    const old = mountIt({ ask: ask({ merge: { pr_url: merge.pr_url } }) })
    expect(old.find('[data-test="ask-merge-accepted"]').exists()).toBe(false)
  })

  it('验收卡逐条写打开哪里、应该看到什么，改了什么和没测到什么', () => {
    const checks = [
      { open: '打开首页', url: 'https://web.example.com/', expect: '有入口' },
      { open: '刷新页面', expect: '入口还在' },
    ]
    const accepting = ask({ acceptance: true, checks, changes: '按国家显示入口', untested: '平板' })
    const rows = mountIt({ ask: accepting }).findAll('[data-test="ask-checks"] li')
    expect(rows.map(r => r.text().replace(/\s+/g, ' '))).toEqual(['打开首页 → 有入口', '刷新页面 → 入口还在'])
    expect(rows[0].get('a').attributes('href')).toBe('https://web.example.com/')
    expect(rows[1].find('a').exists()).toBe(false)
    expect(mountIt({ ask: accepting }).get('[data-test="ask-warnings"]').text()).toBe('改了什么：按国家显示入口没测到：平板')
    expect(mountIt({ ask: accepting, compact: true }).find('[data-test="ask-checks"]').exists()).toBe(false)
  })

  it('发布卡也写改了什么和没测到什么', () => {
    const release = { repo_url: 'https://github.com/example-org/api', owner: 'example-org', repo: 'api', env: 'prod', changes: '不再误报', untested: '真实失败' }
    const text = mountIt({ ask: ask({ release }) }).get('[data-test="ask-release-repo"]').text()
    expect(text).toContain('改了什么：不再误报')
    expect(text).toContain('没测到：真实失败')
  })

  it('线上验收：发布卡逐项写清楚上线后盯什么', () => {
    const watch = [{ label: '上线后盯', text: '搜索接口的错误日志，看到 200 次真实访问为止' }, { label: '正常', text: '每小时不超过 5 条' }]
    const shown = mountIt({ ask: ask({ watch }) }).get('[data-test="ask-watch"]')
    expect(shown.findAll('dt').map(d => d.text())).toEqual(['上线后盯', '正常'])
    expect(shown.text()).toContain('看到 200 次真实访问')
    expect(mountIt({ ask: ask({ watch: [] }) }).find('[data-test="ask-watch"]').exists()).toBe(false)
  })

  it('列表里的紧凑卡、没有全文的旧数据，仍显示截断的那一行', () => {
    for (const wrapper of [mountIt({ compact: true }), mountIt({ ask: ask({ context_full: '' }) })]) {
      expect(wrapper.find('[data-test="ask-context-full"]').exists()).toBe(false)
      expect(wrapper.text()).toContain('｜拒收…')
    }
  })

  it('验收：后续清单逐条选做不做，和自动通过的日子；旧数据没有就不显示', async () => {
    const review = {
      kind: 'review', needs_text: ['reject'],
      options: [{ key: 'pass', label: '通过，后续按选的办' }, { key: 'pass_only', label: '通过，后续先不做' }, { key: 'reject', label: '退回' }],
      follow: [{ code: 'T-9', to_name: '数据助手', text: '补测试' }, { key: 'k2', code: '', to_name: '数据助手', text: '整理文档' }], auto_pass_at: '2026-01-05T02:00:00Z', held: '',
    }
    const wrapper = mountIt({ ask: ask(review) })
    expect(wrapper.get('[data-test="ask-follow"]').text()).toContain('数据助手：补测试（T-9）')
    expect(wrapper.get('[data-test="ask-auto-pass"]').text()).toContain('还没人验收就自动通过')
    // 没动过的都算做，直接提交；改成不做的跟着通过一起带上。
    vi.mocked(workTasks.answer).mockClear()
    await wrapper.get('[data-test="ask-option-pass"]').trigger('click')
    expect(workTasks.answer).toHaveBeenCalledWith('T-1-Q1', expect.objectContaining({ option: 'pass' }))
    expect(vi.mocked(workTasks.answer).mock.calls[0][1]).not.toHaveProperty('picks')
    const chosen = mountIt({ ask: ask(review) })
    const second = chosen.findAll('[data-test="follow-pick"]')[1]
    await second.findAll('input[type="radio"]')[1].setValue(true)
    await chosen.get('[data-test="ask-option-pass"]').trigger('click')
    expect(workTasks.answer).toHaveBeenLastCalledWith('T-1-Q1', expect.objectContaining({ option: 'pass', picks: { k2: 'skip' } }))
    const held = mountIt({ ask: ask({ ...review, held: 'PR #7 还没合并或关闭' }) })
    expect(held.get('[data-test="ask-auto-pass"]').text()).toBe('先不自动通过：PR #7 还没合并或关闭')
    const old = mountIt()
    expect(old.find('[data-test="ask-follow"]').exists() || old.find('[data-test="ask-auto-pass"]').exists()).toBe(false)
  })

  it('请人批准：方案逐项列出，点同意直接提交；不同意要写理由', async () => {
    const proposal = { bot_id: 'b1', bot_name: '数据助手', action: '更新 12 条记录', impact: '只有测试库', verify: '再查一遍', rollback: '用备份恢复' }
    const wrapper = mountIt({ compact: true, ask: ask({
      kind: 'approve', proposal, needs_text: ['decline', 'other'],
      options: [{ key: 'approve', label: '同意，交给 AI 做' }, { key: 'self', label: '我自己做' }, { key: 'decline', label: '不同意' }],
    }) })
    const shown = wrapper.get('[data-test="ask-proposal"]').text()
    for (const text of ['更新 12 条记录', '数据助手', '只有测试库', '再查一遍', '用备份恢复']) expect(shown).toContain(text)
    vi.mocked(workTasks.answer).mockClear()
    await wrapper.get('[data-test="ask-option-decline"]').trigger('click')
    expect(workTasks.answer).not.toHaveBeenCalled()
    await wrapper.get('[data-test="ask-option-approve"]').trigger('click')
    expect(workTasks.answer).toHaveBeenCalledWith('T-1-Q1', { ask_id: 'a1', option: 'approve', text: '' })
  })

  it('批准后 AI 以他的身份要做的写操作逐条列在卡上；旧卡没有这一项的不显示', () => {
    const proposal = { bot_id: 'b1', bot_name: '数据助手', action: '建两张草稿', impact: '', verify: '', rollback: '' }
    const writes = ['1. 【演示系统】新建草稿：标题=甲', '2. 【演示系统】新建草稿：标题=乙']
    const shown = mountIt({ ask: ask({ kind: 'approve', proposal: { ...proposal, writes } }) })
    const text = shown.get('[data-test="ask-proposal-writes"]').text()
    for (const line of writes) expect(text).toContain(line)
    for (const old of [proposal, { ...proposal, writes: [] }]) {
      expect(mountIt({ ask: ask({ kind: 'approve', proposal: old }) }).find('[data-test="ask-proposal-writes"]').exists()).toBe(false)
    }
  })

  it('只能由人做的写明为什么', () => {
    expect(mountIt({ ask: ask({ human_only: '要到现场盘点' }) }).get('[data-test="ask-human-only"]').text()).toContain('要到现场盘点')
  })

  it('合并卡、发布卡也写着改了什么，排在 PR、环境上面；列表里的紧凑卡是截断的那一行', () => {
    const merge = { pr_url: 'https://github.com/o/web/pull/7', head: 'a'.repeat(40) }
    const release = { repo_url: 'https://github.com/o/web', owner: 'o', repo: 'web', env: 'prod' }
    for (const extra of [{ merge }, { release }]) {
      const text = mountIt({ ask: ask(extra) }).text()
      expect(text.indexOf('只需复看：')).toBeGreaterThan(-1)
      expect(text.indexOf('只需复看：')).toBeLessThan(text.search(/合并前请先看|发布：/))
      expect(mountIt({ compact: true, ask: ask(extra) }).text()).toContain('｜拒收…')
    }
  })

  it('合并卡写明没有人验收过和理由，发布卡写明依据；没有这两项的旧卡不写', () => {
    const merge = { pr_url: 'https://github.com/o/web/pull/7', head: 'a'.repeat(40) }
    const release = { repo_url: 'https://github.com/o/web', owner: 'o', repo: 'web', env: 'prod' }
    const waived = mountIt({ ask: ask({ merge: { ...merge, waived: '只改了日志格式' } }) })
    expect(waived.get('[data-test="ask-merge-waived"]').text()).toBe('这次没有人验收，理由是：只改了日志格式')
    const disputed = mountIt({ ask: ask({ merge: { ...merge, disputed: 'carol在 T-1-Q2 里写的「少一列」' } }) })
    expect(disputed.get('[data-test="ask-merge-disputed"]').text()).toContain('少一列')
    const evidence = mountIt({ ask: ask({ release: { ...release, evidence: '页面上还没有新按钮' } }) })
    expect(evidence.get('[data-test="ask-release-evidence"]').text()).toContain('页面上还没有新按钮')
    const old = mountIt({ ask: ask({ merge, release }) })
    expect(old.find('[data-test="ask-merge-waived"]').exists()).toBe(false)
    expect(old.find('[data-test="ask-merge-disputed"]').exists()).toBe(false)
    expect(old.find('[data-test="ask-release-evidence"]').exists()).toBe(false)
  })

  const mine = {
    kind: 'accept', context: '', context_full: '', other_label: '有话要问', why: '做完点「已完成」',
    options: [
      { key: 'done', label: '已完成' }, { key: 'try_ai', label: '交给 AI 试试' },
      { key: 'transfer', label: '转给别人' }, { key: 'decline', label: '不该我做' },
    ],
    needs_text: ['decline', 'other'], needs_assignee: ['reassign', 'transfer'],
  }

  it('派给他做的事：点「已完成」就交付，写了结果的带上，不写也行', async () => {
    const wrapper = mountIt({ ask: ask(mine) })
    vi.mocked(workTasks.answer).mockClear()
    await wrapper.get('[data-test="ask-option-done"]').trigger('click')
    expect(workTasks.answer).toHaveBeenLastCalledWith('T-1-Q1', { ask_id: 'a1', option: 'done', text: '' })
    await wrapper.get('[data-test="ask-result"]').setValue(' 已经换好了 ')
    await wrapper.get('[data-test="ask-option-done"]').trigger('click')
    expect(workTasks.answer).toHaveBeenLastCalledWith('T-1-Q1', { ask_id: 'a1', option: 'done', text: '已经换好了' })
  })

  it('不该我做：要写理由；已经写在结果框里的留着，不用重写', async () => {
    const wrapper = mountIt({ ask: ask(mine) })
    vi.mocked(workTasks.answer).mockClear()
    await wrapper.get('[data-test="ask-result"]').setValue('这是财务的事')
    await wrapper.get('[data-test="ask-option-decline"]').trigger('click')
    expect(workTasks.answer).not.toHaveBeenCalled()
    await wrapper.get('[data-test="ask-submit"]').trigger('click')
    expect(workTasks.answer).toHaveBeenCalledWith('T-1-Q1', { ask_id: 'a1', option: 'decline', text: '这是财务的事' })
  })

  it('下面还有在执行的子任务：点「已完成」先让人确认，不确认就不提交', async () => {
    const confirm = vi.spyOn(ElMessageBox, 'confirm').mockRejectedValueOnce('cancel').mockResolvedValueOnce('confirm' as never)
    const wrapper = mountIt({ ask: ask(mine), running: [{ code: 'T-9', title: '补图' }] })
    vi.mocked(workTasks.answer).mockClear()
    await wrapper.get('[data-test="ask-option-done"]').trigger('click')
    await flushPromises()
    expect(String(confirm.mock.calls[0][0])).toContain('T-9 补图')
    expect(workTasks.answer).not.toHaveBeenCalled()
    await wrapper.get('[data-test="ask-option-done"]').trigger('click')
    await flushPromises()
    expect(workTasks.answer).toHaveBeenCalledTimes(1)
    confirm.mockRestore()
  })

  it('先让他确认的是点了就结束的那几个：要验收的「已完成」不拦，「通过」要拦', async () => {
    const confirm = vi.spyOn(ElMessageBox, 'confirm').mockRejectedValue('cancel')
    const running = [{ code: 'T-9', title: '补图' }]
    vi.mocked(workTasks.answer).mockClear()
    const handed = mountIt({ ask: ask({ ...mine, closes: [] }), running })
    await handed.get('[data-test="ask-option-done"]').trigger('click')
    await flushPromises()
    expect(confirm).not.toHaveBeenCalled()
    expect(workTasks.answer).toHaveBeenCalledTimes(1)
    const options = [{ key: 'pass', label: '通过' }, { key: 'reject', label: '退回' }]
    const review = mountIt({ ask: ask({ ...mine, kind: 'review', options, closes: ['pass', 'pass_only'] }), running })
    await review.get('[data-test="ask-option-pass"]').trigger('click')
    await flushPromises()
    expect(String(confirm.mock.calls[0][0])).toContain('T-9 补图')
    expect(workTasks.answer).toHaveBeenCalledTimes(1)
    confirm.mockRestore()
  })

  it('他自己做的列出方案，AI 卡住的写明要他做什么、去哪做', () => {
    const own = mountIt({ compact: true, ask: ask({ ...mine, doing: { action: '更新 12 条记录', verify: '再查一遍' } }) })
    expect(own.get('[data-test="ask-proposal"]').text()).toBe('做什么更新 12 条记录怎么核对再查一遍')
    const steps = { todo: '开通账号', where: 'https://example.com/accounts' }
    const stuck = mountIt({ ask: ask({ ...mine, steps, guide: { todo: '开通账号', why: '只有你有权限' } }) })
    expect(stuck.get('[data-test="ask-guide"]').text()).toBe('要你做开通账号为什么找你只有你有权限')
    expect(stuck.get('[data-test="ask-proposal"]').text()).toBe('去哪做https://example.com/accounts')
  })

  it('派给他的事：正文按 Markdown 排版，紧凑卡不展开', () => {
    const body = '1. 打开 [权限页](https://example.com/p)\n2. **勾选**导出'
    const wrapper = mountIt({ ask: ask({ ...mine, body }) })
    expect(wrapper.get('[data-test="ask-body"]').findAll('li')).toHaveLength(2)
    expect(wrapper.get('[data-test="ask-body"] a').attributes('href')).toBe('https://example.com/p')
    expect(mountIt({ compact: true, ask: ask({ ...mine, body }) }).find('[data-test="ask-body"]').exists()).toBe(false)
  })

  // 已经发出去的旧数据：选项还是「接受」，照样能答。
  const accept = {
    kind: 'accept', context: '', context_full: '', other_label: '有话要问', said: 'alice：就你有权限',
    options: [{ key: 'accept', label: '接受' }, { key: 'transfer', label: '转给别人' }, { key: 'decline', label: '拒绝' }],
    needs_text: ['decline', 'other'], needs_assignee: ['reassign', 'transfer'],
  }

  it('转给别人：先选人才能提交，提交时带上交给谁', async () => {
    const wrapper = mountIt({ ask: ask(accept) })
    expect(wrapper.find('[data-test="ask-said"]').text()).toBe('alice：就你有权限')
    expect(wrapper.find('[data-test="ask-option-other"]').text()).toBe('有话要问')
    await wrapper.find('[data-test="ask-option-transfer"]').trigger('click')
    expect(workTasks.answer).not.toHaveBeenCalled()
    expect(wrapper.find('[data-test="ask-submit"]').attributes('disabled')).toBeDefined()
    wrapper.findComponent(AssigneePicker).vm.$emit('update:modelValue', { type: 'human', id: 'u9' })
    await wrapper.vm.$nextTick()
    await wrapper.find('[data-test="ask-submit"]').trigger('click')
    expect(workTasks.answer).toHaveBeenCalledWith('T-1-Q1', {
      ask_id: 'a1', option: 'transfer', text: '', assignee: { type: 'human', id: 'u9' },
    })
  })

  it('从飞书卡片带着选项打开时直接展开那一项', () => {
    window.history.replaceState(null, '', '/work-tasks/T-1?answer=transfer')
    expect(mountIt({ ask: ask(accept) }).findComponent(AssigneePicker).exists()).toBe(true)
    expect(mountIt({ ask: ask(accept), compact: true }).findComponent(AssigneePicker).exists()).toBe(false)
    window.history.replaceState(null, '', '/')
  })

  it('连点两次只交一次，等结果时选项点不了；失败后能再点', async () => {
    const error = vi.spyOn(ElMessage, 'error').mockReturnValue({ close: () => {} })
    let fail!: (e: Error) => void
    vi.mocked(workTasks.answer).mockReset().mockImplementationOnce(() => new Promise((_, reject) => { fail = reject }))
    const wrapper = mountIt()
    const pass = () => wrapper.get('[data-test="ask-option-o1"]')
    void pass().trigger('click')
    void pass().trigger('click')
    await flushPromises()
    await pass().trigger('click')
    await flushPromises()
    expect(workTasks.answer).toHaveBeenCalledTimes(1)
    expect(pass().attributes('disabled')).toBeDefined()
    fail(new Error('网络不通'))
    await flushPromises()
    expect(error).toHaveBeenCalledWith('网络不通')
    expect(pass().attributes('disabled')).toBeUndefined()
    error.mockRestore()
  })
})
