import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus, { ElMessage, ElMessageBox } from 'element-plus'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { http } from '@/api/client'
import { assistantsAdmin, type ExtensionTarget } from '@/api/assistantsAdmin'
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
  it('sends only an irreversible opt-in to the assistant mode endpoint', async () => {
    await assistantsAdmin.enableManaged('b1')
    expect(http.put).toHaveBeenCalledWith('/api/admin/assistants/b1/managed-extensions', { enabled: true })
  })

  it('publishes only the reviewed Git digest and defaults to attended use', async () => {
    const wrapper = await render()
    await click(wrapper, 'select')
    expect(wrapper.find('textarea').exists()).toBe(false)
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

  it('previews exact read tools and parameters for a registered system with explicit background opt-in', async () => {
    const tools = [{ name: 'get_item', fields: ['id', 'locale'] }, { name: 'list-items', fields: [] }]
    vi.mocked(http.post).mockResolvedValue(response({ ...preview, files: [], tools, background: true }))
    const wrapper = await render({ kind: 'system', skill_id: null, system_key: 'erp' })
    await click(wrapper, 'select')
    await wrapper.get('textarea').setValue(' get_item  id locale \n\nlist-items ')
    await wrapper.get('input[type="checkbox"]').setValue(true)
    await click(wrapper, 'prepare')
    expect(http.post).toHaveBeenCalledWith(path + '/prepare', {
      skill_id: null, system_key: 'erp', revision: 4, tools, background: true,
    }, expect.any(Object))
    expect(wrapper.text()).toContain('get_item id locale')
    expect(wrapper.text()).toContain(i18n.global.t('assistant.extensions.background'))
    expect(wrapper.find('textarea').exists()).toBe(false)
    await click(wrapper, 'back')
    expect(wrapper.find('[data-test="publish"]').exists()).toBe(false)
    expect(wrapper.get('textarea').element.value).toContain('get_item')
    expect(http.put).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('rejects empty, unsafe, duplicate and oversized pooled tool lists before preparing', async () => {
    const wrapper = await render({ kind: 'pool' })
    await click(wrapper, 'select')
    for (const value of ['', 'delete_item id', 'get_*', 'get_item params.id', 'list_all\nlist_all', Array.from({ length: 33 }, (_, i) => 'get_' + i).join('\n')]) {
      await wrapper.get('textarea').setValue(value)
      await click(wrapper, 'prepare')
      expect(http.post).not.toHaveBeenCalled()
    }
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
