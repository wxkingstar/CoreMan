<script setup lang="ts">
import { errorMessage } from '@/utils/errors'
import SkillEditorDialog from '@/components/skills/SkillEditorDialog.vue'
import McpAuthorizeDialog from '@/components/skills/McpAuthorizeDialog.vue'
import { useAuthStore } from '@/stores/auth'
import LoadState from '@/components/LoadState.vue'
import TruncatedText from '@/components/TruncatedText.vue'
import { computed, onMounted, ref, reactive } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { useI18n } from 'vue-i18n'
import { allSkills, skills, type Skill, type Installed, type Approval, type InstallInput, type Source, type Preset } from '@/api/skills'
const props = defineProps<{ botId: string }>()
const emit = defineEmits<{ saved: [] }>()
const { t } = useI18n()
const auth = useAuthStore()
const manager = computed(() => ['ai_committee', 'platform_admin'].includes(auth.user?.role ?? ''))
const skillDialog = ref<InstanceType<typeof SkillEditorDialog>>()
const authorizeDialog = ref<InstanceType<typeof McpAuthorizeDialog>>()
const sources = ref<Source[]>([]), presets = ref<Preset[]>([])
const loadError = ref('')
const editing = ref(false), busy = ref(false)
const catalog = ref<Skill[]>([]), rows = ref<Installed[]>([]), pending = ref<Approval[]>([])
const selected = ref<Skill | null>(null)
const databaseOptions = computed(() => Object.entries(selected.value?.selectable_env_groups ?? {}).map(([value, label]) => ({ value, label })))
const sourceOptions = computed(() => Object.entries(selected.value?.data_sources ?? {}).map(([value, label]) => ({ value, label })))
const form = reactive<InstallInput>({ selected_env_groups: [], data_source: null, user_env_vars: {}, requested_security_prompt: null, reinstall_code: true })
const fail = (e: unknown) => ElMessage.error(errorMessage(e))
async function load() {
  loadError.value = ''
  busy.value = true
  try { const [available, installed] = await Promise.all([allSkills(), skills.installed(props.botId)]); catalog.value = available; rows.value = installed.items; pending.value = installed.pending_approvals }
  catch (e) { loadError.value = errorMessage(e); fail(e) } finally { busy.value = false }
}
onMounted(load)
async function configure(skill: Skill) {
  if (!manager.value || busy.value) return
  busy.value = true
  try {
    const [sourceRows, presetRows] = await Promise.all([skills.sources(), skills.presets()])
    sources.value = sourceRows; presets.value = presetRows
    skillDialog.value?.open(skill, skill.source_id)
  } catch (e) { fail(e) } finally { busy.value = false }
}
function edit(skill: Skill) {
  if (!skill.enabled) return
  selected.value = skill
  const current = rows.value.find(row => row.skill_id === skill.id)
  const lastSource = current?.data_source
  Object.assign(form, { selected_env_groups: current?.selected_env_groups.filter(key => key in skill.selectable_env_groups) ?? [], data_source: lastSource && lastSource in (skill.data_sources ?? {}) ? lastSource : skill.default_data_source, user_env_vars: Object.fromEntries(Object.entries(current?.user_env_vars ?? {}).filter(([key]) => key in skill.user_env_vars)), requested_security_prompt: current?.security_prompt || skill.security_prompt_template || '', reinstall_code: true })
  editing.value = true
}
async function install() {
  if (!selected.value || busy.value) return
  busy.value = true
  try { const result = await skills.install(props.botId, selected.value.id, form); ElMessage.success(t(`skill.status.${result.status}`)); editing.value = false; await load(); emit('saved') } catch (e) { fail(e) } finally { busy.value = false }
}
function mcpState(row: Installed) {
  if (row.mcp_authorized) return t('skillEditor.mcpAuthorizedBy', { name: row.mcp_authorized_by ?? '' })
  return t(row.mcp_authorized_at ? 'skillEditor.mcpStale' : 'skillEditor.mcpUnauthorized')
}
async function revoke(row: Installed) {
  try { await ElMessageBox.confirm(t('skillEditor.mcpRevokeConfirm'), t('common.confirm')) } catch { return }
  busy.value = true
  try { await skills.mcpLogout(props.botId, row.skill_id); ElMessage.success(t('skillEditor.mcpRevoked')); await load() } catch (e) { fail(e) } finally { busy.value = false }
}
async function remove(row: Installed) {
  try { await ElMessageBox.confirm(t('skill.removeHint'), t('common.confirm')) } catch { return }
  busy.value = true
  try { await skills.uninstall(props.botId, row); await load(); emit('saved') } catch (e) { fail(e) } finally { busy.value = false }
}
</script>
<template>
  <section class="cm-panel">
    <div class="panel-head">
      <div>
        <h3>{{ t('menu.skills') }}</h3>
        <p class="panel-hint">
          {{ t('skill.installHint') }}
        </p>
      </div>
      <el-button
        :loading="busy"
        @click="load"
      >
        {{ t('common.refresh') }}
      </el-button>
    </div>
    <LoadState
      :error="loadError"
      @retry="load"
    />
    <el-table
      class="skill-table"
      :data="rows"
    >
      <el-table-column
        min-width="160"
        prop="name"
        :label="t('common.name')"
        show-overflow-tooltip
      />
      <el-table-column
        min-width="200"
        :label="t('common.status')"
      >
        <template #default="{ row }">
          <TruncatedText
            v-if="row.error_message"
            :text="`${t(`skill.status.${row.status}`)} · ${row.error_message}`"
          />
          <template v-else>
            {{ t(`skill.status.${row.status}`) }}
          </template>
          <el-tag
            v-if="row.mcp_sso && row.status === 'installed'"
            class="mcp-state"
            size="small"
            type="success"
          >
            {{ t('skillEditor.mcpSso') }}
          </el-tag>
          <el-tag
            v-if="row.mcp_oauth && row.status === 'installed'"
            class="mcp-state"
            size="small"
            :type="row.mcp_authorized ? 'success' : 'warning'"
            data-test="mcp-state"
          >
            {{ mcpState(row) }}
          </el-tag>
          <el-tag
            v-if="row.mcp_pooled && row.status === 'installed'"
            class="mcp-state"
            size="small"
            type="success"
            data-test="mcp-pooled"
          >
            {{ t('skillEditor.mcpPoolTag') }}
          </el-tag>
          <el-tag
            v-if="row.is_global"
            class="mcp-state"
            size="small"
            type="success"
            data-test="global-skill"
          >
            {{ t('skillEditor.globalTag') }}
          </el-tag>
          <el-tag
            v-if="row.installed_by_system && row.status !== 'uninstalled'"
            class="mcp-state"
            size="small"
            type="info"
            data-test="installed-by-system"
          >
            {{ t('infra.installedBySystem', { key: row.installed_by_system }) }}
          </el-tag>
        </template>
      </el-table-column>
      <el-table-column
        width="140"
        prop="version"
        :label="t('skill.packageVersion')"
        show-overflow-tooltip
      />
      <el-table-column
        width="220"
        :label="t('common.actions')"
      >
        <template #default="{ row }">
          <template v-if="row.mcp_oauth && row.status === 'installed'">
            <el-button
              link
              type="primary"
              :disabled="busy"
              data-test="mcp-authorize"
              @click="authorizeDialog?.open(row)"
            >
              {{ t(row.mcp_authorized ? 'skillEditor.mcpReauthorize' : 'skillEditor.mcpAuthorize') }}
            </el-button>
            <el-button
              v-if="row.mcp_authorized"
              link
              :disabled="busy"
              data-test="mcp-revoke"
              @click="revoke(row)"
            >
              {{ t('skillEditor.mcpRevoke') }}
            </el-button>
          </template>
          <el-button
            v-if="row.status !== 'uninstalled'"
            link
            type="danger"
            :title="row.is_global ? t('skillEditor.globalHint') : undefined"
            :disabled="busy || row.is_global"
            @click="remove(row)"
          >
            {{ t('skill.remove') }}
          </el-button>
        </template>
      </el-table-column>
    </el-table>
    <el-alert
      v-for="row in pending"
      :key="row.id"
      :title="`${catalog.find(s => s.id === row.skill_id)?.name ?? row.skill_id}: ${t('skill.status.pending_approval')}`"
      :closable="false"
      type="warning"
    />
    <h3 class="skill-section-title">
      {{ t('skill.available') }}
    </h3>
    <el-alert
      v-if="!busy && !loadError && catalog.some(skill => !skill.enabled)"
      :title="t('skill.disabledHint')"
      :closable="false"
      type="warning"
    />
    <el-table
      class="skill-table"
      :data="catalog"
      :empty-text="t('skill.emptyCatalog')"
    >
      <el-table-column
        width="180"
        prop="name"
        :label="t('common.name')"
        show-overflow-tooltip
      />
      <el-table-column
        min-width="240"
        :label="t('common.description')"
      >
        <template #default="{ row }">
          <TruncatedText :text="row.description" />
        </template>
      </el-table-column>
      <el-table-column
        width="110"
        :label="t('skill.security')"
        show-overflow-tooltip
      >
        <template #default="{ row }">
          {{ t(`skill.${row.security_level}`) }}
        </template>
      </el-table-column>
      <el-table-column
        width="100"
        :label="t('common.status')"
      >
        <template #default="{ row }">
          <el-tag :type="row.enabled ? 'success' : 'info'">
            {{ t(row.enabled ? 'common.enabled' : 'common.disabled') }}
          </el-tag>
        </template>
      </el-table-column>
      <el-table-column width="140">
        <template #default="{ row }">
          <el-button
            v-if="row.enabled"
            :disabled="busy || pending.some(a => a.skill_id === row.id) || rows.some(r => r.skill_id === row.id && r.status === 'installing')"
            :data-test="`skill-install-${row.id}`"
            @click="edit(row)"
          >
            {{ t('skill.configureInstall') }}
          </el-button>
          <el-button
            v-else-if="manager"
            :disabled="busy"
            :data-test="`skill-configure-${row.id}`"
            @click="configure(row)"
          >
            {{ t('skill.configureEnable') }}
          </el-button>
        </template>
      </el-table-column>
    </el-table>
  </section>
  <SkillEditorDialog
    v-if="manager"
    ref="skillDialog"
    :sources="sources"
    :presets="presets"
    @saved="load"
  />
  <McpAuthorizeDialog
    ref="authorizeDialog"
    :bot-id="botId"
    @authorized="load"
  />
  <el-dialog
    v-model="editing"
    :close-on-click-modal="false"
    :title="selected?.name"
    width="640px"
    destroy-on-close
  >
    <el-form
      v-if="selected"
      label-position="top"
    >
      <el-form-item
        v-if="Object.keys(selected.selectable_env_groups).length"
        :label="t('skill.databases')"
      >
        <el-checkbox-group v-model="form.selected_env_groups">
          <el-checkbox
            v-for="option in databaseOptions"
            :key="option.value"
            :value="option.value"
          >
            {{ option.label }}
          </el-checkbox>
        </el-checkbox-group>
      </el-form-item>
      <el-form-item
        v-if="selected.data_sources"
        :label="t('skill.dataSource')"
      >
        <el-radio-group v-model="form.data_source">
          <el-radio
            v-for="option in sourceOptions"
            :key="option.value"
            :value="option.value"
          >
            {{ option.label }}
          </el-radio>
        </el-radio-group>
      </el-form-item>
      <el-form-item
        v-for="(field, key) in selected.user_env_vars"
        :key="key"
        :label="field.label"
        :required="field.required"
      >
        <el-input
          v-model="form.user_env_vars[key]"
          type="password"
          show-password
          :placeholder="field.placeholder"
          autocomplete="new-password"
        />
      </el-form-item>
      <el-form-item
        v-if="selected.security_level === 'internal'"
        :label="t('skill.policy')"
      >
        <el-input
          v-model="form.requested_security_prompt"
          type="textarea"
          :rows="6"
          maxlength="16000"
          :placeholder="t('skill.policyHint')"
        />
      </el-form-item>
      <el-checkbox v-model="form.reinstall_code">
        {{ t('skill.reinstall') }}
      </el-checkbox>
    </el-form>
    <template #footer>
      <el-button @click="editing = false">
        {{ t('common.cancel') }}
      </el-button><el-button
        type="primary"
        :loading="busy"
        data-test="skill-submit"
        @click="install"
      >
        {{ t('common.submit') }}
      </el-button>
    </template>
  </el-dialog>
</template>
<style scoped>
.panel-head { display: flex; align-items: flex-start; justify-content: space-between; gap: 24px; margin-bottom: 16px; }
.panel-head h3 { margin: 0 0 6px; }
.panel-hint { margin: 0; color: var(--el-text-color-secondary); font-size: 13px; line-height: 1.7; }
/* 全局样式把 h3 的上边距清零，这里给第二个列表留出分节间距 */
.skill-section-title { margin: 24px 0 12px; }
.skill-table + .el-alert { margin-top: 16px; }
.mcp-state { margin-left: 8px; }
.skill-table :deep(.cell) { white-space: nowrap; }
/* 标签/按钮是原子行内元素，溢出时会被单元格的省略号整体吞掉，故限宽并在内部省略 */
.skill-table :deep(.cell > .el-tag), .skill-table :deep(.cell > .el-button) { max-width: 100%; }
.skill-table :deep(.cell > .el-tag > .el-tag__content), .skill-table :deep(.cell > .el-button > span) { display: block; min-width: 0; overflow: hidden; text-overflow: ellipsis; }
</style>
