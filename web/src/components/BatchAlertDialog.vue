<script setup lang="ts">
import { ElMessage } from 'element-plus'
import { reactive, ref, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import { batchAlert, type BatchAlertIn, type BatchAlertOut } from '@/api/infrastructure'
import { errorMessage } from '@/utils/errors'

const open = defineModel<boolean>({ default: false })
const { t } = useI18n()
interface HeaderRow { name: string; value: string; saved: boolean }
const form = reactive({ enabled: false, threshold: 1000, timezone: '', url: '', template: '', headers: [] as HeaderRow[] })
const version = ref(0), urlHost = ref(''), variables = ref<string[]>([])
const loaded = ref(false), saving = ref(false), testing = ref(false)
const result = ref<{ ok: boolean; reason: string; response: string } | null>(null)

function show(data: BatchAlertOut) {
  Object.assign(form, {
    enabled: data.enabled, threshold: data.threshold, timezone: data.timezone, url: '', template: data.template,
    headers: data.header_names.map(name => ({ name, value: '', saved: true })),
  })
  version.value = data.version; urlHost.value = data.url_host; variables.value = data.variables
}
watch(open, async visible => {
  if (!visible) return
  loaded.value = false; result.value = null
  try { show(await batchAlert.get()); loaded.value = true } catch (e) { ElMessage.error(errorMessage(e)) }
}, { immediate: true })

// 没填的地址和已保存的请求头不传，后端沿用原值；缺必填项时提示并返回 null。
function body(needsUrl: boolean): BatchAlertIn | null {
  if (needsUrl && !form.url.trim() && !urlHost.value) { ElMessage.warning(t('batchAlert.urlRequired')); return null }
  if (form.headers.some(row => !row.name.trim() || (!row.value && !row.saved))) { ElMessage.warning(t('batchAlert.headerRequired')); return null }
  return {
    enabled: form.enabled, threshold: form.threshold, timezone: form.timezone.trim(), template: form.template,
    ...(form.url.trim() ? { url: form.url.trim() } : {}),
    headers: form.headers.map(row => ({ name: row.name.trim(), ...(row.value ? { value: row.value } : {}) })),
  }
}
async function save() {
  const data = body(form.enabled)
  if (!data) return
  saving.value = true
  try {
    show(await batchAlert.save(data, version.value))
    ElMessage.success(t('common.saved')); open.value = false
  } catch (e) { ElMessage.error(errorMessage(e)) } finally { saving.value = false }
}
async function test() {
  const data = body(true)
  if (!data) return
  testing.value = true; result.value = null
  try { result.value = await batchAlert.test(data) } catch (e) { ElMessage.error(errorMessage(e)) } finally { testing.value = false }
}
const placeholder = (name: string) => `{{${name}}}`
async function copy(name: string) {
  try { await navigator.clipboard.writeText(placeholder(name)); ElMessage.success(t('batchAlert.copied', { name: placeholder(name) })) }
  catch { /* 剪贴板不可用：用户可以手动选中复制 */ }
}
</script>

<template>
  <el-dialog
    v-model="open"
    :title="t('batchAlert.title')"
    :close-on-click-modal="false"
    width="min(640px, 94vw)"
  >
    <p class="hint">
      {{ t('batchAlert.hint') }}
    </p>
    <el-form
      v-loading="!loaded"
      label-position="top"
      :disabled="!loaded"
      @submit.prevent
    >
      <el-form-item :label="t('common.enable')">
        <el-switch
          v-model="form.enabled"
          data-test="alert-enabled"
        />
      </el-form-item>
      <div class="pair">
        <el-form-item :label="t('batchAlert.threshold')">
          <el-input-number
            v-model="form.threshold"
            :min="1"
            :max="50000"
            :step="100"
            :value-on-clear="1000"
          />
        </el-form-item>
        <el-form-item :label="t('batchAlert.timezone')">
          <el-input v-model="form.timezone" />
          <span class="hint">{{ t('batchAlert.timezoneHint') }}</span>
        </el-form-item>
      </div>
      <el-form-item :label="t('batchAlert.url')">
        <el-input
          v-model="form.url"
          data-test="alert-url"
          autocomplete="off"
          :placeholder="urlHost ? t('batchAlert.saved', { host: urlHost }) : 'https://'"
        />
        <span class="hint">{{ t('batchAlert.urlHint') }}</span>
      </el-form-item>
      <el-form-item :label="t('batchAlert.headers')">
        <div
          v-for="(row, index) in form.headers"
          :key="index"
          class="header-row"
        >
          <el-input
            v-model="row.name"
            :data-test="'alert-header-name-' + index"
            :disabled="row.saved"
            :placeholder="t('batchAlert.headerName')"
          />
          <el-input
            v-model="row.value"
            :data-test="'alert-header-value-' + index"
            type="password"
            autocomplete="new-password"
            :placeholder="t(row.saved ? 'batchAlert.headerSaved' : 'batchAlert.headerValue')"
          />
          <el-button
            link
            type="danger"
            :data-test="'alert-header-remove-' + index"
            @click="form.headers.splice(index, 1)"
          >
            {{ t('common.delete') }}
          </el-button>
        </div>
        <el-button
          size="small"
          data-test="alert-header-add"
          @click="form.headers.push({ name: '', value: '', saved: false })"
        >
          {{ t('batchAlert.addHeader') }}
        </el-button>
        <span class="hint block">{{ t('batchAlert.headersHint') }}</span>
      </el-form-item>
      <el-form-item :label="t('batchAlert.template')">
        <el-input
          v-model="form.template"
          class="template"
          type="textarea"
          data-test="alert-template"
          :autosize="{ minRows: 5, maxRows: 14 }"
        />
        <div class="variables">
          <span class="hint">{{ t('batchAlert.variables') }}</span>
          <el-button
            v-for="name in variables"
            :key="name"
            link
            size="small"
            @click="copy(name)"
          >
            {{ placeholder(name) }}
          </el-button>
        </div>
      </el-form-item>
    </el-form>
    <el-alert
      v-if="result"
      data-test="alert-result"
      :type="result.ok ? 'success' : 'error'"
      :closable="false"
      :title="result.ok ? t('batchAlert.testOk') : t('batchAlert.testFailed', { reason: result.reason })"
    >
      <pre v-if="result.response">{{ t('batchAlert.response') }}: {{ result.response }}</pre>
    </el-alert>
    <template #footer>
      <el-button
        data-test="alert-test"
        :disabled="!loaded"
        :loading="testing"
        @click="test"
      >
        {{ t('batchAlert.test') }}
      </el-button>
      <el-button @click="open = false">
        {{ t('common.cancel') }}
      </el-button>
      <el-button
        type="primary"
        data-test="alert-save"
        :disabled="!loaded"
        :loading="saving"
        @click="save"
      >
        {{ t('common.save') }}
      </el-button>
    </template>
  </el-dialog>
</template>

<style scoped>
.hint { color: var(--el-text-color-secondary); font-size: 13px; line-height: 1.5; }
.block { display: block; width: 100%; margin-top: 4px; }
.pair { display: grid; grid-template-columns: 1fr 1fr; gap: 0 20px; }
.header-row { display: flex; gap: 8px; width: 100%; margin-bottom: 8px; }
.template :deep(textarea) { font-family: var(--el-font-family-mono, monospace); font-size: 13px; }
.variables { display: flex; flex-wrap: wrap; align-items: center; gap: 2px 8px; margin-top: 4px; }
.variables .el-button { margin-left: 0; }
pre { margin: 0; white-space: pre-wrap; overflow-wrap: anywhere; }
@media (max-width: 600px) { .pair { grid-template-columns: 1fr; } }
</style>
