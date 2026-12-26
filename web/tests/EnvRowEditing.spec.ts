import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus, { ElMessage } from 'element-plus'
import { createPinia } from 'pinia'
import { afterEach, describe, expect, it, vi } from 'vitest'
import type { BotOut } from '@/api/types'
import EnvVarsEditor from '@/components/EnvVarsEditor.vue'
import SkillEnvEditor from '@/components/SkillEnvEditor.vue'
import { i18n } from '@/i18n'
import type { EnvEntry } from '@/utils/dotenv'
import BotForm from '@/views/BotForm.vue'
import { button, fakeApi } from './panelHarness'

// 两个编辑器默认都是逐行模式：用例不切模式，直接在默认界面上改，并像真实页面那样把值流回去。
const plugins = [ElementPlus, i18n]
afterEach(() => { vi.restoreAllMocks() })

describe('employee variables edited row by row', () => {
  const open = (modelValue: Record<string, string>, props = {}) => {
    const w = mount(EnvVarsEditor, {
      props: { modelValue, 'onUpdate:modelValue': (value: Record<string, string>) => void w.setProps({ modelValue: value }), ...props },
      global: { plugins },
    })
    return { w, value: () => w.props('modelValue'), key: (index: number) => w.get(`[data-test="row-key-${index}"] input`), cell: (index: number) => w.get(`[data-test="row-value-${index}"] input`) }
  }

  it('passes on a changed value and a renamed variable', async () => {
    const { w, value, key, cell } = open({ REGION: 'cn', API_KEY: 'ab••••gh' })
    await cell(1).setValue('new-secret')
    expect(value()).toEqual({ REGION: 'cn', API_KEY: 'new-secret' })
    await key(0).setValue(' AREA ')
    expect(value()).toEqual({ AREA: 'cn', API_KEY: 'new-secret' })
    w.unmount()
  })

  it('adds a variable once it has a name', async () => {
    const { w, value, key, cell } = open({ REGION: 'cn' })
    await w.get('[data-test="add-row"]').trigger('click')
    await cell(1).setValue('30')
    // 没有名字的行不能提交，但要留在界面上等用户补。
    expect(value()).toEqual({ REGION: 'cn' })
    await key(1).setValue('TIMEOUT')
    expect(value()).toEqual({ REGION: 'cn', TIMEOUT: '30' })
    w.unmount()
  })

  it('deletes the chosen variable and only that one', async () => {
    const { w, value, key } = open({ REGION: 'cn', API_KEY: 'ab••••gh', TIMEOUT: '30' })
    await w.get('[data-test="row-del-1"]').trigger('click')
    expect(value()).toEqual({ REGION: 'cn', TIMEOUT: '30' })
    expect((key(1).element as HTMLInputElement).value).toBe('TIMEOUT')
    expect(w.find('[data-test="row-key-2"]').exists()).toBe(false)
    w.unmount()
  })

  it('offers nothing to edit when it is read only', () => {
    const { w, cell } = open({ REGION: 'cn' }, { readonly: true })
    expect(cell(0).attributes('disabled')).toBeDefined()
    expect(w.findAll('button')).toHaveLength(0)
    w.unmount()
  })
})

describe('employee form with variables', () => {
  const bot = {
    id: 'b1', bot_key: 'demo_bot', platform: 'wecom', name: '示例员工', description: '', avatar_url: null, enabled: true, team_id: null, team_name: null,
    created_by: 'me', created_by_name: '小王', relay_server_id: 'r1', relay_name: 'node-1', relay_url: null, model: 'demo-model', backend: 'claude', working_dir: '/srv/demo_bot',
    workspace_state: 'ready', workspace_error: null, verbosity_level: 4, effort_level: null, sse_timeout_seconds: 3600, welcome_message: null, rich_cards: true, dev_mode: false,
    notify_webhook_url: null, group_observe: 'off', group_observe_scope: '', group_role: 'member', unprompted_system_tokens: false, auto_switch: 'on', group_observe_ready: false,
    member_count: 0, allowed_user_count: 0, version: 8, created_at: '', updated_at: '',
    permissions: { role: 'creator', can_view_sensitive: true, can_view_env_full: false, can_edit: true, can_switch_relay: true, can_toggle: true, can_delete: true, can_manage_members: true, can_reassign_team: false },
    system_prompt: '你是示例员工', credentials: { bot_id: 'bot-1', secret: '••••' }, env_vars: { REGION: 'cn', API_KEY: 'ab••••gh' },
  } as BotOut
  const open = async () => {
    const api = fakeApi({
      'GET /api/admin/relay-servers': { items: [], total: 0, page: 1, per_page: 200 }, 'GET /api/admin/model-catalog': [],
      'GET /api/admin/relay-servers/r1/models': { provider: 'claude', mode: 'inherit', models: ['demo-model'], default: 'demo-model' },
      'PATCH /api/admin/bots/b1': bot,
    })
    const w = mount(BotForm, { props: { mode: 'edit', bot }, global: { plugins: [createPinia(), ElementPlus, i18n] } })
    await flushPromises()
    return { api, w, save: async () => { await w.get('[data-test="submit"]').trigger('click'); await flushPromises() } }
  }

  it('saves rows that were changed, added and deleted, leaving untouched secrets masked', async () => {
    const { api, w, save } = await open()
    await w.get('[data-test="row-del-0"]').trigger('click')
    await w.get('[data-test="add-row"]').trigger('click')
    await w.get('[data-test="row-key-1"] input').setValue('TIMEOUT')
    await w.get('[data-test="row-value-1"] input').setValue('30')
    await save()
    expect(api.writes()).toMatchObject([{ method: 'PATCH', url: '/api/admin/bots/b1', ifMatch: '"8"' }])
    expect(api.writes()[0]!.body).toEqual({ env_vars: { API_KEY: 'ab••••gh', TIMEOUT: '30' } })
    expect(w.emitted('saved')).toHaveLength(1)
    w.unmount()
  })

  it('saves when only the value of one variable was replaced', async () => {
    const { api, w, save } = await open()
    await w.get('[data-test="row-value-1"] input').setValue('new-secret')
    await save()
    expect(api.writes()[0]?.body).toEqual({ env_vars: { REGION: 'cn', API_KEY: 'new-secret' } })
    w.unmount()
  })

  it.each([
    ['raw', '[data-test="raw-text"] textarea', 'REGION=cn\nAPI_KEY="unfinished', '第 2 行'],
    ['json', '[data-test="json-text"] textarea', '{"REGION": ', '环境变量格式不正确'],
  ])('warns about %s text that cannot be read and does not send it', async (mode, area, text, reason) => {
    const warned = vi.spyOn(ElMessage, 'warning')
    const { api, w, save } = await open()
    await w.get(`[data-test="mode-${mode}"]`).trigger('click')
    await w.get(area).setValue(text)
    await w.get(area).trigger('blur')
    expect(warned).toHaveBeenCalledTimes(1)
    expect(warned.mock.calls[0]![0]).toContain(reason)
    await save()
    expect(api.writes()).toEqual([])
    w.unmount()
  })
})

describe('skill preset variables edited row by row', () => {
  const open = (modelValue: EnvEntry[]) => {
    const w = mount(SkillEnvEditor, {
      props: { modelValue, 'onUpdate:modelValue': (value: EnvEntry[]) => void w.setProps({ modelValue: value }) }, global: { plugins },
    })
    const field = (label: string) => w.get(`input[aria-label="${label}"]`)
    return { w, field, saved: () => w.vm.read() }
  }

  it('saves a renamed variable and a replaced value', async () => {
    const { w, field, saved } = open([{ key: 'API_KEY', value: 'ab••••gh' }, { key: 'REGION', value: 'cn' }])
    await field('变量值 1').setValue('new-secret')
    await field('变量名 2').setValue('AREA')
    expect(saved()).toEqual([{ key: 'API_KEY', value: 'new-secret' }, { key: 'AREA', value: 'cn' }])
    expect((field('变量值 1').element as HTMLInputElement).value).toBe('new-secret')
    w.unmount()
  })

  it('adds an empty row to fill in and deletes only the chosen one', async () => {
    const { w, field, saved } = open([{ key: 'API_KEY', value: 'ab••••gh' }, { key: 'REGION', value: 'cn' }])
    await button(w, '添加变量').trigger('click')
    await field('变量名 3').setValue('TIMEOUT')
    await field('变量值 3').setValue('30')
    expect(saved()).toEqual([{ key: 'API_KEY', value: 'ab••••gh' }, { key: 'REGION', value: 'cn' }, { key: 'TIMEOUT', value: '30' }])
    await w.get('button[aria-label="删除 2"]').trigger('click')
    expect(saved()).toEqual([{ key: 'API_KEY', value: 'ab••••gh' }, { key: 'TIMEOUT', value: '30' }])
    w.unmount()
  })

  it('refuses a name used twice, and a masked value moved to another name', async () => {
    const { w, field, saved } = open([{ key: 'API_KEY', value: 'ab••••gh' }, { key: 'REGION', value: 'cn' }])
    await field('变量名 2').setValue('API_KEY')
    expect(saved).toThrow('第 2 行')
    await field('变量名 2').setValue('REGION')
    // 后端按变量名找回原值，改了名就找不回来，只能重填。
    await field('变量名 1').setValue('TOKEN')
    expect(saved).toThrow('掩码已被修改')
    await field('变量值 1').setValue('complete-new-value')
    expect(saved()).toEqual([{ key: 'TOKEN', value: 'complete-new-value' }, { key: 'REGION', value: 'cn' }])
    w.unmount()
  })

  it('stops a half-deleted mask from being saved, and clears the warning once it is corrected', async () => {
    const { w, field, saved } = open([{ key: 'API_KEY', value: 'ab••••gh' }])
    await field('变量值 1').setValue('newvalue••••gh')
    expect(saved).toThrow('掩码已被修改')
    await flushPromises()
    expect(w.get('[role="alert"]').text()).toContain('掩码已被修改')
    await field('变量值 1').setValue('complete-new-value')
    expect(w.find('[role="alert"]').exists()).toBe(false)
    expect(saved()).toEqual([{ key: 'API_KEY', value: 'complete-new-value' }])
    w.unmount()
  })
})
