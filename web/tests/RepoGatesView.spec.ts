import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { createPinia, setActivePinia } from 'pinia'
import { beforeEach, describe, expect, it, vi } from 'vitest'

// vi.mock 的工厂会被提升到文件顶部，fixture 跟着 vi.hoisted 一起提上去（同 AnnouncementsView.spec）。
const { ROW } = vi.hoisted(() => ({
  ROW: {
    repo: 'example-org/web-app', kind: 'external', note: '主站',
    approvers: [{ id: 'u2', name: '乙', active: true }, { id: 'u1', name: '甲', active: false }],
    releases: [
      { env: 'sand', workflow: 'promote.yml', inputs: { tag: '{tag}' } },
      { env: 'prod', workflow: 'promote.yml', inputs: { tag: '{tag}', 'to-prod': 'true' }, migrate_inputs: { 'run-migrations': 'true' } },
    ],
    watch_live: true, by_hand: false, updated_by: 'me', updated_at: '2026-12-09T00:00:00Z',
  },
}))

vi.mock('@/api/admin', () => ({
  repoGates: {
    list: vi.fn().mockResolvedValue([ROW]),
    save: vi.fn().mockResolvedValue(ROW),
    remove: vi.fn().mockResolvedValue(null),
  },
  users: { list: vi.fn().mockResolvedValue({ items: [], total: 0, page: 1, per_page: 20 }) },
}))

import { repoGates } from '@/api/admin'
import type { RepoGateOut } from '@/api/types'
import { i18n } from '@/i18n'
import RepoGatesView from '@/views/RepoGatesView.vue'

type ReleaseRow = { env: string; workflow: string; inputs: string; migrate?: string }
type Form = { repo: string; kind: string; approvers: string[]; note: string; releases: ReleaseRow[] }

/** 弹窗 teleport 到 body；点最新挂上去的那一个保存按钮。 */
async function clickSave() {
  const buttons = document.querySelectorAll<HTMLButtonElement>('[data-test="save-repo-gate"]')
  buttons[buttons.length - 1]!.click()
  await flushPromises()
}

describe('RepoGatesView', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    vi.mocked(repoGates.save).mockClear()
  })

  it('lists gates with kind and approvers in stored order', async () => {
    const wrapper = mount(RepoGatesView, { global: { plugins: [ElementPlus, i18n] } })
    await flushPromises()
    expect(wrapper.text()).toContain(i18n.global.t('repoGates.intro'))
    expect(wrapper.get('[data-test="row-example-org/web-app"]').text()).toBe('example-org/web-app')
    const text = wrapper.text()
    expect(text).toContain(i18n.global.t('repoGates.kinds.external'))
    expect(text.indexOf('1. 乙')).toBeGreaterThanOrEqual(0)
    expect(text.indexOf('2. 甲')).toBeGreaterThan(text.indexOf('1. 乙'))
    expect(text).toContain(i18n.global.t('repoGates.inactive'))
    expect(text).toContain('sand → prod')
    expect(wrapper.get('[data-test="watch-live-example-org/web-app"]').text()).toBe(i18n.global.t('repoGates.watchLive'))
    // 带表结构改动时才加上的输入也列出来；没登记的环境不写。
    expect(text).toContain('prod 执行表结构改动：run-migrations=true')
    expect(text).not.toContain('sand 执行表结构改动')
    wrapper.unmount()
  })

  it('registers a repository with approvers in the chosen order', async () => {
    const wrapper = mount(RepoGatesView, { global: { plugins: [ElementPlus, i18n] }, attachTo: document.body })
    await flushPromises()
    await wrapper.get('[data-test="create-repo-gate"]').trigger('click')
    await flushPromises()
    const vm = wrapper.vm as unknown as { form: Form }
    Object.assign(vm.form, { repo: ' example-org/admin-console ', kind: 'internal', approvers: ['u3', 'u1'], note: '后台' })
    await flushPromises()
    await clickSave()
    expect(repoGates.save).toHaveBeenCalledWith('example-org/admin-console', { kind: 'internal', approvers: ['u3', 'u1'], note: '后台', releases: [], watch_live: false, by_hand: false })
    wrapper.unmount()
  })

  it('registers release steps and refuses incomplete ones', async () => {
    const wrapper = mount(RepoGatesView, { global: { plugins: [ElementPlus, i18n] }, attachTo: document.body })
    await flushPromises()
    await wrapper.get('[data-test="create-repo-gate"]').trigger('click')
    await flushPromises()
    const vm = wrapper.vm as unknown as { form: Form }
    Object.assign(vm.form, { repo: 'example-org/web-app', approvers: ['u1'] })
    const adds = document.querySelectorAll<HTMLButtonElement>('[data-test="add-release"]')
    adds[adds.length - 1]!.click()
    await flushPromises()
    Object.assign(vm.form.releases[0]!, { env: 'sand', workflow: 'promote' })
    await flushPromises()
    await clickSave()
    expect(repoGates.save).not.toHaveBeenCalled()
    Object.assign(vm.form.releases[0]!, { workflow: ' promote.yml ', inputs: 'tag={tag}, dry-run=false', migrate: 'migrate' })
    await flushPromises()
    await clickSave()
    expect(repoGates.save).not.toHaveBeenCalled()
    vm.form.releases[0]!.migrate = 'migrate=true'
    await flushPromises()
    await clickSave()
    expect(repoGates.save).toHaveBeenCalledWith('example-org/web-app', {
      kind: 'external', approvers: ['u1'], note: '', watch_live: false, by_hand: false,
      releases: [{ env: 'sand', workflow: 'promote.yml', inputs: { tag: '{tag}', 'dry-run': 'false' }, migrate_inputs: { migrate: 'true' } }],
    })
    wrapper.unmount()
  })

  it('retests a single-environment repository unless it is switched off', async () => {
    vi.mocked(repoGates.list).mockResolvedValue([
      { ...ROW, kind: 'external', releases: [{ env: 'prod', workflow: 'prod.yml', inputs: {}, verify: false }] },
    ])
    const wrapper = mount(RepoGatesView, { global: { plugins: [ElementPlus, i18n] }, attachTo: document.body })
    await flushPromises()
    expect(wrapper.text()).toContain('合并后不复测，直接上线')
    await wrapper.get('[data-test="edit-example-org/web-app"]').trigger('click')
    await flushPromises()
    const vm = wrapper.vm as unknown as { form: Form & { verify: boolean } }
    // 关掉的打开来还是关着，原样存回去；打开就不写。
    expect(vm.form.verify).toBe(false)
    await clickSave()
    expect(vi.mocked(repoGates.save).mock.calls[0]![1].releases).toEqual([{ env: 'prod', workflow: 'prod.yml', inputs: {}, verify: false }])
    await wrapper.get('[data-test="edit-example-org/web-app"]').trigger('click')
    vm.form.verify = true
    await flushPromises()
    await clickSave()
    expect(vi.mocked(repoGates.save).mock.calls[1]![1].releases).toEqual([{ env: 'prod', workflow: 'prod.yml', inputs: {} }])
    vi.mocked(repoGates.list).mockResolvedValue([ROW as RepoGateOut])
    wrapper.unmount()
  })

  it('shows the version placeholder literally in every language', () => {
    for (const locale of ['zh', 'en', 'ja'] as const) {
      expect(i18n.global.t('repoGates.releasesHint', {}, { locale })).toContain('tag={tag},dry-run=false')
      expect(i18n.global.t('repoGates.releaseInputs', {}, { locale })).toContain('tag={tag}')
    }
  })

  it('refuses to save without an approver', async () => {
    const wrapper = mount(RepoGatesView, { global: { plugins: [ElementPlus, i18n] }, attachTo: document.body })
    await flushPromises()
    await wrapper.get('[data-test="create-repo-gate"]').trigger('click')
    await flushPromises()
    const vm = wrapper.vm as unknown as { form: Form }
    vm.form.repo = 'example-org/web-app'
    await flushPromises()
    await clickSave()
    expect(repoGates.save).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('edits an existing gate keeping its repository and order', async () => {
    const wrapper = mount(RepoGatesView, { global: { plugins: [ElementPlus, i18n] }, attachTo: document.body })
    await flushPromises()
    await wrapper.get('[data-test="edit-example-org/web-app"]').trigger('click')
    await flushPromises()
    const vm = wrapper.vm as unknown as { form: Form }
    expect(vm.form.approvers).toEqual(['u2', 'u1'])
    vm.form.kind = 'internal'
    await flushPromises()
    await clickSave()
    expect(repoGates.save).toHaveBeenCalledWith('example-org/web-app', { kind: 'internal', approvers: ['u2', 'u1'], note: '主站', releases: ROW.releases, watch_live: true, by_hand: false })
    wrapper.unmount()
  })

  it('drops release steps typed before switching to the default entry', async () => {
    const wrapper = mount(RepoGatesView, { global: { plugins: [ElementPlus, i18n] }, attachTo: document.body })
    await flushPromises()
    await wrapper.get('[data-test="create-repo-gate"]').trigger('click')
    await flushPromises()
    const vm = wrapper.vm as unknown as { form: Form }
    Object.assign(vm.form, { repo: 'example-org/web-app', approvers: ['u1'], releases: [{ env: 'test', workflow: 'test.yml', inputs: '', migrate: '' }] })
    await flushPromises()
    vm.form.repo = '*'
    await flushPromises()
    await clickSave()
    expect(repoGates.save).toHaveBeenCalledWith('*', expect.objectContaining({ releases: [] }))
    wrapper.unmount()
  })
})
