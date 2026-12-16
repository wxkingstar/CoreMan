<script setup lang="ts">
import { ElMessage, ElMessageBox } from 'element-plus'
import { onMounted, ref } from 'vue'
import { useI18n } from 'vue-i18n'
import { assistantsAdmin, type ExtensionPreview, type ExtensionTarget, type ExtensionTool } from '@/api/assistantsAdmin'
import LoadState from '@/components/LoadState.vue'
import { errorMessage } from '@/utils/errors'

const { t } = useI18n()
defineEmits<{ closed: [] }>()
const visible = ref(true), loading = ref(false), busy = ref(false), error = ref('')
const targets = ref<ExtensionTarget[]>([])
const selected = ref<ExtensionTarget | null>(null), preview = ref<ExtensionPreview | null>(null)
const background = ref(false), toolText = ref('')
const readTool = /^(get|list|search|read|describe|lookup|find|fetch|count)[_.-][A-Za-z0-9_.-]+$/
const fieldName = /^\p{ID_Start}\p{ID_Continue}{0,63}$/u
const formatTools = (tools: ExtensionTool[]) => tools.map(({ name, fields }) => [name, ...fields].join(' ')).join('\n')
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
  toolText.value = formatTools(target.release?.tools ?? [])
}
async function prepare(target: ExtensionTarget) {
  const { skill_id, system_key, revision } = target
  const tools: ExtensionTool[] = []
  if (target.kind !== 'git') {
    for (const line of toolText.value.split('\n')) {
      if (!line.trim()) continue
      const [name, ...fields] = line.trim().split(/\s+/)
      if (name.length > 100 || !readTool.test(name) || tools.some((tool) => tool.name === name)) {
        ElMessage.error(t('assistant.extensions.invalidTool', { name }))
        return
      }
      if (fields.length > 32 || fields.some((field) => !fieldName.test(field))) {
        ElMessage.error(t('assistant.extensions.invalidFields', { name }))
        return
      }
      tools.push({ name, fields })
    }
    if (!tools.length || tools.length > 32) {
      ElMessage.error(t('assistant.extensions.toolLimit'))
      return
    }
  }
  busy.value = true
  try {
    preview.value = await assistantsAdmin.prepare({ skill_id, system_key, revision, tools, background: background.value })
  } catch (e) { ElMessage.error(errorMessage(e)) }
  finally { busy.value = false }
}
async function publish(candidate: ExtensionPreview) {
  busy.value = true
  try {
    await assistantsAdmin.publish(candidate.id, candidate.digest)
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
    <template v-if="selected">
      <h3>{{ label(selected) }} · {{ t('assistant.extensions.kind.' + selected.kind) }} · v{{ selected.revision }}</h3>
      <template v-if="preview">
        <p>{{ t('assistant.extensions.review') }}</p>
        <code>SHA-256 {{ preview.digest }} · {{ preview.size }} B</code>
        <p>{{ t(preview.background ? 'assistant.extensions.background' : 'assistant.extensions.attended') }}</p>
        <pre v-if="preview.tools.length">{{ formatTools(preview.tools) }}</pre>
        <p v-if="preview.files.length">
          <a
            :href="'/api/admin/assistants/extensions/' + preview.id + '/archive'"
            download
          >{{ t('assistant.extensions.download') }}</a>
        </p>
        <pre v-if="preview.files.length">{{ preview.files.join('\n') }}</pre>
      </template>
      <el-form
        v-else
        label-position="top"
        :disabled="busy"
        @submit.prevent
      >
        <el-form-item
          v-if="selected.kind !== 'git'"
          :label="t('assistant.extensions.tools')"
        >
          <el-input
            v-model="toolText"
            type="textarea"
            :rows="5"
            placeholder="get_item id locale"
          />
          <div class="hint">
            {{ t('assistant.extensions.toolsHint') }}
          </div>
        </el-form-item>
        <el-checkbox v-model="background">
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
          <div>
            <el-button
              :disabled="!!target.problem || busy"
              data-test="select"
              @click="select(target)"
            >
              {{ t('assistant.extensions.configure') }}
            </el-button>
            <el-button
              v-if="target.release"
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
        <template v-if="target.release">
          <el-tag :type="target.release.valid ? 'success' : 'warning'">
            {{ t(target.release.valid ? 'assistant.extensions.published' : 'assistant.extensions.invalid') }}
          </el-tag>
          {{ t(target.release.background ? 'assistant.extensions.background' : 'assistant.extensions.attended') }}
          <code>SHA-256 {{ target.release.digest }} · {{ target.release.size }} B</code>
          <pre v-if="target.release.tools.length">{{ formatTools(target.release.tools) }}</pre>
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
.hint, code { color: var(--el-text-color-secondary); font-size: 12px; }
.problem { color: var(--el-color-danger); }
code { display: block; margin-top: 6px; }
code, pre, strong, h3 { overflow-wrap: anywhere; }
pre { max-height: 32vh; overflow-y: auto; white-space: pre-wrap; padding: 12px; background: var(--el-fill-color-light); }
</style>
