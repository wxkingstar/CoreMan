import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import ElementPlus, { ElMessage } from 'element-plus'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type { Component } from 'vue'

vi.mock('qrcode', () => ({ default: { toDataURL: vi.fn().mockResolvedValue('data:image/png;base64,qr') } }))
vi.mock('@/api/admin', () => ({ bots: { list: vi.fn().mockResolvedValue({ items: [] }) }, users: { list: vi.fn().mockResolvedValue({ items: [] }) } }))
vi.mock('@/api/feishuApps', () => ({ feishuApps: { startRegistration: vi.fn(), registration: vi.fn(), cancelRegistration: vi.fn() } }))
vi.mock('@/api/wecomBots', () => ({ wecomBots: { startProvision: vi.fn(), provision: vi.fn(), cancelProvision: vi.fn() } }))
vi.mock('@/api/wecomBinding', () => ({ wecomBinding: { startScan: vi.fn(), pollScan: vi.fn(), cancelScan: vi.fn() } }))
vi.mock('@/api/runtimeNodes', () => ({ runtimeNodes: { createLink: vi.fn() } }))
vi.mock('@/api/skills', () => ({ skills: { save: vi.fn(), mcpPool: vi.fn(), mcpPoolRemove: vi.fn() } }))
vi.mock('@/api/workTasks', () => ({
  workTasks: { answer: vi.fn(), attachments: vi.fn(), deleteAttachment: vi.fn(), attachmentUrl: () => '/a', attachmentThumbUrl: () => '/t' },
}))

import { feishuApps } from '@/api/feishuApps'
import { runtimeNodes } from '@/api/runtimeNodes'
import { skills } from '@/api/skills'
import { wecomBinding } from '@/api/wecomBinding'
import { wecomBots } from '@/api/wecomBots'
import { workTasks } from '@/api/workTasks'
import FeishuRegistrationDialog from '@/components/feishuApp/FeishuRegistrationDialog.vue'
import SetupRuntimeStep from '@/components/onboarding/SetupRuntimeStep.vue'
import SkillEditorDialog from '@/components/skills/SkillEditorDialog.vue'
import SkillMcpPoolDialog from '@/components/skills/SkillMcpPoolDialog.vue'
import WecomProvisionDialog from '@/components/wecomBot/WecomProvisionDialog.vue'
import WecomBindDialog from '@/components/wecomPersonal/WecomBindDialog.vue'
import WorkTaskAsk from '@/components/workTasks/WorkTaskAsk.vue'
import WorkTaskAttachments from '@/components/workTasks/WorkTaskAttachments.vue'
import { i18n } from '@/i18n'
import { at, click, closeConfirmBox, expectSentOnce, labelled, loading, type Submission } from './submitOnce'

const t = i18n.global.t
let wrapper: VueWrapper
async function render(component: Component, props: Record<string, unknown> = {}, stubs: Record<string, boolean> = {}) {
  wrapper = mount(component, {
    // 弹窗要能由自己关掉：父级照常把 visible 传回去。
    props: { ...props, 'onUpdate:visible': (visible: boolean) => wrapper.setProps({ visible }) },
    global: { plugins: [ElementPlus, i18n], directives: { loading }, stubs }, attachTo: document.body,
  })
  await flushPromises()
}

const registration = (over: Record<string, unknown>) => ({ id: 's1', status: 'pending', url: 'https://example.com/scan', expires_at: '2026-01-05T08:05:00Z', retry_after: 30, error: null, reused: false, ...over })
const binding = (status: string) => ({ status: 'unbound', scan: registration({ status, upstream_status: 'init' }) })
const ask = (over: Record<string, unknown>) => ({
  id: 'a1', kind: 'question', to: null, question: '方案定哪个', why: '', context: '', options: [{ key: 'o1', label: '第一个' }],
  other: true, needs_text: ['other'], mine: true, can_answer: true, ...over,
})
const openPool = async () => {
  vi.mocked(skills.mcpPool).mockResolvedValue({ enabled: true, poolable: true, accounts: [{ id: 'p1', label: '账号一', enabled: true, status: 'active' }] } as never)
  await render(SkillMcpPoolDialog)
  await (wrapper.vm as unknown as { open: (row: unknown) => Promise<void> }).open({ id: 'k1', name: 'demo' })
  await flushPromises()
}

const SUBMISSIONS: Submission[] = [
  {
    name: 'a Feishu scan despite an unused app', send: feishuApps.startRegistration, press: at('[data-test="registration-new"]'), retry: false,
    open: () => { vi.mocked(feishuApps.startRegistration).mockResolvedValue(registration({ status: 'succeeded', app_id: 'cli_1', reused: true }) as never); return render(FeishuRegistrationDialog, { purpose: 'create', visible: true }) },
  },
  {
    name: 'a new Feishu scan after a denied one', send: feishuApps.startRegistration, press: at('[data-test="registration-retry"]'), retry: false,
    open: () => { vi.mocked(feishuApps.startRegistration).mockResolvedValue(registration({ status: 'denied' }) as never); return render(FeishuRegistrationDialog, { purpose: 'create', visible: true }) },
  },
  {
    name: 'a WeCom scan despite an unused bot', send: wecomBots.startProvision, press: at('[data-test="provision-new"]'), retry: false,
    open: () => { vi.mocked(wecomBots.startProvision).mockResolvedValue(registration({ status: 'succeeded', wecom_bot_id: 'aib-1', reused: true }) as never); return render(WecomProvisionDialog, { visible: true }) },
  },
  {
    name: 'a new WeCom scan after an expired one', send: wecomBots.startProvision, press: at('[data-test="provision-retry"]'), retry: false,
    open: () => { vi.mocked(wecomBots.startProvision).mockResolvedValue(registration({ status: 'expired' }) as never); return render(WecomProvisionDialog, { visible: true }) },
  },
  {
    name: 'a new personal WeCom scan', send: wecomBinding.startScan, press: at('[data-test="bind-retry"]'),
    open: () => { vi.mocked(wecomBinding.startScan).mockResolvedValue(binding('expired') as never); return render(WecomBindDialog, { visible: true }) },
  },
  {
    name: 'an install link', send: runtimeNodes.createLink, press: at('[data-test="create-install-link"]'),
    open: () => render(SetupRuntimeStep, { done: false, nodes: [], now: 0 }),
  },
  {
    name: 'a skill', send: skills.save, press: labelled(t('common.save')),
    open: async () => {
      await render(SkillEditorDialog, { sources: [{ id: 'tools', label: 'Tools' }], presets: [] })
      ;(wrapper.vm as unknown as { open: (row: null, source: string) => void }).open(null, 'tools')
      await flushPromises()
      await wrapper.get('input[placeholder="mysql-query"]').setValue('demo-query')
    },
  },
  {
    name: 'removal of a shared account', send: skills.mcpPoolRemove, press: labelled(t('common.delete'), '[data-test="mcp-pool-accounts"]'), confirms: true, open: openPool,
  },
  {
    name: 'answers to several questions', send: workTasks.answer, press: at('[data-test="ask-items-submit"]'),
    open: () => render(WorkTaskAsk, { code: 'T-1-Q1', ask: ask({
      options: [{ key: 'items', label: '提交' }], items: [{ key: 'q1', question: '几天', options: [{ key: 'a', label: '2 天' }, { key: 'b', label: '3 天' }], recommended: 'a' }],
    }) }),
  },
  {
    name: 'an answer in the member’s own words', send: workTasks.answer, press: at('[data-test="ask-submit"]'),
    locks: [at('[data-test="ask-submit"]'), at('[data-test="ask-option-other"]')],
    open: async () => {
      await render(WorkTaskAsk, { code: 'T-1-Q1', ask: ask({}) })
      await click(at('[data-test="ask-option-other"]'))
      await wrapper.get('textarea').setValue('两个都不要')
    },
  },
  {
    name: 'removal of a task attachment', send: workTasks.deleteAttachment, press: at('[data-test="attachment-delete"]'), confirms: true,
    open: () => { vi.mocked(workTasks.attachments).mockResolvedValue([{ id: 1, filename: 'a.txt', content_type: 'text/plain', size: 1, from: '李雷', added_at: null, can_delete: true }] as never); return render(WorkTaskAttachments, { code: 'T-1' }) },
  },
]

beforeEach(() => {
  for (const kind of ['success', 'error', 'warning'] as const) vi.spyOn(ElMessage, kind).mockReturnValue({ close: () => {} })
})
afterEach(async () => {
  if (wrapper.exists()) wrapper.unmount()
  await closeConfirmBox()
  vi.restoreAllMocks()
})

describe('two quick clicks in a dialog', () => {
  it.each(SUBMISSIONS)('send $name only once', expectSentOnce)
})

describe('closing a scan dialog that is still waiting', () => {
  it.each([
    { name: 'Feishu', component: FeishuRegistrationDialog, start: feishuApps.startRegistration, cancel: feishuApps.cancelRegistration, row: registration({}) },
    { name: 'WeCom', component: WecomProvisionDialog, start: wecomBots.startProvision, cancel: wecomBots.cancelProvision, row: registration({}) },
    { name: 'personal WeCom', component: WecomBindDialog, start: wecomBinding.startScan, cancel: wecomBinding.cancelScan, row: binding('pending') },
  ])('cancels the $name scan once however often it is clicked', async ({ component, start, cancel, row }) => {
    vi.mocked(start as () => unknown).mockReset().mockResolvedValue(row)
    vi.mocked(cancel as () => unknown).mockReset().mockResolvedValue(binding('cancelled'))
    // 弹窗收起时才告诉外面「关了」，这里不能用测试库默认的动画替身。
    await render(component as Component, { purpose: 'create', visible: true }, { transition: false })
    const cross = document.querySelector<HTMLElement>('.el-dialog__headerbtn')!
    cross.click()
    cross.click()
    await flushPromises()
    await vi.waitFor(() => expect(wrapper.props()).toMatchObject({ visible: false }))
    expect(cancel).toHaveBeenCalledTimes(1)
  })
})
