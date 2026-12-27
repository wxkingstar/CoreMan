import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus, { ElMessage } from 'element-plus'
import { createPinia } from 'pinia'
import { afterEach, describe, expect, it, vi } from 'vitest'
import type { MemoryRow } from '@/api/memories'
import type { Installed } from '@/api/skills'
import BotMemories from '@/components/BotMemories.vue'
import BotSkills from '@/components/BotSkills.vue'
import { i18n } from '@/i18n'
import { answerConfirm, button, deferred, fakeApi, Refused } from './panelHarness'

const stubs = { teleport: true }
afterEach(() => { vi.restoreAllMocks() })

describe('installed skills', () => {
  const list = '/api/admin/bots/b1/skills'
  const skill = { id: 's1', name: 'query', description: '查询数据', enabled: true, security_level: 'internal', selectable_env_groups: {}, data_sources: null, default_data_source: null, user_env_vars: {}, security_prompt_template: null }
  const installed: Installed = {
    skill_id: 's1', name: 'query', status: 'installed', revision: 6, version: '1.0', selected_env_groups: [], user_env_vars: {}, security_prompt: null, error_message: null,
    mcp_oauth: false, mcp_authorized: false, mcp_authorized_at: null, mcp_authorized_by: null,
  }
  const authorized = { ...installed, name: 'figma', mcp_oauth: true, mcp_authorized: true, mcp_authorized_at: '2026-01-02T00:00:00Z', mcp_authorized_by: '小王' }
  const catalog = (...items: object[]) => ({ items, total: items.length })
  const open = async () => {
    const w = mount(BotSkills, { props: { botId: 'b1' }, global: { plugins: [createPinia(), ElementPlus, i18n], stubs } })
    await flushPromises()
    return w
  }

  it('uninstalls the skill only after confirmation, then shows the new state', async () => {
    const api = fakeApi({ 'GET /api/admin/skills': catalog(), [`GET ${list}`]: { items: [installed], pending_approvals: [] }, [`DELETE ${list}/s1`]: null })
    const confirm = answerConfirm('no', 'yes')
    const w = await open()
    await button(w, '停用 / 撤回').trigger('click'); await flushPromises()
    expect(confirm.mock.calls[0]![0]).toContain('确认停用')
    expect(api.writes()).toEqual([])
    const removing = deferred<null>()
    api.on(`DELETE ${list}/s1`, () => removing.promise)
    api.on(`GET ${list}`, { items: [{ ...installed, status: 'uninstalled' }], pending_approvals: [] })
    await button(w, '停用 / 撤回').trigger('click'); await flushPromises()
    expect(button(w, '停用 / 撤回').attributes('disabled')).toBeDefined()
    removing.resolve(null); await flushPromises()
    expect(api.writes()).toMatchObject([{ method: 'DELETE', url: `${list}/s1`, ifMatch: '6' }])
    expect(w.text()).toContain('已停用')
    expect(w.findAll('button').map(node => node.text())).not.toContain('停用 / 撤回')
    // 详情页靠这个事件重新读取员工，技能卸掉后提示词也变了。
    expect(w.emitted('saved')).toHaveLength(1)
    w.unmount()
  })

  it('revokes an MCP authorization only after confirmation, then asks to authorize again', async () => {
    const api = fakeApi({ 'GET /api/admin/skills': catalog(), [`GET ${list}`]: { items: [authorized], pending_approvals: [] }, [`DELETE ${list}/s1/mcp-login`]: null })
    const confirm = answerConfirm('no', 'yes')
    const done = vi.spyOn(ElMessage, 'success')
    const w = await open()
    await w.get('[data-test="mcp-revoke"]').trigger('click'); await flushPromises()
    expect(confirm.mock.calls[0]![0]).toContain('确认撤销')
    expect(api.writes()).toEqual([])
    api.on(`GET ${list}`, { items: [{ ...authorized, mcp_authorized: false, mcp_authorized_at: null }], pending_approvals: [] })
    await w.get('[data-test="mcp-revoke"]').trigger('click'); await flushPromises()
    expect(api.writes()).toMatchObject([{ method: 'DELETE', url: `${list}/s1/mcp-login` }])
    expect(done).toHaveBeenCalledExactlyOnceWith('已撤销授权')
    expect(w.get('[data-test="mcp-state"]').text()).toBe('未授权')
    expect(w.find('[data-test="mcp-revoke"]').exists()).toBe(false)
    w.unmount()
  })

  it('reports a failed uninstall or revoke and keeps the skill as it was', async () => {
    fakeApi({
      'GET /api/admin/skills': catalog(), [`GET ${list}`]: { items: [authorized], pending_approvals: [] },
      [`DELETE ${list}/s1`]: new Refused(409, '技能已被他人修改'), [`DELETE ${list}/s1/mcp-login`]: new Refused(502, '运行时没有应答'),
    })
    answerConfirm('yes', 'yes')
    const failed = vi.spyOn(ElMessage, 'error'), done = vi.spyOn(ElMessage, 'success')
    const w = await open()
    await button(w, '停用 / 撤回').trigger('click'); await flushPromises()
    await w.get('[data-test="mcp-revoke"]').trigger('click'); await flushPromises()
    expect(failed.mock.calls).toEqual([['技能已被他人修改'], ['运行时没有应答']])
    expect(done).not.toHaveBeenCalled()
    expect(w.emitted('saved')).toBeUndefined()
    expect(w.get('[data-test="mcp-state"]').text()).toBe('已由 小王 授权')
    expect(button(w, '停用 / 撤回').attributes('disabled')).toBeUndefined()
    w.unmount()
  })

  it('reinstalls with the scope, values and policy the skill already had', async () => {
    const field = { label: '密钥', placeholder: '', required: false }
    const api = fakeApi({
      'GET /api/admin/skills': catalog({ ...skill, selectable_env_groups: { db_orders: '订单库', db_stock: '库存库' }, user_env_vars: { API_KEY: field, REGION: field }, security_prompt_template: '目录模板' }),
      [`GET ${list}`]: { items: [{ ...installed, skill_id: 'other', selected_env_groups: ['db_stock'] }, {
        // 目录后来删掉了 db_gone 和 OLD_KEY，再带上会被后端拒绝。
        ...installed, selected_env_groups: ['db_orders', 'db_gone'], user_env_vars: { API_KEY: 'ab••••gh', OLD_KEY: 'x' }, security_prompt: '只读，不导出明细',
      }], pending_approvals: [] },
      [`POST ${list}/s1/install`]: { status: 'pending_approval' },
    })
    const w = await open()
    await w.get('[data-test="skill-install-s1"]').trigger('click'); await flushPromises()
    await w.get('[data-test="skill-submit"]').trigger('click'); await flushPromises()
    expect(api.writes()).toMatchObject([{ method: 'POST', url: `${list}/s1/install` }])
    expect(api.writes()[0]!.body).toEqual({
      selected_env_groups: ['db_orders'], data_source: null, user_env_vars: { API_KEY: 'ab••••gh' }, requested_security_prompt: '只读，不导出明细', reinstall_code: true,
    })
    expect(w.emitted('saved')).toHaveLength(1)
    w.unmount()
  })

  it('fills a first install with the policy and data source of the catalog', async () => {
    const api = fakeApi({
      'GET /api/admin/skills': catalog({ ...skill, data_sources: { mysql: 'MySQL', doris: 'Doris' }, default_data_source: 'mysql', security_prompt_template: '目录模板' }),
      [`GET ${list}`]: { items: [], pending_approvals: [] }, [`POST ${list}/s1/install`]: { status: 'pending_approval' },
    })
    const w = await open()
    await w.get('[data-test="skill-install-s1"]').trigger('click'); await flushPromises()
    await w.get('[data-test="skill-submit"]').trigger('click'); await flushPromises()
    expect(api.writes()[0]!.body).toEqual({
      selected_env_groups: [], data_source: 'mysql', user_env_vars: {}, requested_security_prompt: '目录模板', reinstall_code: true,
    })
    w.unmount()
  })

  it('does not offer to install again while a request is pending or an install is running', async () => {
    const ids = ['waiting', 'running', 'done', 'fresh']
    fakeApi({
      'GET /api/admin/skills': catalog(...ids.map(id => ({ ...skill, id, name: id }))),
      [`GET ${list}`]: { items: [{ ...installed, skill_id: 'running', status: 'installing' }, { ...installed, skill_id: 'done' }], pending_approvals: [{ id: 'p1', skill_id: 'waiting' }] },
    })
    const w = await open()
    expect(ids.filter(id => w.get(`[data-test="skill-install-${id}"]`).attributes('disabled') !== undefined)).toEqual(['waiting', 'running'])
    expect(w.text()).toContain('waiting: 等待审核')
    w.unmount()
  })
})

describe('employee memories', () => {
  const list = '/api/admin/bots/b1/memories'
  const note: MemoryRow = { id: 'm1', bot_id: 'b1', file_name: 'note.md', name: null, description: null, type: null, content_hash: 'h', file_mtime: null, collected_from: null, deleted_at: null, version: 3 }
  const open = async () => {
    const w = mount(BotMemories, { props: { botId: 'b1' }, global: { plugins: [ElementPlus, i18n], stubs } })
    await flushPromises()
    return { w, form: () => w.findComponent({ name: 'ElDialog' }), files: () => w.findAll('.el-table__body tr.el-table__row').map(node => node.text()) }
  }

  it('overwrites the runtime files only after confirmation', async () => {
    const api = fakeApi({ [`GET ${list}`]: [note], [`POST ${list}/deploy`]: { count: 2 } })
    const confirm = answerConfirm('no', 'yes')
    const done = vi.spyOn(ElMessage, 'success')
    const { w } = await open()
    await button(w, '部署到运行时').trigger('click'); await flushPromises()
    expect(confirm.mock.calls[0]![0]).toContain('确认部署')
    expect(api.writes()).toEqual([])
    await button(w, '部署到运行时').trigger('click'); await flushPromises()
    expect(api.writes()).toMatchObject([{ method: 'POST', url: `${list}/deploy` }])
    expect(done).toHaveBeenCalledExactlyOnceWith('已处理 2 个文件')
    expect(api.reads()).toHaveLength(2)
    w.unmount()
  })

  it('collects from the runtime without a confirmation and shows what came back', async () => {
    const api = fakeApi({ [`GET ${list}`]: [], [`POST ${list}/collect`]: { count: 1 } })
    const confirm = answerConfirm()
    const done = vi.spyOn(ElMessage, 'success')
    const { w, files } = await open()
    api.on(`GET ${list}`, [note])
    await button(w, '从运行时回收').trigger('click'); await flushPromises()
    expect(confirm).not.toHaveBeenCalled()
    expect(api.writes()).toMatchObject([{ method: 'POST', url: `${list}/collect` }])
    expect(done).toHaveBeenCalledExactlyOnceWith('已处理 1 个文件')
    expect(files()).toHaveLength(1)
    expect(files()[0]).toContain('note.md')
    w.unmount()
  })

  it('deletes the version that is on screen, only after confirmation', async () => {
    const api = fakeApi({ [`GET ${list}`]: [note], [`DELETE ${list}/m1`]: note })
    const confirm = answerConfirm('no', 'yes')
    const { w, files } = await open()
    await button(w, '删除').trigger('click'); await flushPromises()
    expect(confirm.mock.calls[0]![0]).toContain('确认删除')
    expect(api.writes()).toEqual([])
    api.on(`GET ${list}`, [])
    await button(w, '删除').trigger('click'); await flushPromises()
    // 版本号让后端能拒绝删掉别人刚改过的内容。
    expect(api.writes()).toMatchObject([{ method: 'DELETE', url: `${list}/m1`, ifMatch: '3' }])
    expect(files()).toEqual([])
    w.unmount()
  })

  it('creates a memory, and stops a name that is not a .md file before sending', async () => {
    const api = fakeApi({ [`GET ${list}`]: [], [`POST ${list}`]: note })
    const warned = vi.spyOn(ElMessage, 'warning'), done = vi.spyOn(ElMessage, 'success')
    const { w, form, files } = await open()
    await button(w, '新建').trigger('click'); await flushPromises()
    await form().get('textarea').setValue('盘点口径')
    for (const name of ['', '  ', 'note.txt']) {
      await form().get('input').setValue(name)
      await w.get('[data-test="memory-save"]').trigger('click'); await flushPromises()
    }
    expect(warned.mock.calls).toEqual(Array(3).fill(['请填写不含路径的 .md 文件名']))
    expect(api.writes()).toEqual([])
    expect(form().props('modelValue')).toBe(true)
    await form().get('input').setValue('note.md')
    api.on(`GET ${list}`, [note])
    await w.get('[data-test="memory-save"]').trigger('click'); await flushPromises()
    expect(api.writes()).toMatchObject([{ method: 'POST', url: list, body: { file_name: 'note.md', content: '盘点口径' } }])
    expect(done).toHaveBeenCalledTimes(1)
    expect(form().props('modelValue')).toBe(false)
    expect(files()).toHaveLength(1)
    w.unmount()
  })

  it('starts a new memory blank after another one was opened, and keeps the text if it is refused', async () => {
    const api = fakeApi({ [`GET ${list}`]: [note], [`GET ${list}/m1`]: { ...note, content: '旧内容' }, [`POST ${list}`]: new Refused(409, '文件名已存在') })
    const failed = vi.spyOn(ElMessage, 'error')
    const { w, form } = await open()
    await w.get('[data-test="memory-edit-m1"]').trigger('click'); await flushPromises()
    expect(form().get('textarea').element.value).toBe('旧内容')
    await button(w, '取消').trigger('click'); await flushPromises()
    await button(w, '新建').trigger('click'); await flushPromises()
    expect(form().get('input').element.value).toBe('')
    expect(form().get('textarea').element.value).toBe('')
    await form().get('input').setValue('new.md')
    await form().get('textarea').setValue('新内容')
    await w.get('[data-test="memory-save"]').trigger('click'); await flushPromises()
    // 必须是新建，不能改到刚才打开过的那条。
    expect(api.writes()).toMatchObject([{ method: 'POST', url: list, body: { file_name: 'new.md', content: '新内容' } }])
    expect(failed).toHaveBeenCalledExactlyOnceWith('文件名已存在')
    expect(form().props('modelValue')).toBe(true)
    expect(form().get('textarea').element.value).toBe('新内容')
    w.unmount()
  })

  it('lists deleted memories on request and offers to rewrite them, not to delete again', async () => {
    const gone = { ...note, id: 'm2', file_name: 'old.md', deleted_at: '2026-01-02T00:00:00Z' }
    const api = fakeApi({ [`GET ${list}`]: ({ params }) => params.include_deleted ? [note, gone] : [note] })
    const { w, files } = await open()
    expect(files()).toHaveLength(1)
    await w.get('.memory-toolbar input[type="checkbox"]').setValue(true); await flushPromises()
    expect(api.reads().map(request => request.params)).toEqual([{ include_deleted: false }, { include_deleted: true }])
    expect(files()).toHaveLength(2)
    expect(files()[1]).toContain('重新编写')
    expect(w.findAll('button').filter(node => node.text() === '删除')).toHaveLength(1)
    w.unmount()
  })

  it.each([
    ['deploying', '部署到运行时', `POST ${list}/deploy`],
    ['collecting', '从运行时回收', `POST ${list}/collect`],
    ['deleting', '删除', `DELETE ${list}/m1`],
  ])('reports a failure while %s without claiming success', async (_action, label, route) => {
    fakeApi({ [`GET ${list}`]: [note], [route]: new Refused(409, '运行时文件较新，拒绝覆盖') })
    answerConfirm('yes')
    const failed = vi.spyOn(ElMessage, 'error'), done = vi.spyOn(ElMessage, 'success')
    const { w, files } = await open()
    await button(w, label).trigger('click'); await flushPromises()
    expect(failed).toHaveBeenCalledExactlyOnceWith('运行时文件较新，拒绝覆盖')
    expect(done).not.toHaveBeenCalled()
    expect(files()).toHaveLength(1)
    expect(button(w, label).attributes('disabled')).toBeUndefined()
    w.unmount()
  })
})
