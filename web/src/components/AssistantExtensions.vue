<script setup lang="ts">
import { ElMessage, ElMessageBox } from 'element-plus'
import { computed, onMounted, ref } from 'vue'
import { useI18n } from 'vue-i18n'
import { assistantsAdmin, type ExtensionPreview, type ExtensionTarget, type ExtensionTool, type ReleaseConfig, type ReviewedTool } from '@/api/assistantsAdmin'
import LoadState from '@/components/LoadState.vue'
import { errorMessage } from '@/utils/errors'

const { t } = useI18n()
defineEmits<{ closed: [] }>()
const visible = ref(true), loading = ref(false), busy = ref(false), error = ref('')
const targets = ref<ExtensionTarget[]>([])
const selected = ref<ExtensionTarget | null>(null), preview = ref<ExtensionPreview | null>(null)
const background = ref(false)
const groups = ref<string[]>([]), dataSource = ref<string | null>(null)
const entrypoints = ref<string[]>([]), allowShared = ref(false)
const scripts = computed(() => {
  const files = new Set(preview.value?.files)
  return preview.value?.config?.entrypoints.filter(path => files.has(path) && /^tools\/[A-Za-z0-9_][A-Za-z0-9_-]{0,99}\.py$/.test(path)) ?? []
})
const canPublish = computed(() => !preview.value?.config ||
  (entrypoints.value.length > 0 && (!preview.value.config.env_groups.length || allowShared.value)))
function formatKeys({ user_env_vars, bindings }: Pick<ReleaseConfig, 'user_env_vars' | 'bindings'>) {
  return user_env_vars.map(key => bindings?.[key] ? `${key} → ${bindings[key]}` : key).join(', ')
}
function formatConfig(config: ReleaseConfig, published = false) {
  return [
    [t('assistant.extensions.groups'), config.selected_env_groups.join(', ')],
    [t('assistant.extensions.dataSource'), config.data_source],
    [t('assistant.extensions.sharedGroups'), config.env_groups.join(', ')],
    [t('assistant.extensions.personalKeys'), formatKeys(config)],
    [t('assistant.extensions.entrypoints'), published && config.entrypoints.join(', ')],
  ].filter(([, value]) => value).map(row => row.join(' · ')).join('\n')
}
const drafts = ref<{ name: string; access?: ExtensionTool['access'] }[]>([])
const formatTools = (tools: ExtensionTool[]) => tools.map(({ name, access }) => `${name} · ${t('assistant.extensions.' + access)}`).join('\n')
function conflicts(tool: ReviewedTool) {
  return tool.access === 'read'
    ? tool.readOnlyHint === false || tool.destructiveHint === true
    : tool.readOnlyHint === true
}
const label = (target: ExtensionTarget) => target.system_key ? `${target.name} (${target.system_key})` : target.name

async function load() {
  selected.value = null
  preview.value = null
  loading.value = true
  error.value = ''
  try { targets.value = (await assistantsAdmin.extensions()).targets }
  catch (e) { error.value = errorMessage(e) }
  finally { loading.value = false }
}
onMounted(load)

function select(target: ExtensionTarget) {
  selected.value = target
  background.value = false
  groups.value = []
  dataSource.value = target.config?.default_data_source ?? null
  drafts.value = target.release?.tools.length
    ? target.release.tools.map(({ name, access }) => ({ name, access }))
    : [{ name: '' }]
}
async function prepare(target: ExtensionTarget) {
  const { skill_id, system_key, revision } = target
  const tools: ExtensionTool[] = []
  if (target.kind === 'pool') {
    for (const { name, access } of drafts.value) {
      if (!name || [...name].length > 128 || /[\p{White_Space}\p{Cc}]/u.test(name) || tools.some((tool) => tool.name === name)) {
        ElMessage.error(t('assistant.extensions.invalidTool', { name }))
        return
      }
      if (!access) {
        ElMessage.error(t('assistant.extensions.chooseAccess', { name }))
        return
      }
      tools.push({ name, access })
    }
  }
  busy.value = true
  try {
    entrypoints.value = []
    allowShared.value = false
    preview.value = await assistantsAdmin.prepare({
      skill_id, system_key, revision, tools, background: background.value,
      ...(target.config && { selected_env_groups: groups.value, data_source: dataSource.value }),
    })
  } catch (e) { ElMessage.error(errorMessage(e)) }
  finally { busy.value = false }
}
async function publish(candidate: ExtensionPreview) {
  busy.value = true
  try {
    await assistantsAdmin.publish(candidate.id, candidate.digest, candidate.config && {
      entrypoints: entrypoints.value, allow_shared: allowShared.value,
    })
    ElMessage.success(t('assistant.extensions.published'))
    await load()
  } catch (e) { ElMessage.error(errorMessage(e)) }
  finally { busy.value = false }
}
async function revoke(target: ExtensionTarget) {
  if (!target.release) return
  try {
    await ElMessageBox.confirm(t('assistant.extensions.revokePrompt', { name: label(target) }), t('assistant.extensions.revoke'), { type: 'warning' })
    busy.value = true
    await assistantsAdmin.revoke(target.release.id)
    ElMessage.success(t('assistant.extensions.revoked'))
    await load()
  } catch (e) { if (e !== 'cancel' && e !== 'close') ElMessage.error(errorMessage(e)) }
  finally { busy.value = false }
}
</script>
<template>
  <el-dialog
    v-model="visible"
    :title="t('assistant.extensions.title')"
    width="min(760px, calc(100vw - 32px))"
    :close-on-click-modal="false"
    @closed="$emit('closed')"
  >
    <p>{{ t('assistant.extensions.scope') }}</p>
    <p v-if="!selected">
      {{ t('assistant.extensions.systemAccess') }}
    </p>
    <template v-if="selected">
      <h3>{{ label(selected) }} · {{ t('assistant.extensions.kind.' + selected.kind) }} · v{{ selected.revision }}</h3>
      <p v-if="selected.config">
        {{ t('assistant.extensions.managedHint') }}
      </p>
      <template v-if="preview">
        <p>{{ t('assistant.extensions.review') }}</p>
        <code>SHA-256 {{ preview.digest }} · {{ preview.size }} B</code>
        <p>{{ t(preview.background ? 'assistant.extensions.background' : 'assistant.extensions.attended') }}</p>
        <p v-if="preview.tools.length">
          {{ t('assistant.extensions.hints') }}
        </p>
        <article
          v-for="tool in preview.tools"
          :key="tool.name"
        >
          <strong>{{ tool.name }}</strong> ·
          <el-tag :type="tool.access === 'write' ? 'warning' : 'info'">
            {{ t('assistant.extensions.' + tool.access) }}
          </el-tag>
          <div>readOnlyHint · {{ tool.readOnlyHint ?? '—' }}　destructiveHint · {{ tool.destructiveHint ?? '—' }}</div>
          <div
            v-if="conflicts(tool)"
            class="problem"
          >
            {{ t('assistant.extensions.conflict') }}
          </div>
          <details v-if="tool.inputSchema || tool.schema_digest">
            <summary>inputSchema</summary>
            <code v-if="tool.schema_digest">{{ tool.schema_digest }}</code>
            <pre v-if="tool.inputSchema">{{ JSON.stringify(tool.inputSchema, null, 2) }}</pre>
          </details>
        </article>
        <p v-if="preview.files.length">
          <a
            :href="'/api/admin/assistants/extensions/' + preview.id + '/archive'"
            download
          >{{ t('assistant.extensions.download') }}</a>
        </p>
        <pre v-if="preview.files.length">{{ preview.files.join('\n') }}</pre>
        <template v-if="preview.config">
          <pre v-if="formatConfig(preview.config)">{{ formatConfig(preview.config) }}</pre>
          <p
            v-if="!scripts.length"
            class="problem"
          >
            {{ t('assistant.extensions.noScripts') }}
          </p>
          <template v-else>
            <strong>{{ t('assistant.extensions.selectScripts') }}</strong>
            <el-checkbox-group
              v-model="entrypoints"
              :max="100"
              :disabled="busy"
              :aria-label="t('assistant.extensions.entrypoints')"
            >
              <el-checkbox
                v-for="script in scripts"
                :key="script"
                :value="script"
              >
                {{ script }}
              </el-checkbox>
            </el-checkbox-group>
            <el-checkbox
              v-if="preview.config.env_groups.length"
              v-model="allowShared"
              data-test="shared"
              :disabled="busy"
            >
              {{ t('assistant.extensions.allowShared') }}
            </el-checkbox>
          </template>
        </template>
      </template>
      <el-form
        v-else
        label-position="top"
        :disabled="busy"
        @submit.prevent
      >
        <el-form-item
          v-if="selected.kind === 'pool'"
          :label="t('assistant.extensions.tools')"
        >
          <div class="hint">
            {{ t('assistant.extensions.toolsHint') }}
          </div>
          <div
            v-for="(tool, index) in drafts"
            :key="index"
            class="tool"
          >
            <el-input
              v-model="tool.name"
              :aria-label="t('assistant.extensions.toolName')"
              :placeholder="t('assistant.extensions.toolName')"
              @input="tool.access = undefined"
            />
            <el-radio-group v-model="tool.access">
              <el-radio-button value="read">
                {{ t('assistant.extensions.read') }}
              </el-radio-button>
              <el-radio-button value="write">
                {{ t('assistant.extensions.write') }}
              </el-radio-button>
            </el-radio-group>
            <el-button
              v-if="drafts.length > 1"
              link
              type="danger"
              data-test="remove"
              @click="drafts.splice(index, 1)"
            >
              {{ t('assistant.extensions.remove') }}
            </el-button>
          </div>
          <el-button
            :disabled="drafts.length >= 32"
            data-test="add"
            @click="drafts.push({ name: '' })"
          >
            {{ t('assistant.extensions.add') }}
          </el-button>
        </el-form-item>
        <template v-if="selected.config">
          <p v-if="selected.config.env_groups.length">
            {{ t('assistant.extensions.sharedGroups') }} · {{ selected.config.env_groups.join(', ') }}
          </p>
          <p v-if="selected.config.user_env_vars.length">
            {{ t('assistant.extensions.personalKeys') }} · {{ formatKeys(selected.config) }}
          </p>
          <p v-if="selected.config.required_vars.length">
            {{ t('assistant.extensions.requiredKeys') }} · {{ selected.config.required_vars.join(', ') }}
          </p>
          <el-form-item
            v-if="selected.config.selectable_env_groups.length"
            :label="t('assistant.extensions.groups')"
          >
            <el-checkbox-group v-model="groups">
              <el-checkbox
                v-for="group in selected.config.selectable_env_groups"
                :key="group"
                :value="group"
              >
                {{ group }}
              </el-checkbox>
            </el-checkbox-group>
          </el-form-item>
          <el-form-item
            v-if="selected.config.data_sources.length"
            :label="t('assistant.extensions.dataSource')"
          >
            <el-radio-group v-model="dataSource">
              <el-radio
                v-for="source in selected.config.data_sources"
                :key="source"
                :value="source"
              >
                {{ source }}
              </el-radio>
            </el-radio-group>
          </el-form-item>
        </template>
        <el-checkbox
          v-else
          v-model="background"
        >
          {{ t('assistant.extensions.background') }}
        </el-checkbox>
      </el-form>
    </template>
    <LoadState
      v-else-if="loading || error || !targets.length"
      :loading="loading"
      :error="error"
      :empty="!targets.length"
      @retry="load"
    />
    <div
      v-else
      class="targets"
    >
      <article
        v-for="target in targets"
        :key="target.kind + ':' + (target.skill_id ?? target.system_key)"
      >
        <header>
          <strong>{{ label(target) }} · {{ t('assistant.extensions.kind.' + target.kind) }} · v{{ target.revision }}</strong>
          <el-tag
            v-if="target.kind === 'system'"
            :type="target.problem ? 'warning' : 'success'"
          >
            {{ t(target.problem ? 'assistant.extensions.unavailable' : 'assistant.extensions.automatic') }}
          </el-tag>
          <div v-else>
            <el-button
              :disabled="!!target.problem || busy"
              data-test="select"
              @click="select(target)"
            >
              {{ t('assistant.extensions.configure') }}
            </el-button>
            <el-button
              v-if="target.release && target.can_revoke !== false"
              :disabled="busy"
              type="danger"
              plain
              data-test="revoke"
              @click="revoke(target)"
            >
              {{ t('assistant.extensions.revoke') }}
            </el-button>
          </div>
        </header>
        <div
          v-if="target.problem"
          class="problem"
        >
          {{ target.problem }}
        </div>
        <template v-if="target.kind !== 'system' && target.release">
          <el-tag :type="target.release.valid ? 'success' : 'warning'">
            {{ t(target.release.valid ? 'assistant.extensions.published' : 'assistant.extensions.invalid') }}
          </el-tag>
          {{ t(target.release.background ? 'assistant.extensions.background' : 'assistant.extensions.attended') }}
          <code>SHA-256 {{ target.release.digest }} · {{ target.release.size }} B</code>
          <pre v-if="target.release.tools.length">{{ formatTools(target.release.tools) }}</pre>
          <template v-if="target.release.config">
            <pre>{{ formatConfig(target.release.config, true) }}</pre>
            <div class="hint">
              {{ t('assistant.extensions.managedHint') }}
            </div>
          </template>
        </template>
      </article>
    </div>
    <template
      v-if="selected"
      #footer
    >
      <el-button
        :disabled="busy"
        data-test="back"
        @click="preview ? preview = null : load()"
      >
        {{ t('assistant.extensions.back') }}
      </el-button>
      <el-button
        v-if="preview"
        type="primary"
        :disabled="!canPublish"
        :loading="busy"
        data-test="publish"
        @click="publish(preview)"
      >
        {{ t('assistant.extensions.publish') }}
      </el-button>
      <el-button
        v-else
        type="primary"
        :loading="busy"
        data-test="prepare"
        @click="prepare(selected)"
      >
        {{ t('assistant.extensions.prepare') }}
      </el-button>
    </template>
  </el-dialog>
</template>
<style scoped>
.targets { max-height: 54vh; overflow-y: auto; }
article { padding: 16px 0; border-top: 1px solid var(--el-border-color-lighter); }
header { display: flex; align-items: center; flex-wrap: wrap; justify-content: space-between; gap: 8px; margin-bottom: 8px; }
.tool { width: 100%; display: flex; gap: 8px; flex-wrap: wrap; margin-bottom: 8px; }
.tool .el-input { flex: 1 1 180px; }
.hint { line-height: 1.6; margin-bottom: 8px; }
.hint, code { color: var(--el-text-color-secondary); font-size: 12px; }
.el-checkbox { height: auto; min-height: 32px; max-width: 100%; white-space: normal; }
.el-checkbox :deep(.el-checkbox__label), p { overflow-wrap: anywhere; }
.problem { color: var(--el-color-danger); }
code { display: block; margin-top: 6px; }
code, pre, strong, h3 { overflow-wrap: anywhere; }
pre { max-height: 32vh; overflow-y: auto; white-space: pre-wrap; padding: 12px; background: var(--el-fill-color-light); }
</style>
