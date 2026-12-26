import { flushPromises, mount, RouterLinkStub } from '@vue/test-utils'
import ElementPlus, { ElMessage } from 'element-plus'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { http } from '@/api/client'
import type { Approval, Skill } from '@/api/skills'
import { i18n } from '@/i18n'
import SkillApprovalsView from '@/views/SkillApprovalsView.vue'

const t = i18n.global.t
const pending: Approval = {
  id: 'a1', bot_id: 'b1', bot_name: 'demo-bot', skill_id: 's1', skill_name: 'sales-query', skill_revision: 3,
  requested_databases: ['orders', 'stock'], requested_security_prompt: '只读，不导出个人信息', approved_databases: null,
  status: 'pending', version: 6, requested_at: '2026-11-01T00:00:00Z', requested_by: 'Alex', reviewed_by: null, review_comment: null,
}
const approved: Approval = { ...pending, id: 'a2', status: 'approved', reviewed_by: 'Sam', review_comment: '可以' }
const skill = (over: Partial<Skill> = {}) => ({ id: 's1', name: 'sales-query', revision: 3, ...over }) as Skill
const ok = (data: unknown) => ({ data: { code: 0, data } })

let approvals: Approval[], catalog: Skill[]
/** 每次提交时的地址、请求体和 If-Match；表单对象会被复用，所以当场拷贝。 */
let sent: { url: string; body: unknown; version: unknown }[]

const field = (label: string) => [...document.querySelectorAll<HTMLElement>('.el-dialog .el-form-item')].find((item) => item.querySelector('.el-form-item__label')?.textContent === label)!
const press = async (label: string) => {
  [...document.querySelectorAll<HTMLButtonElement>('.el-dialog__footer button')].find((b) => b.textContent?.trim() === label)!.click(); await flushPromises()
}
const submit = () => press(t('common.submit'))
const submitDisabled = () => [...document.querySelectorAll<HTMLButtonElement>('.el-dialog__footer button')].find((b) => b.textContent?.trim() === t('common.submit'))!.disabled
const decide = async (value: 'approve' | 'reject') => { document.querySelector<HTMLInputElement>(`.el-dialog input[value="${value}"]`)!.click(); await flushPromises() }
const type = async (label: string, text: string) => {
  const input = field(label).querySelector<HTMLInputElement | HTMLTextAreaElement>('input, textarea')!
  input.value = text; input.dispatchEvent(new Event('input')); await flushPromises()
}
const toggleDatabase = async (name: string) => {
  [...field(t('skill.databases')).querySelectorAll<HTMLElement>('.el-checkbox')].find((box) => box.textContent?.trim() === name)!.click(); await flushPromises()
}

async function render() {
  const wrapper = mount(SkillApprovalsView, { global: { plugins: [ElementPlus, i18n], stubs: { RouterLink: RouterLinkStub } }, attachTo: document.body })
  await flushPromises()
  return wrapper
}
type View = Awaited<ReturnType<typeof render>>
const reviewButtons = (wrapper: View) => wrapper.findAll('.el-table button').filter((b) => b.text() === t('skill.review'))
const review = async (wrapper: View, index = 0) => { await reviewButtons(wrapper)[index].trigger('click'); await flushPromises() }
const listed = () => vi.mocked(http.get).mock.calls.filter(([url]) => url === '/api/admin/skill-approvals').map(([, config]) => config?.params)

describe('reviewing skill applications', () => {
  beforeEach(() => {
    approvals = [pending, approved]; catalog = [skill()]; sent = []
    vi.spyOn(http, 'get').mockImplementation(async (url: string) => {
      if (url === '/api/admin/skill-approvals') return ok({ items: approvals, total: 120 })
      return ok({ items: catalog, total: catalog.length })
    })
    vi.spyOn(http, 'post').mockImplementation(async (url, body, config) => {
      sent.push({ url, body: JSON.parse(JSON.stringify(body)), version: config?.headers?.['If-Match'] })
      return ok(null)
    })
    vi.spyOn(ElMessage, 'error').mockReturnValue({ close: () => {} })
  })
  afterEach(() => { vi.restoreAllMocks(); document.body.innerHTML = '' })

  it('offers a review only for applications still waiting for one', async () => {
    const wrapper = await render()
    const rows = wrapper.findAll('.el-table__body tbody tr')
    expect(rows).toHaveLength(2)
    expect(rows[0].text()).toContain('sales-query')
    expect(rows[0].text()).toContain('demo-bot')
    expect(rows[0].text()).toContain('Alex')
    expect(rows[0].text()).toContain(t('skill.status.pending'))
    expect(rows[1].text()).toContain(t('skill.status.approved'))
    expect(rows[1].text()).toContain('可以')
    expect(rows.map((row) => row.findAll('button').length)).toEqual([1, 0])
    wrapper.unmount()
  })

  it('approves with exactly the databases and safety rules the reviewer settled on', async () => {
    const wrapper = await render()
    await review(wrapper)
    expect(field(t('skill.requestedPolicy')).textContent).toContain('只读，不导出个人信息')
    await toggleDatabase('stock')
    await type(t('skill.policy'), '只读；只看汇总')
    await type(t('skill.comment'), '库存不需要')
    // 审完列表要更新，申请不再显示为等待审核。
    approvals = [{ ...pending, status: 'approved' }, approved]
    await submit()
    expect(sent).toEqual([{
      url: '/api/admin/skill-approvals/a1/review', version: '6',
      body: { decision: 'approve', approved_databases: ['orders'], approved_security_prompt: '只读；只看汇总', comment: '库存不需要' },
    }])
    expect(reviewButtons(wrapper)).toHaveLength(0)
    expect(wrapper.getComponent({ name: 'ElDialog' }).props('modelValue')).toBe(false)
    wrapper.unmount()
  })

  it('shows what was asked for, and lets a database be ticked again after unticking it', async () => {
    const wrapper = await render()
    await review(wrapper)
    const summary = document.querySelector('.el-dialog .el-descriptions')!.textContent
    expect(summary).toContain('orders, stock')
    expect(summary).toContain('3')
    await toggleDatabase('stock')
    await toggleDatabase('stock')
    await submit()
    expect(sent.map((call) => (call.body as { approved_databases: string[] }).approved_databases)).toEqual([['orders', 'stock']])
    wrapper.unmount()
  })

  it('approves what was asked for when nothing is changed', async () => {
    const wrapper = await render()
    await review(wrapper)
    await submit()
    expect(sent.map((call) => call.body)).toEqual([{ decision: 'approve', approved_databases: ['orders', 'stock'], approved_security_prompt: '只读，不导出个人信息', comment: '' }])
    wrapper.unmount()
  })

  it('sends a rejection as a rejection, with the reason', async () => {
    const wrapper = await render()
    await review(wrapper)
    await decide('reject')
    await type(t('skill.comment'), '先说明用途')
    await submit()
    expect(sent.map((call) => call.body)).toEqual([expect.objectContaining({ decision: 'reject', comment: '先说明用途' })])
    wrapper.unmount()
  })

  // 申请之后技能改过版：批准的就不是申请时看到的内容，只能拒绝、让对方重新申请。
  it('refuses to approve an application made against an older version of the skill', async () => {
    catalog = [skill({ revision: 4 })]
    const wrapper = await render()
    await review(wrapper)
    expect(document.querySelector('.el-dialog')!.textContent).toContain(t('workspace.staleApproval'))
    expect(submitDisabled()).toBe(true)
    await submit()
    expect(sent).toEqual([])
    await decide('reject')
    expect(submitDisabled()).toBe(false)
    await submit()
    expect(sent.map((call) => (call.body as { decision: string }).decision)).toEqual(['reject'])
    wrapper.unmount()
  })

  it.each([
    ['the same version', { ...pending }, [skill()]],
    ['an application that did not record a version', { ...pending, skill_revision: undefined }, [skill({ revision: 9 })]],
    ['a skill no longer in the catalog', { ...pending }, [skill({ id: 'other', revision: 9 })]],
  ])('does not call it outdated for %s', async (_case, row, skills) => {
    approvals = [row]; catalog = skills
    const wrapper = await render()
    await review(wrapper)
    expect(document.querySelector('.el-dialog')!.textContent).not.toContain(t('workspace.staleApproval'))
    expect(submitDisabled()).toBe(false)
    wrapper.unmount()
  })

  it('starts each application from its own request, not from the previous one’s answers', async () => {
    approvals = [pending, { ...pending, id: 'a3', requested_databases: ['finance'], requested_security_prompt: '脱敏' }]
    const wrapper = await render()
    await review(wrapper, 0)
    await decide('reject')
    await type(t('skill.comment'), '先说明用途')
    await press(t('common.cancel'))
    expect(sent).toEqual([])
    await review(wrapper, 1)
    await submit()
    expect(sent).toEqual([expect.objectContaining({
      url: '/api/admin/skill-approvals/a3/review',
      body: { decision: 'approve', approved_databases: ['finance'], approved_security_prompt: '脱敏', comment: '' },
    })])
    wrapper.unmount()
  })

  it('keeps the form open with the reason when the review is refused, and can be sent again', async () => {
    const wrapper = await render()
    vi.mocked(http.post).mockRejectedValueOnce({ response: { status: 409, data: { code: 409, message: '技能已经改版，请拒绝后重新申请' } } })
    await review(wrapper)
    await type(t('skill.comment'), '同意')
    await submit()
    expect(ElMessage.error).toHaveBeenCalledWith('技能已经改版，请拒绝后重新申请')
    expect(wrapper.getComponent({ name: 'ElDialog' }).props('modelValue')).toBe(true)
    await submit()
    expect(sent.map((call) => (call.body as { comment: string }).comment)).toEqual(['同意'])
    wrapper.unmount()
  })

  it('sends one review however often submit is pressed', async () => {
    const wrapper = await render()
    let finish!: () => void
    vi.mocked(http.post).mockImplementationOnce((url, body) => new Promise((resolve) => { sent.push({ url, body, version: null }); finish = () => resolve(ok(null)) }) as never)
    await review(wrapper)
    await submit()
    await submit()
    finish(); await flushPromises()
    expect(sent).toHaveLength(1)
    wrapper.unmount()
  })

  it('turns to later pages', async () => {
    const wrapper = await render()
    await wrapper.findAll('.el-pager li').find((li) => li.text() === '2')!.trigger('click'); await flushPromises()
    expect(listed()).toEqual([{ page: 1, per_page: 50 }, { page: 2, per_page: 50 }])
    wrapper.unmount()
  })

  it('stays on the page being worked through after a review', async () => {
    const wrapper = await render()
    await wrapper.findAll('.el-pager li').find((li) => li.text() === '2')!.trigger('click'); await flushPromises()
    await review(wrapper)
    await submit()
    expect(listed().map((query) => (query as { page: number }).page)).toEqual([1, 2, 2])
    wrapper.unmount()
  })

  // 取不到技能目录就没法判断申请是否过期：要告诉审核人，但不挡住审核。
  it('says so when the skill catalog cannot be loaded, and still lists the applications', async () => {
    const get = vi.mocked(http.get).getMockImplementation()!
    vi.mocked(http.get).mockImplementation(async (url, config) => {
      if (url === '/api/admin/skill-approvals') return get(url, config)
      throw { response: { status: 503, data: { code: 503, message: '技能目录暂时取不到' } } }
    })
    const wrapper = await render()
    expect(ElMessage.error).toHaveBeenCalledWith('技能目录暂时取不到')
    expect(reviewButtons(wrapper)).toHaveLength(1)
    wrapper.unmount()
  })

  it('says why the list could not be loaded and loads it on retry', async () => {
    vi.mocked(http.get).mockRejectedValueOnce({ response: { status: 503, data: { code: 503, message: '服务暂时不可用' } } })
    const wrapper = await render()
    expect(wrapper.text()).toContain('服务暂时不可用')
    expect(reviewButtons(wrapper)).toHaveLength(0)
    await wrapper.findAll('button').find((b) => b.text() === t('workspace.retry'))!.trigger('click'); await flushPromises()
    expect(wrapper.text()).not.toContain('服务暂时不可用')
    expect(reviewButtons(wrapper)).toHaveLength(1)
    wrapper.unmount()
  })
})
