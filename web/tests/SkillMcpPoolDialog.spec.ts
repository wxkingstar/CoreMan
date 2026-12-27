import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus, { ElMessageBox } from 'element-plus'
import { expect, it, vi } from 'vitest'
vi.mock('@/api/skills', () => ({ skills: { mcpPool: vi.fn(), mcpPoolSet: vi.fn(), mcpPoolLoginStart: vi.fn(), mcpPoolLoginComplete: vi.fn(), mcpPoolAccount: vi.fn(), mcpPoolRemove: vi.fn() } }))
import { skills, type McpPool, type Skill } from '@/api/skills'
import SkillMcpPoolDialog from '@/components/skills/SkillMcpPoolDialog.vue'
import { i18n } from '@/i18n'

function field(selector: string) {
  const node = document.querySelector(selector)!
  return (node.matches('input, textarea') ? node : node.querySelector('input, textarea')) as HTMLInputElement
}
const skill = { id: 's1', name: 'figma', install_type: 'mcp', mcp_oauth: true } as Skill
const account = { id: 'a1', label: '设计1', enabled: true, status: 'active', cooling_until: null, usage_today: 3, limited_today: 12, last_limited_at: '2026-12-11T01:00:00Z', last_used_at: null, last_error: null, authorized_by: '王', authorized_at: '2026-12-11T00:00:00Z' } as const

it('adds an account by pasting the callback and shows usage and state', async () => {
  const before: McpPool = { enabled: true, poolable: true, accounts: [{ ...account }] }
  const after: McpPool = { ...before, accounts: [{ ...account }, { ...account, id: 'a2', label: '设计2', usage_today: 0, status: 'invalid' }] }
  vi.mocked(skills.mcpPool).mockResolvedValue(before)
  vi.mocked(skills.mcpPoolLoginStart).mockResolvedValue({ login_id: 'login-1', authorization_url: 'https://www.figma.com/oauth/mcp?state=s', expires_in: 600 })
  vi.mocked(skills.mcpPoolLoginComplete).mockResolvedValue(after)
  const wrapper = mount(SkillMcpPoolDialog, { global: { plugins: [ElementPlus, i18n] }, attachTo: document.body })
  ;(wrapper.vm as unknown as { open: (row: Skill) => Promise<void> }).open(skill)
  await flushPromises()
  const table = document.querySelector('[data-test="mcp-pool-accounts"]')!
  expect(table.textContent).toContain('设计1')
  expect(table.textContent).toContain('3')
  expect(table.textContent).toContain(i18n.global.t('skillEditor.mcpPoolLimited'))
  expect(Array.from(table.querySelectorAll('td')).some(cell => cell.textContent?.trim().startsWith('12'))).toBe(true)
  ;(document.querySelector('[data-test="mcp-pool-add"]') as HTMLElement).click()
  await flushPromises()
  expect(skills.mcpPoolLoginStart).toHaveBeenCalledWith('s1')
  expect(document.querySelector('[data-test="mcp-pool-open"]')!.getAttribute('href')).toBe('https://www.figma.com/oauth/mcp?state=s')
  const callback = field('[data-test="mcp-pool-callback"]')
  callback.value = ' http://localhost:1/callback?code=c&state=s '
  callback.dispatchEvent(new Event('input'))
  const label = field('[data-test="mcp-pool-label"]')
  label.value = '设计2'
  label.dispatchEvent(new Event('input'))
  await flushPromises()
  ;(document.querySelector('[data-test="mcp-pool-complete"]') as HTMLElement).click()
  await flushPromises()
  expect(skills.mcpPoolLoginComplete).toHaveBeenCalledWith('s1', { login_id: 'login-1', callback_url: 'http://localhost:1/callback?code=c&state=s', label: '设计2' })
  expect(document.querySelector('[data-test="mcp-pool-accounts"]')!.textContent).toContain(i18n.global.t('skillEditor.mcpPoolInvalid'))
  expect(document.querySelector('[data-test="mcp-pool-add"]')).not.toBeNull()
  wrapper.unmount()
})

it('locks the pool switch while it is being saved', async () => {
  vi.mocked(skills.mcpPool).mockResolvedValue({ enabled: true, poolable: true, accounts: [] })
  vi.mocked(skills.mcpPoolSet).mockReturnValue(new Promise(() => {}))
  const confirm = vi.spyOn(ElMessageBox, 'confirm').mockResolvedValue('confirm' as never)
  const wrapper = mount(SkillMcpPoolDialog, { global: { plugins: [ElementPlus, i18n] }, attachTo: document.body })
  void (wrapper.vm as unknown as { open: (row: Skill) => Promise<void> }).open(skill)
  await flushPromises()
  await wrapper.get('[data-test="mcp-pool-switch"]').trigger('click')
  await flushPromises()
  expect(skills.mcpPoolSet).toHaveBeenCalledTimes(1)
  await wrapper.get('[data-test="mcp-pool-switch"]').trigger('click')
  await flushPromises()
  expect(confirm).toHaveBeenCalledTimes(1)
  expect(skills.mcpPoolSet).toHaveBeenCalledTimes(1)
  confirm.mockRestore()
  wrapper.unmount()
})
