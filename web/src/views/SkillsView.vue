<script setup lang="ts">
import { errorMessage } from '@/utils/errors'
import LoadState from '@/components/LoadState.vue'
import TruncatedText from '@/components/TruncatedText.vue'
import SkillEditorDialog from '@/components/skills/SkillEditorDialog.vue'
import SkillLocalInstallDialog from '@/components/skills/SkillLocalInstallDialog.vue'
import SkillMcpPoolDialog from '@/components/skills/SkillMcpPoolDialog.vue'
import SkillPresetDialog from '@/components/skills/SkillPresetDialog.vue'
import SkillSourceDialog from '@/components/skills/SkillSourceDialog.vue'
import { useListQuery } from '@/composables/useListQuery'
import { computed, onMounted, ref } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { useI18n } from 'vue-i18n'
import { skills, allSkills, type Skill, type Source, type Preset } from '@/api/skills'
import { useAuthStore } from '@/stores/auth'
const { t } = useI18n()
const auth = useAuthStore()
const manager = computed(() => ['ai_committee', 'platform_admin'].includes(auth.user?.role ?? ''))
const platformAdmin = computed(() => auth.user?.role === 'platform_admin')
const rows = ref<Skill[]>([]), sources = ref<Source[]>([]), presets = ref<Preset[]>([])
const query = ref('')
const activeTab = ref('catalog'), sourceFilter = ref(''), syncing = ref(''), syncResult = ref('')
const skillDialog = ref<InstanceType<typeof SkillEditorDialog>>()
const sourceDialog = ref<InstanceType<typeof SkillSourceDialog>>()
const presetDialog = ref<InstanceType<typeof SkillPresetDialog>>()
const localDialog = ref<InstanceType<typeof SkillLocalInstallDialog>>()
const poolDialog = ref<InstanceType<typeof SkillMcpPoolDialog>>()
const filtered = computed(() => rows.value.filter(row => (!sourceFilter.value || row.source_id === sourceFilter.value) && `${row.name} ${row.description}`.toLowerCase().includes(query.value.toLowerCase())))
const sourceName = (id: string) => sources.value.find(source => source.id === id)?.label ?? '—'
const sourceCount = (id: string) => rows.value.filter(row => row.source_id === id).length
function showSource(row: Source) { sourceFilter.value = row.id; query.value = ''; activeTab.value = 'catalog'; persist() }
async function syncSource(row: Source) {
  syncing.value = row.id; syncResult.value = ''
  try {
    const result = await skills.sourceSync(row)
    syncResult.value = t('skillEditor.syncResult', result) + (result.skipped ? ` ${t('skillEditor.syncSkipped', result)}` : '')
    await load(); showSource(row)
  } catch (e) { fail(e) } finally { syncing.value = '' }
}
const fail = (e: unknown) => ElMessage.error(errorMessage(e))
const listLoading = ref(false), listError = ref('')
const { persist } = useListQuery({ keyword: query })
async function load() { listLoading.value = true; listError.value = ''; try { const [a, b] = await Promise.all([allSkills(), skills.sources()]); rows.value = a; sources.value = b; if (manager.value) presets.value = await skills.presets() } catch (e) { listError.value = errorMessage(e); fail(e) } finally { listLoading.value = false } }
/** 新建技能时预选来源：正在按来源筛选就用它，只有一个来源时直接选中。 */
function edit(row: Skill | null) { skillDialog.value?.open(row, sourceFilter.value || (sources.value.length === 1 ? sources.value[0]!.id : '')) }
function editSource(row: Source | null) { sourceDialog.value?.open(row) }
function editPreset(row: Preset | null) { presetDialog.value?.open(row) }
/** 列表里直接切换启用状态；失败（多为别人刚改过、修订号过期）时整表重取。 */
const toggling = ref('')
async function setEnabled(row: Skill, value: boolean | string | number) {
  toggling.value = row.id
  try {
    Object.assign(row, await skills.setEnabled(row, Boolean(value)))
    ElMessage.success(t('common.saved'))
  } catch (e) { fail(e); await load() } finally { toggling.value = '' }
}
/** 全局技能：勾选后所有普通员工自动安装；取消时选卸载还是保留随全局装上的副本。 */
const globalizing = ref('')
async function setGlobal(row: Skill, value: boolean | string | number) {
  const on = Boolean(value)
  let keep = false
  try {
    if (on) await ElMessageBox.confirm(t('skillEditor.globalOnConfirm', { name: row.name }), t('skillEditor.globalSkill'), { type: 'warning' })
    else {
      await ElMessageBox.confirm(t('skillEditor.globalOffConfirm', { name: row.name }), t('skillEditor.globalSkill'), {
        type: 'warning', distinguishCancelAndClose: true,
        confirmButtonText: t('skillEditor.globalOffUninstall'), cancelButtonText: t('skillEditor.globalOffKeep'),
      }).catch((action: string) => { if (action === 'cancel') keep = true; else throw action })
    }
  } catch { return }
  globalizing.value = row.id
  try {
    const data = await skills.setGlobal(row, { is_global: on, keep_installed: keep })
    row.is_global = data.is_global
    if (on) {
      const queued = data.queued ?? [], skipped = data.skipped ?? []
      if (queued.length) ElMessage.success(t('skillEditor.globalQueued', { count: queued.length }))
      else if (!skipped.length) ElMessage.success(t('skillEditor.globalNone'))
      if (skipped.length) {
        const detail = skipped.map(item => `${item.bot_name ?? item.bot_id}（${item.reason}）`).join('；')
        ElMessage({ type: 'warning', message: t('skillEditor.upgradeSkipped', { count: skipped.length, detail }), duration: 0, showClose: true })
      }
    } else ElMessage.success(keep ? t('skillEditor.globalKept') : t('skillEditor.globalUninstalled', { count: data.uninstalled?.length ?? 0 }))
  } catch (e) { fail(e); await load() } finally { globalizing.value = '' }
}
/** 删除只留墓碑，来源同步不会再导入；仍有 AI 员工在用或待审时后端拒绝并列出员工。 */
const deleting = ref('')
async function remove(row: Skill) {
  try { await ElMessageBox.confirm(t('skillEditor.deleteConfirm', { name: row.name }), t('common.delete'), { type: 'warning' }) } catch { return }
  deleting.value = row.id
  try { await skills.remove(row); ElMessage.success(t('skillEditor.deleted')); await load() } catch (e) { fail(e); await load() } finally { deleting.value = '' }
}
/** 为已安装该技能的员工排队重装并刷新环境变量；不满足条件的员工由后端跳过并给出原因。 */
const upgrading = ref('')
async function upgrade(row: Skill) {
  try { await ElMessageBox.confirm(t('skillEditor.upgradeConfirm', { name: row.name }), t('skillEditor.upgrade'), { type: 'warning' }) } catch { return }
  upgrading.value = row.id
  try {
    const { queued, skipped } = await skills.upgrade(row)
    if (!queued.length && !skipped.length) { ElMessage.info(t('skillEditor.upgradeNone')); return }
    if (queued.length) ElMessage.success(t('skillEditor.upgradeQueued', { count: queued.length }))
    if (skipped.length) {
      const detail = skipped.map(item => `${item.bot_name ?? item.bot_id}（${item.reason}）`).join('；')
      ElMessage({ type: 'warning', message: t('skillEditor.upgradeSkipped', { count: skipped.length, detail }), duration: 0, showClose: true })
    }
  } catch (e) { fail(e) } finally { upgrading.value = '' }
}
onMounted(load)
</script>
<template>
  <section class="skills-page">
    <header class="cm-page-header">
      <h2>{{ t('menu.skills') }}</h2>
      <p class="cm-page-intro">
        {{ t('skillEditor.intro') }}
      </p>
    </header>
    <LoadState
      :loading="listLoading"
      :error="listError"
      @retry="load"
    />
    <el-alert
      v-if="syncResult"
      :title="syncResult"
      type="success"
      show-icon
      @close="syncResult = ''"
    />
    <el-tabs v-model="activeTab">
      <el-tab-pane
        name="catalog"
        :label="t('skill.catalog')"
      >
        <div class="catalog-toolbar">
          <div class="catalog-filters">
            <el-input
              v-model="query"
              :aria-label="t('common.search')"
              :placeholder="t('common.search')"
              clearable
              @change="persist"
            />
            <el-select
              v-model="sourceFilter"
              :aria-label="t('skill.sources')"
              :placeholder="t('skillEditor.allSources')"
              clearable
            >
              <el-option
                v-for="source in sources"
                :key="source.id"
                :label="source.label"
                :value="source.id"
              />
            </el-select>
          </div>
          <div class="row-actions">
            <el-button @click="load">
              {{ t('common.refresh') }}
            </el-button>
            <el-button
              v-if="manager"
              type="primary"
              :disabled="!sources.length"
              @click="edit(null)"
            >
              {{ t('skillEditor.newSkill') }}
            </el-button>
          </div>
        </div>
        <el-alert
          v-if="manager && !sources.length && !listLoading"
          type="info"
          :closable="false"
        >
          <p>{{ t('skillEditor.noSources') }}</p>
          <el-button @click="activeTab = 'sources'; editSource(null)">
            {{ t('skillEditor.newSource') }}
          </el-button>
        </el-alert>
        <el-table
          :data="filtered"
          :empty-text="t('skillEditor.emptyCatalog')"
        >
          <el-table-column
            prop="name"
            :label="t('common.name')"
            min-width="180"
          />
          <el-table-column
            prop="description"
            :label="t('common.description')"
            min-width="260"
          >
            <template #default="{ row }">
              <TruncatedText :text="row.description" />
            </template>
          </el-table-column>
          <el-table-column
            :label="t('skill.sources')"
            min-width="150"
          >
            <template #default="{ row }">
              {{ sourceName(row.source_id) }}
            </template>
          </el-table-column>
          <el-table-column
            prop="version"
            :label="t('skill.packageVersion')"
            min-width="115"
          />
          <el-table-column
            :label="t('skill.security')"
            min-width="120"
          >
            <template #default="{ row }">
              {{ t(`skill.${row.security_level}`) }}
            </template>
          </el-table-column>
          <el-table-column
            :label="t('common.status')"
            min-width="120"
          >
            <template #default="{ row }">
              <div
                v-if="manager"
                class="status-toggle"
              >
                <el-switch
                  :data-test="'enabled-' + row.name"
                  :model-value="row.enabled"
                  :loading="toggling === row.id"
                  :aria-label="`${row.name} ${t('common.status')}`"
                  @change="setEnabled(row, $event)"
                />
                <span :class="{ muted: !row.enabled }">{{ t(row.enabled ? 'common.enabled' : 'common.disabled') }}</span>
              </div>
              <el-tag
                v-else
                :type="row.enabled ? 'success' : 'info'"
                effect="plain"
              >
                {{ t(row.enabled ? 'common.enabled' : 'common.disabled') }}
              </el-tag>
            </template>
          </el-table-column>
          <el-table-column
            :label="t('skillEditor.globalSkill')"
            min-width="90"
          >
            <template #default="{ row }">
              <el-switch
                v-if="manager"
                :data-test="'global-' + row.name"
                :model-value="!!row.is_global"
                :loading="globalizing === row.id"
                :disabled="globalizing === row.id || !row.is_global && (!row.enabled || row.security_level === 'internal')"
                :aria-label="`${row.name} ${t('skillEditor.globalSkill')}`"
                @change="setGlobal(row, $event)"
              />
              <el-tag
                v-else-if="row.is_global"
                type="success"
                effect="plain"
              >
                {{ t('skillEditor.globalTag') }}
              </el-tag>
            </template>
          </el-table-column>
          <el-table-column
            :label="t('common.actions')"
            :width="manager ? 360 : 110"
            fixed="right"
          >
            <template #default="{ row }">
              <div class="row-actions">
                <el-button
                  v-if="row.install_type === 'git' && row.enabled || platformAdmin"
                  link
                  type="primary"
                  :data-test="'local-install-' + row.name"
                  @click="localDialog?.open(row)"
                >
                  {{ t('skillEditor.localInstall') }}
                </el-button>
                <template v-if="manager">
                  <el-button
                    link
                    type="primary"
                    @click="edit(row)"
                  >
                    {{ t('common.edit') }}
                  </el-button>
                  <el-button
                    v-if="row.install_type === 'mcp' && row.mcp_oauth"
                    link
                    type="primary"
                    :data-test="'mcp-pool-' + row.name"
                    @click="poolDialog?.open(row)"
                  >
                    {{ t('skillEditor.mcpPool') }}
                  </el-button>
                  <el-button
                    link
                    type="primary"
                    :data-test="'upgrade-' + row.name"
                    :loading="upgrading === row.id"
                    :disabled="!row.enabled || !!upgrading && upgrading !== row.id"
                    @click="upgrade(row)"
                  >
                    {{ t('skillEditor.upgrade') }}
                  </el-button>
                  <el-button
                    link
                    type="danger"
                    :data-test="'delete-' + row.name"
                    :loading="deleting === row.id"
                    :disabled="!!deleting && deleting !== row.id"
                    @click="remove(row)"
                  >
                    {{ t('common.delete') }}
                  </el-button>
                </template>
              </div>
            </template>
          </el-table-column>
        </el-table>
      </el-tab-pane>
      <el-tab-pane
        v-if="manager"
        name="sources"
        :label="t('skill.sources')"
      >
        <div class="section-toolbar">
          <div>
            <h3>{{ t('skillEditor.sourceTitle') }}</h3><p class="hint">
              {{ t('skillEditor.sourceHint') }}
            </p>
          </div>
          <el-button
            type="primary"
            @click="editSource(null)"
          >
            {{ t('skillEditor.newSource') }}
          </el-button>
        </div>
        <el-table :data="sources">
          <el-table-column
            :label="t('common.name')"
            min-width="150"
          >
            <template #default="{ row }">
              <strong>{{ row.label }}</strong><div class="hint">
                {{ row.key }}
              </div>
            </template>
          </el-table-column>
          <el-table-column
            prop="git_url"
            :label="t('skill.repository')"
            min-width="300"
          />
          <el-table-column
            :label="t('skillEditor.linkedSkills')"
            width="130"
          >
            <template #default="{ row }">
              <el-button
                link
                type="primary"
                @click="showSource(row)"
              >
                {{ t('skillEditor.skillCount', { count: sourceCount(row.id) }) }}
              </el-button>
            </template>
          </el-table-column>
          <el-table-column
            :label="t('common.actions')"
            min-width="265"
            fixed="right"
          >
            <template #default="{ row }">
              <div class="row-actions">
                <el-button
                  link
                  type="primary"
                  :loading="syncing === row.id"
                  :disabled="!row.git_url || !!syncing && syncing !== row.id"
                  @click="syncSource(row)"
                >
                  {{ t('skillEditor.sync') }}
                </el-button>
                <el-button
                  link
                  @click="showSource(row)"
                >
                  {{ t('skillEditor.viewSkills') }}
                </el-button>
                <el-button
                  link
                  @click="editSource(row)"
                >
                  {{ t('common.edit') }}
                </el-button>
              </div>
            </template>
          </el-table-column>
        </el-table>
        <p class="hint after-table">
          {{ t('skillEditor.syncHint') }}
        </p>
      </el-tab-pane>
      <el-tab-pane
        v-if="manager"
        name="presets"
        :label="t('skill.presets')"
      >
        <div class="section-toolbar">
          <div>
            <h3>{{ t('skillEditor.presetTitle') }}</h3><p class="hint">
              {{ t('skillEditor.presetHint') }}
            </p>
          </div>
          <el-button
            type="primary"
            @click="editPreset(null)"
          >
            {{ t('skillEditor.newPreset') }}
          </el-button>
        </div>
        <el-table :data="presets">
          <el-table-column
            prop="label"
            :label="t('common.name')"
            min-width="160"
          />
          <el-table-column
            prop="group_key"
            :label="t('infra.key')"
            min-width="180"
          />
          <el-table-column
            :label="t('skillEditor.envValues')"
            min-width="240"
          >
            <template #default="{ row }">
              <div class="preset-keys">
                <el-tag
                  v-for="key in Object.keys(row.vars)"
                  :key="key"
                  type="info"
                  effect="plain"
                >
                  {{ key }}
                </el-tag><span v-if="!Object.keys(row.vars).length">—</span>
              </div>
            </template>
          </el-table-column>
          <el-table-column
            :label="t('common.actions')"
            width="90"
          >
            <template #default="{ row }">
              <el-button
                link
                type="primary"
                @click="editPreset(row)"
              >
                {{ t('common.edit') }}
              </el-button>
            </template>
          </el-table-column>
        </el-table>
        <p class="hint after-table">
          {{ t('skill.presetHint') }}
        </p>
      </el-tab-pane>
    </el-tabs>

    <SkillEditorDialog
      ref="skillDialog"
      :sources="sources"
      :presets="presets"
      @saved="load"
    />

    <SkillSourceDialog
      ref="sourceDialog"
      @saved="load"
    />
    <SkillPresetDialog
      ref="presetDialog"
      @saved="load"
    />
    <SkillLocalInstallDialog ref="localDialog" />
    <SkillMcpPoolDialog ref="poolDialog" />
  </section>
</template>
<style scoped>
.catalog-toolbar, .section-toolbar { display: flex; align-items: center; justify-content: space-between; gap: 20px; margin-bottom: 24px; }
.catalog-filters { display: flex; gap: 12px; flex: 1; max-width: 620px; }
.catalog-filters > .el-input { flex: 1.4; min-width: 140px; }
.catalog-filters > .el-select { flex: 1; min-width: 160px; }
.row-actions { display: flex; align-items: center; gap: 12px; flex-shrink: 0; }
.row-actions .el-button + .el-button { margin-left: 0; }
.section-toolbar { align-items: flex-start; }
.section-toolbar h3 { margin: 0 0 6px; }
.hint { color: var(--cm-muted); font-size: 13px; line-height: 1.7; overflow-wrap: anywhere; }
p.hint { margin: 0; max-width: 76ch; }
.after-table { margin-top: 16px !important; }
.preset-keys { display: flex; flex-wrap: wrap; gap: 6px; }
.status-toggle { display: flex; align-items: center; gap: 8px; white-space: nowrap; }
.status-toggle .muted { color: var(--cm-muted); }
@media (max-width: 700px) {
  .catalog-toolbar { align-items: stretch; flex-direction: column; }
  .catalog-filters { max-width: none; flex-wrap: wrap; }
  .catalog-toolbar > .row-actions { justify-content: flex-end; }
  .section-toolbar { flex-wrap: wrap; gap: 12px; }
}
</style>
