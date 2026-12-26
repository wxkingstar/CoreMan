import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus, { ElMessage, ElMessageBox } from 'element-plus'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const { user } = vi.hoisted(() => ({ user: { role: 'ai_committee' } }))
vi.mock('@/stores/auth', () => ({ useAuthStore: () => ({ user }) }))
vi.mock('@/api/skills', () => ({ allSkills: vi.fn(), skills: { sources: vi.fn(), presets: vi.fn(), remove: vi.fn(), setGlobal: vi.fn() } }))

import { allSkills, skills, type Skill } from '@/api/skills'
import { i18n } from '@/i18n'
import SkillsView from '@/views/SkillsView.vue'

const t = i18n.global.t
const skill = (name: string, over: Partial<Skill> = {}) => ({
  id: name, name, revision: 2, source_id: 'tools', description: '', category: null, security_level: 'public', version: '1.0', env_groups: [], selectable_env_groups: {},
  data_sources: null, default_data_source: null, doris_enabled_groups: [], user_env_vars: {}, install_type: 'git', external_repo_url: null, security_prompt_template: null,
  enabled: true, has_mcp_config: false, mcp_oauth: false, is_global: false, ...over,
}) as Skill

// 关掉的确认框要等收起动画结束才离开页面，所以取最后打开的那个。
const box = () => [...document.querySelectorAll<HTMLElement>('.el-message-box')].pop()!
const answer = async (label: string) => { [...box().querySelectorAll<HTMLButtonElement>('button')].find((b) => b.textContent?.trim() === label)!.click(); await flushPromises() }
const accept = async () => { box().querySelector<HTMLButtonElement>('.el-message-box__btns .el-button--primary')!.click(); await flushPromises() }

async function render() {
  const wrapper = mount(SkillsView, { global: { plugins: [ElementPlus, i18n] }, attachTo: document.body })
  await flushPromises()
  return wrapper
}
type View = Awaited<ReturnType<typeof render>>
const names = (wrapper: View) => wrapper.findAll('#pane-catalog .el-table__body tbody tr').map((row) => row.find('td').text())
const search = async (wrapper: View, text: string) => { await wrapper.get(`input[aria-label="${t('common.search')}"]`).setValue(text) }
const globalSwitch = (wrapper: View, name: string) => wrapper.get(`[data-test="global-${name}"]`)
const flip = async (wrapper: View, name: string) => { await globalSwitch(wrapper, name).trigger('click'); await flushPromises() }

describe('skill catalog', () => {
  beforeEach(() => {
    vi.resetAllMocks()
    user.role = 'ai_committee'
    vi.mocked(skills.sources).mockResolvedValue([{ id: 'tools', key: 'tools', label: 'Tools' }, { id: 'extra', key: 'extra', label: 'Extra' }] as never)
    vi.mocked(skills.presets).mockResolvedValue([])
    vi.mocked(allSkills).mockResolvedValue([])
    vi.spyOn(ElMessage, 'success').mockReturnValue({ close: () => {} })
    vi.spyOn(ElMessage, 'error').mockReturnValue({ close: () => {} })
  })
  afterEach(() => { ElMessageBox.close(); ElMessage.closeAll(); vi.restoreAllMocks(); document.body.innerHTML = '' })

  it('narrows the list by name, description and source, ignoring case', async () => {
    vi.mocked(allSkills).mockResolvedValue([
      skill('Order-Query', { description: '查订单' }), skill('stock-report', { description: 'Weekly ORDER summary' }), skill('stock-sync', { source_id: 'extra' }),
    ])
    const wrapper = await render()
    expect(names(wrapper)).toEqual(['Order-Query', 'stock-report', 'stock-sync'])
    await search(wrapper, 'STOCK')
    expect(names(wrapper)).toEqual(['stock-report', 'stock-sync'])
    // 说明里提到的也算。
    await search(wrapper, 'order')
    expect(names(wrapper)).toEqual(['Order-Query', 'stock-report'])
    await search(wrapper, '没有这个技能')
    expect(names(wrapper)).toEqual([])

    await search(wrapper, 'stock')
    const option = [...document.querySelectorAll<HTMLElement>('.el-select-dropdown__item')].find((o) => o.textContent?.trim() === 'Extra')!
    option.click(); await flushPromises()
    expect(names(wrapper)).toEqual(['stock-sync'])
    await search(wrapper, '')
    expect(names(wrapper)).toEqual(['stock-sync'])
    wrapper.unmount()
  })

  // 「卸载」会把随全局装上的副本从所有员工那里删掉，「保留」不删：按钮不能对调，直接关掉则什么都不做。
  it('uninstalls the automatically installed copies only when that button is chosen', async () => {
    vi.mocked(allSkills).mockResolvedValue([skill('file-share', { is_global: true })])
    vi.mocked(skills.setGlobal).mockResolvedValue({ is_global: false, uninstalled: [{ bot_id: 'b1', bot_name: 'demo-bot' }, { bot_id: 'b2', bot_name: 'other-bot' }] })
    const wrapper = await render()
    await flip(wrapper, 'file-share')
    expect(box().textContent).toContain('file-share')
    box().querySelector<HTMLButtonElement>('.el-message-box__headerbtn')!.click(); await flushPromises()
    expect(skills.setGlobal).not.toHaveBeenCalled()

    await flip(wrapper, 'file-share')
    await answer(t('skillEditor.globalOffUninstall'))
    expect(skills.setGlobal).toHaveBeenCalledTimes(1)
    expect(skills.setGlobal).toHaveBeenCalledWith(expect.objectContaining({ id: 'file-share' }), { is_global: false, keep_installed: false })
    expect(ElMessage.success).toHaveBeenCalledWith(t('skillEditor.globalUninstalled', { count: 2 }))
    expect(globalSwitch(wrapper, 'file-share').classes()).not.toContain('is-checked')
    wrapper.unmount()
  })

  it('keeps the installed copies when that button is chosen', async () => {
    vi.mocked(allSkills).mockResolvedValue([skill('file-share', { is_global: true })])
    vi.mocked(skills.setGlobal).mockResolvedValue({ is_global: false, uninstalled: [] })
    const wrapper = await render()
    await flip(wrapper, 'file-share')
    await answer(t('skillEditor.globalOffKeep'))
    expect(skills.setGlobal).toHaveBeenCalledWith(expect.objectContaining({ id: 'file-share' }), { is_global: false, keep_installed: true })
    expect(ElMessage.success).toHaveBeenCalledWith(t('skillEditor.globalKept'))
    wrapper.unmount()
  })

  it('names the employees that were skipped when a skill becomes global, and why', async () => {
    vi.mocked(allSkills).mockResolvedValue([skill('file-share')])
    vi.mocked(skills.setGlobal).mockResolvedValue({ is_global: true, queued: [{ bot_id: 'b1', bot_name: 'demo-bot' }], skipped: [{ bot_id: 'b2', bot_name: 'other-bot', reason: '节点离线' }, { bot_id: 'b3', bot_name: null, reason: '没有运行时' }] })
    const wrapper = await render()
    await flip(wrapper, 'file-share')
    await accept()
    expect(ElMessage.success).toHaveBeenCalledWith(t('skillEditor.globalQueued', { count: 1 }))
    const warning = document.querySelector('.el-message--warning')?.textContent
    expect(warning).toContain(t('skillEditor.upgradeSkipped', { count: 2, detail: 'other-bot（节点离线）；b3（没有运行时）' }))
    expect(globalSwitch(wrapper, 'file-share').classes()).toContain('is-checked')
    expect(globalSwitch(wrapper, 'file-share').find('.is-loading').exists()).toBe(false)
    wrapper.unmount()
  })

  it.each([
    ['nobody needs it', { is_global: true, queued: [], skipped: [] }, true],
    ['everyone was skipped', { is_global: true, queued: [], skipped: [{ bot_id: 'b2', bot_name: 'other-bot', reason: '节点离线' }] }, false],
  ])('says there was nothing to install only when %s', async (_case, result, nothing) => {
    vi.mocked(allSkills).mockResolvedValue([skill('file-share')])
    vi.mocked(skills.setGlobal).mockResolvedValue(result)
    const wrapper = await render()
    await flip(wrapper, 'file-share')
    await accept()
    expect(vi.mocked(ElMessage.success).mock.calls).toEqual(nothing ? [[t('skillEditor.globalNone')]] : [])
    expect(!!document.querySelector('.el-message--warning')).toBe(!nothing)
    wrapper.unmount()
  })

  it('shows the reason and reloads the list when the global switch is refused', async () => {
    vi.mocked(allSkills).mockResolvedValueOnce([skill('file-share')]).mockResolvedValue([skill('file-share', { enabled: false })])
    vi.mocked(skills.setGlobal).mockRejectedValue(new Error('技能已停用，不能设为全局'))
    const wrapper = await render()
    await flip(wrapper, 'file-share')
    await accept()
    expect(ElMessage.error).toHaveBeenCalledWith('技能已停用，不能设为全局')
    expect(ElMessage.success).not.toHaveBeenCalled()
    expect(globalSwitch(wrapper, 'file-share').classes()).not.toContain('is-checked')
    // 重取之后才看得到它已经被别人停用。
    expect(wrapper.get('[data-test="enabled-file-share"]').classes()).not.toContain('is-checked')
    wrapper.unmount()
  })

  it('says why the catalog could not be loaded and loads it on retry', async () => {
    vi.mocked(allSkills).mockRejectedValueOnce(new Error('服务暂时不可用')).mockResolvedValue([skill('file-share')])
    const wrapper = await render()
    expect(wrapper.text()).toContain('服务暂时不可用')
    await wrapper.findAll('button').find((b) => b.text() === t('workspace.retry'))!.trigger('click'); await flushPromises()
    expect(wrapper.text()).not.toContain('服务暂时不可用')
    expect(names(wrapper)).toEqual(['file-share'])
    wrapper.unmount()
  })

  it('shows who still uses a skill that cannot be deleted and reloads the list', async () => {
    vi.mocked(allSkills).mockResolvedValueOnce([skill('file-share')]).mockResolvedValue([skill('file-share'), skill('new-one')])
    vi.mocked(skills.remove).mockRejectedValue(new Error('仍有 AI 员工在用：demo-bot'))
    const wrapper = await render()
    await wrapper.get('[data-test="delete-file-share"]').trigger('click'); await flushPromises()
    await accept()
    expect(ElMessage.error).toHaveBeenCalledWith('仍有 AI 员工在用：demo-bot')
    expect(ElMessage.success).not.toHaveBeenCalled()
    expect(names(wrapper)).toEqual(['file-share', 'new-one'])
    expect(wrapper.get('[data-test="delete-file-share"]').classes()).not.toContain('is-loading')
    wrapper.unmount()
  })

  // 停用的、需审核的技能不能设为全局；已经是全局的总能取消。
  it('only lets enabled skills without review become global, but always lets one be switched off', async () => {
    vi.mocked(allSkills).mockResolvedValue([
      skill('open'), skill('disabled', { enabled: false }), skill('reviewed', { security_level: 'internal' }), skill('was-global', { enabled: false, is_global: true }),
    ])
    const wrapper = await render()
    const locked = ['open', 'disabled', 'reviewed', 'was-global'].filter((name) => globalSwitch(wrapper, name).classes().includes('is-disabled'))
    expect(locked).toEqual(['disabled', 'reviewed'])
    wrapper.unmount()
  })

  it.each([
    ['member', false], ['team_lead', false], ['ai_committee', true], ['platform_admin', true],
  ])('shows sources, presets and management controls to %s: %s', async (role, manager) => {
    user.role = role
    vi.mocked(allSkills).mockResolvedValue([skill('file-share', { is_global: true })])
    const wrapper = await render()
    expect(wrapper.findAll('[role="tab"]').map((tab) => tab.text())).toEqual(manager ? [t('skill.catalog'), t('skill.sources'), t('skill.presets')] : [t('skill.catalog')])
    expect(names(wrapper)).toEqual(['file-share'])
    for (const control of ['enabled', 'global', 'upgrade', 'delete']) expect(wrapper.find(`[data-test="${control}-file-share"]`).exists(), control).toBe(manager)
    expect(wrapper.findAll('button').some((b) => b.text() === t('skillEditor.newSkill'))).toBe(manager)
    // 环境预设接口只对管理角色开放，普通成员的页面不能因为它报错。
    expect(vi.mocked(skills.presets).mock.calls.length > 0).toBe(manager)
    wrapper.unmount()
  })
})
