import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus, { ElMessage } from 'element-plus'
import { afterEach, describe, expect, it, vi } from 'vitest'
import BotApiAccess from '@/components/BotApiAccess.vue'
import BotHumanCollaborators from '@/components/BotHumanCollaborators.vue'
import SystemGrants from '@/components/SystemGrants.vue'
import { i18n } from '@/i18n'
import { answerConfirm, button, deferred, fakeApi, Refused } from './panelHarness'

const plugins = [ElementPlus, i18n]
afterEach(() => { vi.restoreAllMocks() })

describe('API driving panel', () => {
  const url = '/api/admin/bots/b1/api-access'
  const alias = { id: 'a1', alias: 'ops', chat_id: 'oc_ops', created_by: '小王', created_at: '2026-01-02T00:00:00Z' }
  const access = { enabled: true, aliases: [alias, { ...alias, id: 'a2', alias: 'sales', chat_id: 'oc_sales', created_by: null }] }
  const open = async (props = {}) => {
    const w = mount(BotApiAccess, { props: { botId: 'b1', canEdit: true, active: true, ...props }, global: { plugins } })
    await flushPromises()
    return { w, isOn: () => w.get('[data-test="api-access-switch"]').classes('is-checked'), flip: async () => { await w.get('[data-test="api-access-switch"]').trigger('click'); await flushPromises() } }
  }

  it('sends the state the manager chose and shows what the server saved', async () => {
    const api = fakeApi({ [`GET ${url}`]: access, [`PATCH ${url}`]: ({ body }) => ({ ...access, ...(body as object) }) })
    const { w, isOn, flip } = await open()
    expect(isOn()).toBe(true)
    await flip()
    expect(api.writes()).toMatchObject([{ method: 'PATCH', url, body: { enabled: false } }])
    expect(isOn()).toBe(false)
    await flip()
    expect(api.writes()[1]).toMatchObject({ method: 'PATCH', url, body: { enabled: true } })
    expect(isOn()).toBe(true)
    // 没保存成功就不能显示成已关闭，否则管理员以为外部令牌已经用不了。
    api.on(`PATCH ${url}`, new Refused(403, '仅管理者可以修改'))
    await flip()
    expect(w.get('[role="alert"]').text()).toContain('仅管理者可以修改')
    expect(isOn()).toBe(true)
    api.on(`PATCH ${url}`, { ...access, enabled: false })
    await flip()
    expect(isOn()).toBe(false)
    expect(w.find('[role="alert"]').exists()).toBe(false)
    w.unmount()
  })

  it('unbinds only the chosen alias, and only after confirmation', async () => {
    const api = fakeApi({ [`GET ${url}`]: access, 'DELETE /api/admin/bots/b1/api-aliases/a2': { ...access, aliases: [alias] } })
    const confirm = answerConfirm('no', 'yes')
    const { w } = await open()
    expect(w.text()).toContain('oc_ops')
    expect(w.text()).toContain('小王')
    await w.get('[data-test="remove-alias-sales"]').trigger('click'); await flushPromises()
    expect(confirm.mock.calls[0]![0]).toContain('「sales」')
    expect(api.writes()).toEqual([])
    await w.get('[data-test="remove-alias-sales"]').trigger('click'); await flushPromises()
    expect(api.writes()).toMatchObject([{ method: 'DELETE', url: '/api/admin/bots/b1/api-aliases/a2' }])
    expect(w.text()).not.toContain('oc_sales')
    expect(w.text()).toContain('oc_ops')
    w.unmount()
  })

  it.each([
    ['an answer', { ...access, enabled: false }],
    ['a refusal', new Refused(403, '仅管理者可以修改')],
  ])('keeps %s about one employee from showing up on another', async (_kind, late) => {
    const lateSave = deferred<object>(), nextLoad = deferred<object>()
    fakeApi({ [`GET ${url}`]: access, [`PATCH ${url}`]: () => lateSave.promise, 'GET /api/admin/bots/b2/api-access': () => nextLoad.promise })
    const { w, isOn, flip } = await open()
    await flip()
    await w.setProps({ botId: 'b2' }); await flushPromises()
    expect(w.text()).not.toContain('oc_ops')
    nextLoad.resolve({ enabled: true, aliases: [{ ...alias, id: 'a9', chat_id: 'oc_other' }] }); await flushPromises()
    expect(w.text()).toContain('oc_other')
    // 上一个员工的保存还没回来，不能把这个员工的开关一起锁住。
    expect(w.get('[data-test="api-access-switch"]').classes()).not.toContain('is-disabled')
    lateSave.resolve(late); await flushPromises()
    expect(isOn()).toBe(true)
    expect(w.find('[role="alert"]').exists()).toBe(false)
    expect(w.text()).toContain('oc_other')
    expect(w.text()).not.toContain('oc_ops')
    w.unmount()
  })

  it('asks the server only when the tab is open and the viewer may manage it, and can retry', async () => {
    const api = fakeApi({ [`GET ${url}`]: new Refused(500, '暂时读不到') })
    const { w } = await open({ active: false })
    expect(api.sent).toEqual([])
    await w.setProps({ active: true }); await flushPromises()
    expect(w.get('[role="alert"]').text()).toContain('暂时读不到')
    expect(w.find('[data-test="api-access-switch"]').exists()).toBe(false)
    api.on(`GET ${url}`, access)
    await w.get('[data-test="retry"]').trigger('click'); await flushPromises()
    expect(w.find('[role="alert"]').exists()).toBe(false)
    expect(w.find('[data-test="api-access-switch"]').exists()).toBe(true)
    w.unmount()

    const guest = fakeApi({ [`GET ${url}`]: access })
    const { w: readonly } = await open({ canEdit: false })
    expect(guest.sent).toEqual([])
    expect(readonly.text()).toContain('仅此 AI 员工的管理者可以查看和配置 API 驱动')
    readonly.unmount()
  })
})

describe('colleagues an employee may ask', () => {
  const list = '/api/admin/bots/b1/human-collaborators'
  const options = '/api/admin/bots/b1/human-collaborator-options'
  const row = { id: 'h1', user_id: 'u2', name: '库存专家', position: '主管', department: '仓储部', responsibility: '负责库存口径', enabled: true, version: 4, reachable: true, active_count: 0 }
  const person = { id: 'u2', name: '库存专家', login_name: 'expert', position: '主管', department: '仓储部', added: false }
  const open = async () => {
    const w = mount(BotHumanCollaborators, { props: { botId: 'b1', canEdit: true, active: true }, global: { plugins } })
    await flushPromises()
    return w
  }
  const drawerOpen = (w: Awaited<ReturnType<typeof open>>) => w.findComponent({ name: 'ElDrawer' }).props('modelValue')

  it('puts a paused colleague back to work without asking for confirmation', async () => {
    const api = fakeApi({ [`GET ${list}`]: [{ ...row, enabled: false }], [`PATCH ${list}/h1`]: ({ body }) => ({ ...row, ...(body as object), version: 5 }) })
    const confirm = answerConfirm()
    const w = await open()
    expect(w.get('[data-test="human-row"]').text()).toContain('已暂停')
    await button(w, '启用协作').trigger('click'); await flushPromises()
    expect(confirm).not.toHaveBeenCalled()
    expect(api.writes()).toMatchObject([{ method: 'PATCH', url: `${list}/h1`, body: { enabled: true }, ifMatch: '"4"' }])
    expect(w.get('[data-test="human-row"]').text()).toContain('已启用')
    w.unmount()
  })

  it('removes a colleague only after confirming, telling how many requests are withdrawn', async () => {
    const api = fakeApi({ [`GET ${list}`]: [{ ...row, active_count: 3 }], [`DELETE ${list}/h1`]: null })
    const confirm = answerConfirm('no', 'yes')
    const w = await open()
    await button(w, '移除同事').trigger('click'); await flushPromises()
    expect(confirm.mock.calls[0]![0]).toContain('移除后不会再向此同事求助')
    expect(confirm.mock.calls[0]![0]).toContain('（3 项）')
    expect(api.writes()).toEqual([])
    expect(w.findAll('[data-test="human-row"]')).toHaveLength(1)
    await button(w, '移除同事').trigger('click'); await flushPromises()
    expect(api.writes()).toMatchObject([{ method: 'DELETE', url: `${list}/h1`, ifMatch: '"4"' }])
    expect(w.findAll('[data-test="human-row"]')).toHaveLength(0)
    w.unmount()
  })

  it('shows why a change was refused and leaves the colleague as it was', async () => {
    fakeApi({ [`GET ${list}`]: [row], [`PATCH ${list}/h1`]: new Refused(409, '已被他人修改') })
    answerConfirm('yes')
    const w = await open()
    await button(w, '暂停协作').trigger('click'); await flushPromises()
    expect(w.get('[role="alert"]').text()).toContain('已被他人修改')
    expect(w.get('[data-test="human-row"]').text()).toContain('已启用')
    expect(button(w, '暂停协作').attributes('disabled')).toBeUndefined()
    w.unmount()
  })

  it('says the list failed to load instead of claiming nobody was added, and can retry', async () => {
    const api = fakeApi({ [`GET ${list}`]: new Refused(500, '名单读取失败') })
    const w = await open()
    expect(w.get('[role="alert"]').text()).toContain('名单读取失败')
    expect(w.text()).not.toContain('尚未添加同事')
    api.on(`GET ${list}`, [row])
    await w.get('[data-test="retry-human-list"]').trigger('click'); await flushPromises()
    expect(w.find('[role="alert"]').exists()).toBe(false)
    expect(w.findAll('[data-test="human-row"]')).toHaveLength(1)
    w.unmount()
  })

  it('says the candidates failed to load instead of claiming nobody can be added, and clears it on the next search', async () => {
    const api = fakeApi({ [`GET ${list}`]: [], [`GET ${options}`]: new Refused(502, '通讯录暂时不可用') })
    const w = await open()
    await w.get('[data-test="add-human"]').trigger('click'); await flushPromises()
    expect(w.findAll('[role="alert"]').map(node => node.text())).toContain('通讯录暂时不可用')
    expect(w.find('[data-test="no-humans"]').exists()).toBe(false)
    api.on(`GET ${options}`, [person])
    w.findComponent({ name: 'ElSelect' }).props('remoteMethod')('库存'); await flushPromises()
    expect(api.reads().pop()).toMatchObject({ url: options, params: { q: '库存' } })
    expect(w.text()).not.toContain('通讯录暂时不可用')
    w.unmount()
  })

  it.each(['footer button', 'corner cross'])('asks before the %s throws away an unsaved note', async (way) => {
    const api = fakeApi({ [`GET ${list}`]: [row] })
    const confirm = answerConfirm('no', 'yes')
    const w = await open()
    const leave = async () => { await (way === 'footer button' ? button(w, '关闭') : w.get('.el-drawer__close-btn')).trigger('click'); await flushPromises() }
    await button(w, '编辑说明').trigger('click'); await flushPromises()
    // 什么都没改时直接关，不用多问一次。
    await leave()
    expect(confirm).not.toHaveBeenCalled()
    expect(drawerOpen(w)).toBe(false)
    await button(w, '编辑说明').trigger('click'); await flushPromises()
    await w.get('textarea[data-test="human-responsibility"]').setValue('负责盘点口径')
    await leave()
    expect(confirm.mock.calls[0]![0]).toContain('放弃尚未保存')
    expect(drawerOpen(w)).toBe(true)
    expect(w.get<HTMLTextAreaElement>('textarea[data-test="human-responsibility"]').element.value).toBe('负责盘点口径')
    await leave()
    expect(drawerOpen(w)).toBe(false)
    expect(api.writes()).toEqual([])
    w.unmount()
  })

  it('also asks before dropping a colleague that was picked but not saved', async () => {
    fakeApi({ [`GET ${list}`]: [], [`GET ${options}`]: [person] })
    const confirm = answerConfirm('no')
    const w = await open()
    await w.get('[data-test="add-human"]').trigger('click'); await flushPromises()
    w.findComponent({ name: 'ElSelect' }).vm.$emit('update:modelValue', 'u2'); await flushPromises()
    await button(w, '关闭').trigger('click'); await flushPromises()
    expect(confirm).toHaveBeenCalledTimes(1)
    expect(drawerOpen(w)).toBe(true)
    w.unmount()
  })
})

describe('business system grants', () => {
  const grants = '/api/admin/bots/b1/system-grants'
  const system = { description: '', base_url: 'https://erp.example.com', openapi_url: '', enabled: true, sort_order: 0, default_for_all_bots: false, allowed_bot_ids: null, version: 1, token_delivery: 'proxy' }
  const catalog = { page: 1, per_page: 50, total: 2, items: [{ ...system, key: 'orders', name: '订单' }, { ...system, key: 'stock', name: '库存' }] }
  const open = async () => {
    const w = mount(SystemGrants, { props: { botId: 'b1' }, global: { plugins } })
    await flushPromises()
    return {
      w,
      granted: () => ['orders', 'stock'].filter(key => w.get<HTMLInputElement>(`input[value="${key}"]`).element.checked),
      writable: (key: string) => w.get(`[data-test="allow-write-${key}"]`).classes('is-checked'),
      save: () => w.get('[data-test="save-grants"]'),
    }
  }

  it('puts both the systems and their write access back when changes are undone', async () => {
    const api = fakeApi({ 'GET /api/admin/systems': catalog, [`GET ${grants}`]: { is_assistant: false, system_keys: ['orders'], write_keys: ['orders'], version: 3 } })
    const { w, granted, writable, save } = await open()
    await w.get('[data-test="allow-write-orders"]').trigger('click')
    await w.get('input[value="stock"]').setValue(true)
    await w.get('[data-test="allow-write-stock"]').trigger('click')
    expect(granted()).toEqual(['orders', 'stock'])
    expect(writable('orders')).toBe(false)
    expect(save().attributes('disabled')).toBeUndefined()
    await button(w, '重置').trigger('click')
    expect(granted()).toEqual(['orders'])
    expect(writable('orders')).toBe(true)
    expect(save().attributes('disabled')).toBeDefined()
    // 再勾回来时不能带着撤销前打开的写权限。
    await w.get('input[value="stock"]').setValue(true)
    expect(writable('stock')).toBe(false)
    expect(api.writes()).toEqual([])
    w.unmount()
  })

  it('reports a refused save and keeps the pending choice for another try', async () => {
    const api = fakeApi({
      'GET /api/admin/systems': catalog, [`GET ${grants}`]: { is_assistant: false, system_keys: ['orders'], write_keys: [], version: 3 },
      [`PUT ${grants}`]: new Refused(409, '授权已被他人修改'),
    })
    const failed = vi.spyOn(ElMessage, 'error'), succeeded = vi.spyOn(ElMessage, 'success')
    const { w, granted, writable, save } = await open()
    await w.get('[data-test="allow-write-orders"]').trigger('click')
    await w.get('input[value="stock"]').setValue(true)
    await save().trigger('click'); await flushPromises()
    expect(failed).toHaveBeenCalledExactlyOnceWith('授权已被他人修改')
    expect(succeeded).not.toHaveBeenCalled()
    expect(w.emitted('saved')).toBeUndefined()
    expect(granted()).toEqual(['orders', 'stock'])
    expect(writable('orders')).toBe(true)
    api.on(`PUT ${grants}`, ({ body }) => ({ ...(body as object), version: 4 }))
    await save().trigger('click'); await flushPromises()
    expect(api.writes()[1]).toMatchObject({ body: { system_keys: ['orders', 'stock'], write_keys: ['orders'] }, ifMatch: '3' })
    expect(succeeded).toHaveBeenCalledTimes(1)
    expect(w.emitted('saved')).toHaveLength(1)
    w.unmount()
  })

  it('keeps saving against the latest version and drops write access of an unticked system', async () => {
    let version = 3
    const api = fakeApi({
      'GET /api/admin/systems': catalog, [`GET ${grants}`]: { is_assistant: false, system_keys: ['orders', 'stock'], write_keys: ['orders'], version },
      [`PUT ${grants}`]: ({ body }) => ({ ...(body as object), version: ++version }),
    })
    const { w, granted, save } = await open()
    const saveNow = async () => { await save().trigger('click'); await flushPromises() }
    // 只动写权限也算改动。
    await w.get('[data-test="allow-write-stock"]').trigger('click')
    await saveNow()
    expect(save().attributes('disabled')).toBeDefined()
    await w.get('input[value="stock"]').setValue(false)
    await saveNow()
    expect(granted()).toEqual(['orders'])
    expect(api.writes()).toMatchObject([
      { body: { system_keys: ['orders', 'stock'], write_keys: ['orders', 'stock'] }, ifMatch: '3' },
      { body: { system_keys: ['orders'], write_keys: ['orders'] }, ifMatch: '4' },
    ])
    w.unmount()
  })

  it('says the grants failed to load instead of showing no systems, and can retry', async () => {
    const api = fakeApi({ 'GET /api/admin/systems': catalog, [`GET ${grants}`]: new Refused(500, '授权读取失败') })
    const { w, granted } = await open()
    expect(w.get('.cm-state').text()).toContain('授权读取失败')
    expect(w.text()).not.toContain(i18n.global.t('infra.noSystems'))
    api.on(`GET ${grants}`, { is_assistant: false, system_keys: ['stock'], write_keys: [], version: 1 })
    await button(w, '重新加载').trigger('click'); await flushPromises()
    expect(w.get('.cm-state').text()).toBe('')
    expect(granted()).toEqual(['stock'])
    w.unmount()
  })
})
