import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus, { ElMessage, ElMessageBox } from 'element-plus'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { http } from '@/api/client'
import type { ExtensionTarget } from '@/api/assistantsAdmin'
import AssistantExtensions from '@/components/AssistantExtensions.vue'
import { i18n } from '@/i18n'

const path = '/api/admin/assistants/extensions'
const target: ExtensionTarget = { skill_id: 'skill', system_key: null, kind: 'git', name: 'test', revision: 4, problem: null, release: null }
const preview = { id: 'candidate', files: ['SKILL.md', 'guide.txt'], digest: 'a'.repeat(64), size: 123, tools: [], background: false }
const response = (data: unknown) => ({ data: { code: 0, data } })
const render = async (over: Partial<ExtensionTarget> = {}) => {
  vi.spyOn(http, 'get').mockResolvedValue(response({ targets: [{ ...target, ...over }] }))
  const wrapper = mount(AssistantExtensions, { global: { plugins: [ElementPlus, i18n] } })
  await flushPromises()
  expect(http.get).toHaveBeenCalledWith(path)
  return wrapper
}
const click = async (wrapper: Awaited<ReturnType<typeof render>>, action: string) => {
  await wrapper.get(`[data-test="${action}"]`).trigger('click')
  await flushPromises()
}

beforeEach(() => {
  vi.restoreAllMocks()
  vi.spyOn(ElMessage, 'success').mockReturnValue({ close: () => {} })
  vi.spyOn(ElMessage, 'error').mockReturnValue({ close: () => {} })
  vi.spyOn(http, 'post').mockResolvedValue(response(preview))
  vi.spyOn(http, 'put').mockResolvedValue(response(preview))
  vi.spyOn(http, 'delete').mockResolvedValue(response({}))
})

describe('global personal assistant releases', () => {
  it('publishes only the reviewed Git digest and defaults to attended use', async () => {
    const wrapper = await render()
    await click(wrapper, 'select')
    expect(wrapper.find('[data-test="add"]').exists()).toBe(false)
    await click(wrapper, 'prepare')
    expect(http.post).toHaveBeenCalledWith(path + '/prepare', {
      skill_id: 'skill', system_key: null, revision: 4, background: false, tools: [],
    }, expect.any(Object))
    expect(http.put).not.toHaveBeenCalled()
    expect(wrapper.text()).toContain(preview.digest)
    expect(wrapper.text()).toContain('guide.txt')
    expect(wrapper.get('a[download]').attributes('href')).toBe(path + '/candidate/archive')
    await click(wrapper, 'publish')
    expect(http.put).toHaveBeenCalledWith(path + '/candidate', { digest: preview.digest })
    expect(http.get).toHaveBeenCalledTimes(2)
    wrapper.unmount()
  })

  it.each([null, '系统已停用'])('shows business MCP status without release actions (problem: %s)', async (problem) => {
    const wrapper = await render({ kind: 'system', skill_id: null, system_key: 'erp', problem })
    expect(wrapper.text()).toContain(i18n.global.t('assistant.extensions.systemAccess'))
    expect(wrapper.get('article').text()).toContain(i18n.global.t(problem ? 'assistant.extensions.unavailable' : 'assistant.extensions.automatic'))
    if (problem) expect(wrapper.text()).toContain(problem)
    expect(wrapper.find('article button').exists()).toBe(false)
    wrapper.unmount()
  })

  it('shows SSO skills as automatic without release actions', async () => {
    const wrapper = await render({ kind: 'system', skill_id: 'inventory', system_key: null })
    expect(wrapper.get('article').text()).toContain(i18n.global.t('assistant.extensions.automatic'))
    expect(wrapper.find('article button').exists()).toBe(false)
    wrapper.unmount()
  })

  it('requires explicit access for pooled MCPs and explains when the upstream tool requires write access', async () => {
    const tools = [{ name: '区域:查询', access: 'read' }, { name: 'update-order', access: 'write' }]
    const reviewed = [
      { ...tools[0], readOnlyHint: true, destructiveHint: false, inputSchema: { properties: { regions: { type: 'array' } } } },
      { ...tools[1], readOnlyHint: true, destructiveHint: null },
    ]
    vi.mocked(http.post).mockResolvedValue(response({ ...preview, files: [], tools: reviewed, background: true }))
    const wrapper = await render({ kind: 'pool', name: 'Figma' })
    await click(wrapper, 'select')
    expect(wrapper.text()).toContain('上游声明会修改数据的工具只能发布为写')
    await wrapper.get('input[type="text"]').setValue(tools[0].name)
    await click(wrapper, 'prepare')
    expect(http.post).not.toHaveBeenCalled()
    expect(ElMessage.error).toHaveBeenCalledWith(i18n.global.t('assistant.extensions.chooseAccess', tools[0]))
    await wrapper.get('input[value="read"]').setValue(true)
    await click(wrapper, 'add')
    await wrapper.findAll('input[type="text"]')[1].setValue(tools[1].name)
    await wrapper.findAll('input[value="write"]')[1].setValue(true)
    await wrapper.get('input[type="checkbox"]').setValue(true)
    await click(wrapper, 'prepare')
    expect(http.post).toHaveBeenCalledWith(path + '/prepare', {
      skill_id: 'skill', system_key: null, revision: 4, tools, background: true,
    }, expect.any(Object))
    const rows = wrapper.findAll('article')
    expect(rows).toHaveLength(2)
    expect(rows[0].text()).toContain('readOnlyHint · true')
    expect(rows[0].text()).toContain('destructiveHint · false')
    expect(rows[0].text()).toContain('regions')
    expect(rows[1].text()).toContain('destructiveHint · —')
    for (const [index, tool] of tools.entries()) {
      expect(rows[index].text()).toContain(tool.name)
      expect(rows[index].text()).toContain(i18n.global.t('assistant.extensions.' + tool.access))
    }
    expect(rows[0].text()).not.toContain(i18n.global.t('assistant.extensions.conflict'))
    expect(rows[1].text()).toContain(i18n.global.t('assistant.extensions.conflict'))
    expect(wrapper.text()).toContain('上游声明会修改数据的工具只能发布为写')
    expect(wrapper.text()).toContain(i18n.global.t('assistant.extensions.background'))
    expect(wrapper.text()).toContain('Tower')
    await click(wrapper, 'back')
    expect(wrapper.find('[data-test="publish"]').exists()).toBe(false)
    expect(wrapper.get<HTMLInputElement>('input[type="text"]').element.value).toBe(tools[0].name)
    expect(http.put).not.toHaveBeenCalled()
    await click(wrapper, 'prepare')
    await click(wrapper, 'publish')
    expect(http.put).toHaveBeenCalledWith(path + '/candidate', { digest: preview.digest })
    wrapper.unmount()
  })

  it('prepares only name and access from previously reviewed tools', async () => {
    const tool = { name: 'x'.repeat(128), access: 'write' as const }
    const release = { ...preview, valid: true, tools: [{ ...tool, schema_digest: preview.digest, inputSchema: {}, readOnlyHint: null }] }
    const wrapper = await render({ kind: 'pool', release })
    expect(wrapper.text()).toContain(tool.name)
    await click(wrapper, 'select')
    await click(wrapper, 'prepare')
    expect(http.post).toHaveBeenCalledWith(path + '/prepare', {
      skill_id: 'skill', system_key: null, revision: 4, tools: [tool], background: false,
    }, expect.any(Object))
    wrapper.unmount()
  })

  it('rejects invalid or duplicate names and clears access when a tool is renamed', async () => {
    const wrapper = await render({ kind: 'pool' })
    await click(wrapper, 'select')
    for (const name of ['', 'two words', 'a\u007fb', 'x'.repeat(129)]) {
      await wrapper.get('input[type="text"]').setValue(name)
      await wrapper.get('input[value="write"]').setValue(true)
      await click(wrapper, 'prepare')
      expect(http.post).not.toHaveBeenCalled()
    }
    await wrapper.get('input[type="text"]').setValue('save')
    await click(wrapper, 'prepare')
    expect(http.post).not.toHaveBeenCalled()
    await wrapper.get('input[value="write"]').setValue(true)
    await click(wrapper, 'add')
    await wrapper.findAll('input[type="text"]')[1].setValue('save')
    await wrapper.findAll('input[value="read"]')[1].setValue(true)
    await click(wrapper, 'prepare')
    expect(http.post).not.toHaveBeenCalled()
    await click(wrapper, 'remove')
    await click(wrapper, 'prepare')
    expect(http.post).toHaveBeenCalledWith(path + '/prepare', expect.objectContaining({ tools: [{ name: 'save', access: 'read' }] }), expect.any(Object))
    wrapper.unmount()
  })

  it('allows revoking an invalid release after confirmation even if the target is blocked', async () => {
    vi.spyOn(ElMessageBox, 'confirm').mockRejectedValueOnce('cancel').mockResolvedValue('confirm' as never)
    const wrapper = await render({ problem: 'unavailable', release: { ...preview, id: 'old', valid: false } })
    expect(wrapper.text()).toContain('unavailable')
    expect(wrapper.text()).toContain(i18n.global.t('assistant.extensions.invalid'))
    expect(wrapper.get('[data-test="select"]').attributes('disabled')).toBeDefined()
    await click(wrapper, 'revoke')
    expect(http.delete).not.toHaveBeenCalled()
    await click(wrapper, 'revoke')
    expect(http.delete).toHaveBeenCalledWith(path + '/old')
    expect(http.get).toHaveBeenCalledTimes(2)
    wrapper.unmount()
  })
})
