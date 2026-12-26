import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import ElementPlus, { ElMessage } from 'element-plus'
import { createPinia, setActivePinia } from 'pinia'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

vi.mock('@/api/admin', () => ({ catalog: { list: vi.fn(), patch: vi.fn(), create: vi.fn(), remove: vi.fn(), replace: vi.fn() } }))

import { catalog } from '@/api/admin'
import { ApiError } from '@/api/client'
import type { CatalogOut } from '@/api/types'
import { i18n } from '@/i18n'
import { useAuthStore } from '@/stores/auth'
import CatalogPanel from '@/views/CatalogPanel.vue'

const OLD = 'codex/gpt-5.5'
const NEXT = 'codex/gpt-6'
const row = (over: Partial<CatalogOut>): CatalogOut => ({
  provider: 'codex', model: OLD, display_name: null, is_default: false, retired: false, supports_xhigh: false, supports_max: false, sort_order: 10, backend: 'codex', ...over,
})

describe('CatalogPanel editing', () => {
  /** 假后端里的目录：写操作改的是它，页面要重取一次才看得到连带的变化。 */
  let stored: CatalogOut[]
  let error: ReturnType<typeof vi.spyOn>
  const opened: VueWrapper[] = []

  async function open(role: 'platform_admin' | 'ai_committee' | 'member' = 'platform_admin') {
    useAuthStore().user = { id: 'me', login_name: 'a', display_name: 'A', role, locale: 'zh', email: null, avatar_url: null, source: 'sync', team_id: null }
    const wrapper = mount(CatalogPanel, { global: { plugins: [ElementPlus, i18n] }, attachTo: document.body })
    opened.push(wrapper)
    await flushPromises()
    return wrapper
  }
  const cell = (wrapper: VueWrapper, name: string) => wrapper.get(`[data-test="${name}"]`)
  const isOn = (wrapper: VueWrapper, name: string) => cell(wrapper, name).classes().includes('is-checked')
  async function click(wrapper: VueWrapper, name: string) {
    await cell(wrapper, name).trigger('click')
    await flushPromises()
  }
  const item = (wrapper: VueWrapper, label: string) =>
    wrapper.findAll('.el-dialog .el-form-item').find((i) => i.get('.el-form-item__label').text() === label)!

  beforeEach(() => {
    vi.clearAllMocks()
    setActivePinia(createPinia())
    stored = [row({ is_default: true, sort_order: 20 }), row({ model: NEXT })]
    vi.mocked(catalog.list).mockImplementation(async () => stored.map((r) => ({ ...r })))
    vi.mocked(catalog.patch).mockImplementation(async (_provider, model, body) => {
      const target = stored.find((r) => r.model === model)!
      Object.assign(target, body)
      if (body.is_default) stored.forEach((r) => { r.is_default = r === target })
      if (body.retired && target.is_default) stored.forEach((r) => { r.is_default = r !== target })
      return { ...target }
    })
    vi.mocked(catalog.create).mockImplementation(async (body) => { const created = row(body); stored.push(created); return { ...created } })
    error = vi.spyOn(ElMessage, 'error').mockReturnValue({ close: () => {} })
  })
  afterEach(() => {
    opened.splice(0).forEach((wrapper) => wrapper.unmount())
    vi.restoreAllMocks()
    document.body.innerHTML = ''
  })

  it('hands the default over to the chosen model', async () => {
    const wrapper = await open()
    expect([isOn(wrapper, `default-${OLD}`), isOn(wrapper, `default-${NEXT}`)]).toEqual([true, false])
    await cell(wrapper, `default-${NEXT}`).get('input').setValue()
    await flushPromises()
    expect(vi.mocked(catalog.patch).mock.calls).toEqual([['codex', NEXT, { is_default: true }]])
    // 原来那条的默认由后端摘掉：整表重取后页面上也只剩一个默认。
    expect([isOn(wrapper, `default-${OLD}`), isOn(wrapper, `default-${NEXT}`)]).toEqual([false, true])
  })

  it('shows the default the server picked after the old one was retired', async () => {
    const wrapper = await open()
    await click(wrapper, `retired-${OLD}`)
    expect(vi.mocked(catalog.patch).mock.calls).toEqual([['codex', OLD, { retired: true }]])
    expect([isOn(wrapper, `default-${OLD}`), isOn(wrapper, `default-${NEXT}`)]).toEqual([false, true])
  })

  it('does not offer a retired model as the default', async () => {
    stored[1].retired = true
    const wrapper = await open()
    expect(cell(wrapper, `default-${NEXT}`).classes()).toContain('is-disabled')
    expect(cell(wrapper, `default-${OLD}`).classes()).not.toContain('is-disabled')
  })

  it('saves the xhigh switch and the sort order', async () => {
    const wrapper = await open()
    await click(wrapper, `xhigh-${NEXT}`)
    expect(vi.mocked(catalog.patch).mock.calls).toEqual([['codex', NEXT, { supports_xhigh: true }]])
    expect(isOn(wrapper, `xhigh-${NEXT}`)).toBe(true)
    vi.mocked(catalog.patch).mockClear()
    const input = cell(wrapper, `sort-${NEXT}`).get('input')
    await input.setValue('30')
    await input.trigger('change')
    await flushPromises()
    expect(vi.mocked(catalog.patch).mock.calls).toEqual([['codex', NEXT, { sort_order: 30 }]])
    expect((input.element as HTMLInputElement).value).toBe('30')
  })

  it('explains a rejected change and shows what is really stored', async () => {
    const wrapper = await open()
    // 别人刚把另一个模型设成了默认；这次改动被拒后，页面要回到库里的样子。
    stored.forEach((r) => { r.is_default = r.model === NEXT })
    vi.mocked(catalog.patch).mockRejectedValueOnce(new ApiError(422, 422, '已退役的模型不能设为默认'))
    await click(wrapper, `max-${OLD}`)
    expect(error).toHaveBeenCalledWith('已退役的模型不能设为默认')
    expect(isOn(wrapper, `max-${OLD}`)).toBe(false)
    expect([isOn(wrapper, `default-${OLD}`), isOn(wrapper, `default-${NEXT}`)]).toEqual([false, true])
  })

  describe('adding a model', () => {
    async function fill(wrapper: VueWrapper) {
      await item(wrapper, '模型提供方').get('input').setValue('codex')
      await item(wrapper, '模型').get('input').setValue('codex/gpt-7')
      await item(wrapper, '显示名').get('input').setValue('GPT 7')
      await item(wrapper, '默认').get('.el-switch').trigger('click')
      await item(wrapper, 'xhigh').get('.el-switch').trigger('click')
      await item(wrapper, 'max').get('.el-switch').trigger('click')
      const order = item(wrapper, '排序').get('input')
      await order.setValue('40')
      await order.trigger('change')
    }

    it('sends what was filled in, closes the form and lists the new model', async () => {
      const wrapper = await open()
      await click(wrapper, 'create-model')
      await fill(wrapper)
      await click(wrapper, 'save-model')
      expect(vi.mocked(catalog.create).mock.calls).toEqual([[{
        provider: 'codex', model: 'codex/gpt-7', display_name: 'GPT 7', is_default: true, retired: false, supports_xhigh: true, supports_max: true, sort_order: 40, work_tier: null,
      }]])
      expect(wrapper.findAll('.provider-group .el-table__row').map((r) => r.get('td').text())).toContain('codex/gpt-7')
      expect(cell(wrapper, 'save-model').isVisible()).toBe(false)
      // 再点新增是一张空表单，不带上一条的内容。
      await click(wrapper, 'create-model')
      expect((item(wrapper, '模型').get('input').element as HTMLInputElement).value).toBe('')
      expect(item(wrapper, '默认').get('.el-switch').classes()).not.toContain('is-checked')
    })

    it.each(['模型提供方', '模型'])('sends nothing when only "%s" is filled in', async (label) => {
      const wrapper = await open()
      await click(wrapper, 'create-model')
      await item(wrapper, label).get('input').setValue('codex')
      await click(wrapper, 'save-model')
      expect(error).toHaveBeenCalledTimes(1)
      expect(catalog.create).not.toHaveBeenCalled()
    })

    it('keeps the form open with its content when the server refuses', async () => {
      vi.mocked(catalog.create).mockRejectedValueOnce(new ApiError(409, 409, '模型已存在'))
      const wrapper = await open()
      await click(wrapper, 'create-model')
      await fill(wrapper)
      await click(wrapper, 'save-model')
      expect(error).toHaveBeenCalledWith('模型已存在')
      expect(cell(wrapper, 'save-model').isVisible()).toBe(true)
      expect((item(wrapper, '模型').get('input').element as HTMLInputElement).value).toBe('codex/gpt-7')
      await item(wrapper, '模型').get('input').setValue('codex/gpt-8')
      await click(wrapper, 'save-model')
      expect(catalog.create).toHaveBeenLastCalledWith(expect.objectContaining({ model: 'codex/gpt-8' }))
      expect(stored.map((r) => r.model)).toContain('codex/gpt-8')
    })
  })

  it('lets the AI committee manage the catalog', async () => {
    const wrapper = await open('ai_committee')
    expect(cell(wrapper, 'create-model').isVisible()).toBe(true)
    expect(cell(wrapper, `default-${NEXT}`).classes()).not.toContain('is-disabled')
  })

  it('is read-only for people who cannot manage the catalog', async () => {
    const wrapper = await open('member')
    expect(wrapper.text()).toContain(OLD)
    for (const name of ['create-model', `replace-model-${NEXT}`, `delete-model-${NEXT}`]) {
      expect(wrapper.find(`[data-test="${name}"]`).exists(), name).toBe(false)
    }
    for (const name of ['default', 'retired', 'xhigh', 'max', 'sort']) {
      expect(cell(wrapper, `${name}-${NEXT}`).classes(), name).toContain('is-disabled')
    }
  })

  describe('replacing a model everywhere', () => {
    const apply = (wrapper: VueWrapper) => cell(wrapper, 'replace-apply').element as HTMLButtonElement
    const edits: [string, (wrapper: VueWrapper) => Promise<unknown>, object][] = [
      ['new model', (w) => item(w, '新模型').get('input').setValue('codex/gpt-8'), { new: 'codex/gpt-8' }],
      ['old models', async (w) => {
        const select = item(w, '被替换的模型').findComponent({ name: 'ElSelect' })
        select.vm.$emit('update:modelValue', [OLD, NEXT])
        select.vm.$emit('change', [OLD, NEXT])
      }, { old: [OLD, NEXT] }],
      ['display name', (w) => item(w, '显示名').get('input').setValue('GPT 7'), { display_name: 'GPT 7' }],
      ['make default', (w) => item(w, '设为默认').get('.el-switch').trigger('click'), { make_default: true }],
      ['xhigh', (w) => item(w, 'xhigh').get('.el-switch').trigger('click'), { supports_xhigh: true }],
      ['max', (w) => item(w, 'max').get('.el-switch').trigger('click'), { supports_max: true }],
    ]

    // 看过 A 的方案后关掉、改去替换 B：B 还没预览，不能直接执行。
    it('starts over when the dialog is opened for another model', async () => {
      vi.mocked(catalog.replace).mockImplementation(async (body) => ({
        provider: 'codex', new: body.new, old: body.old, created: true, default_before: OLD, default_after: OLD, bots: [], relays: [],
      }))
      const wrapper = await open()
      await click(wrapper, `replace-model-${OLD}`)
      await item(wrapper, '新模型').get('input').setValue('codex/gpt-7')
      await click(wrapper, 'replace-preview')
      expect(apply(wrapper).disabled).toBe(false)
      await click(wrapper, `replace-model-${NEXT}`)
      expect(wrapper.find('[data-test="replace-plan"]').exists()).toBe(false)
      expect(apply(wrapper).disabled).toBe(true)
      expect((item(wrapper, '新模型').get('input').element as HTMLInputElement).value).toBe('')
    })

    // 执行按钮只对看过的方案生效：预览之后再改任何一项，都要重新预览。
    it.each(edits)('drops the previewed plan when "%s" is edited afterwards', async (_name, edit, changed) => {
      vi.mocked(catalog.replace).mockImplementation(async (body) => ({
        provider: 'codex', new: body.new, old: body.old, created: true, default_before: OLD, default_after: OLD,
        bots: [{ id: 'b1', name: `${body.new} 的影响名单`, model: OLD, effort_level: null, new_effort_level: null }], relays: [],
      }))
      const wrapper = await open()
      await click(wrapper, `replace-model-${OLD}`)
      await item(wrapper, '新模型').get('input').setValue('codex/gpt-7')
      await click(wrapper, 'replace-preview')
      expect(cell(wrapper, 'replace-plan').text()).toContain('codex/gpt-7 的影响名单')
      expect(apply(wrapper).disabled).toBe(false)
      await edit(wrapper)
      await flushPromises()
      expect(wrapper.find('[data-test="replace-plan"]').exists()).toBe(false)
      expect(apply(wrapper).disabled).toBe(true)
      await click(wrapper, 'replace-apply')
      expect(vi.mocked(catalog.replace).mock.calls.map(([body]) => body.dry_run)).toEqual([true])
      await click(wrapper, 'replace-preview')
      expect(apply(wrapper).disabled).toBe(false)
      await click(wrapper, 'replace-apply')
      expect(catalog.replace).toHaveBeenLastCalledWith(expect.objectContaining({ ...changed, dry_run: false }))
    })
  })
})
