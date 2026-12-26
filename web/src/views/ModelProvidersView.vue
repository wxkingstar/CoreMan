<script setup lang="ts">
import { computed, onMounted, reactive, ref } from 'vue'
import { useI18n } from 'vue-i18n'
import { ElMessage, ElMessageBox } from 'element-plus'
import EnvVarsEditor from '@/components/EnvVarsEditor.vue'
import LoadState from '@/components/LoadState.vue'
import { relays } from '@/api/admin'
import { modelProviders } from '@/api/modelProviders'
import type {
  ModelProviderIn,
  ModelProviderOut,
  ModelProviderPatch,
  ProviderModelEntry,
  ProviderProtocol,
  ProviderTestOut,
  RelayOut,
} from '@/api/types'
import { errorMessage, isVersionConflict } from '@/utils/errors'
import { formatDateTime } from '@/utils/format'

const { t } = useI18n()

const PROTOCOLS: readonly ProviderProtocol[] = ['anthropic', 'openai_responses', 'openai_chat']
const protocolLabel = (protocol: string) => t(`modelProviders.protocols.${protocol}`)

const rows = ref<ModelProviderOut[]>([])
const relayList = ref<RelayOut[]>([])
const loading = ref(false)
const loadError = ref('')

/** 从运行时列表的绑定摘要反推哪些供应商已被绑定：有绑定的供应商不能改 slug。 */
const boundProviderIds = computed(() => {
  const ids = new Set<string>()
  for (const relay of relayList.value) {
    for (const binding of relay.provider_bindings ?? []) ids.add(binding.provider_id)
  }
  return ids
})
function isBound(row: ModelProviderOut | null | undefined) {
  return !!row && boundProviderIds.value.has(row.id)
}

async function load() {
  loading.value = true
  try {
    const [providers, relayPage] = await Promise.all([
      modelProviders.list(),
      // 运行时列表只用来判断绑定关系；取不到不影响供应商管理。
      relays.list({ per_page: 200 }).catch(() => ({ items: [] as RelayOut[] })),
    ])
    rows.value = providers
    relayList.value = relayPage.items ?? []
    loadError.value = ''
  } catch (error) {
    loadError.value = errorMessage(error)
  } finally {
    loading.value = false
  }
}

interface ModelRow {
  id: string
  display_name: string
  supports_xhigh: boolean
  supports_max: boolean
}

interface ProviderForm {
  id: string | null
  version: number
  slug: string
  display_name: string
  endpoints: Record<ProviderProtocol, string>
  api_key: string
  extra_headers: Record<string, string>
  models: ModelRow[]
  is_active: boolean
}

function emptyForm(): ProviderForm {
  return {
    id: null,
    version: 0,
    slug: '',
    display_name: '',
    endpoints: { anthropic: '', openai_responses: '', openai_chat: '' },
    api_key: '',
    extra_headers: {},
    models: [],
    is_active: true,
  }
}

const dialogVisible = ref(false)
const saving = ref(false)
const editingRow = ref<ModelProviderOut | null>(null)
const form = reactive<ProviderForm>(emptyForm())
const editingBound = computed(() => isBound(editingRow.value))

function endpointEntries(endpoints: Partial<Record<ProviderProtocol, string>>): Record<string, string> {
  const out: Record<string, string> = {}
  for (const protocol of PROTOCOLS) out[protocol] = (endpoints[protocol] ?? '').trim()
  return out
}

// Changing any provider address must not send credentials saved for the old
// address: the operator has to re-enter api_key and custom headers.
const endpointsChanged = computed(() => {
  if (!editingRow.value) return false
  const next = endpointEntries(form.endpoints)
  const original = endpointEntries(editingRow.value.endpoints)
  return PROTOCOLS.some(protocol => next[protocol] !== original[protocol])
})

function openCreate() {
  editingRow.value = null
  Object.assign(form, emptyForm())
  dialogVisible.value = true
}

function openEdit(row: ModelProviderOut) {
  editingRow.value = row
  Object.assign(form, {
    id: row.id,
    version: row.version,
    slug: row.slug,
    display_name: row.display_name,
    endpoints: {
      anthropic: row.endpoints.anthropic ?? '',
      openai_responses: row.endpoints.openai_responses ?? '',
      openai_chat: row.endpoints.openai_chat ?? '',
    },
    api_key: '',
    extra_headers: { ...(row.extra_headers ?? {}) },
    models: (row.models ?? []).map(model => ({
      id: model.id,
      display_name: model.display_name ?? '',
      supports_xhigh: !!model.supports_xhigh,
      supports_max: !!model.supports_max,
    })),
    is_active: row.is_active,
  })
  dialogVisible.value = true
}

function addModel() {
  form.models.push({ id: '', display_name: '', supports_xhigh: false, supports_max: false })
}

function onExtraHeadersInvalid(message: string) {
  ElMessage.error(message)
}

function removeModel(index: number) {
  form.models.splice(index, 1)
}

function buildEndpoints(): Partial<Record<ProviderProtocol, string>> | null {
  const endpoints: Partial<Record<ProviderProtocol, string>> = {}
  for (const protocol of PROTOCOLS) {
    const url = form.endpoints[protocol].trim()
    if (!url) continue
    if (!/^https?:\/\/\S+$/i.test(url)) {
      ElMessage.error(t('modelProviders.form.endpointInvalid', { protocol: protocolLabel(protocol) }))
      return null
    }
    endpoints[protocol] = url
  }
  if (!Object.keys(endpoints).length) {
    ElMessage.error(t('modelProviders.form.endpointsRequired'))
    return null
  }
  return endpoints
}

function buildModels(): ProviderModelEntry[] | null {
  const models: ProviderModelEntry[] = []
  const seen = new Set<string>()
  for (const row of form.models) {
    const id = row.id.trim()
    const displayName = row.display_name.trim()
    if (!id) {
      if (displayName || row.supports_xhigh || row.supports_max) {
        ElMessage.error(t('modelProviders.form.modelIdRequired'))
        return null
      }
      continue
    }
    if (seen.has(id)) {
      ElMessage.error(t('modelProviders.form.modelIdDuplicate', { id }))
      return null
    }
    seen.add(id)
    models.push({
      id,
      display_name: displayName || null,
      supports_xhigh: row.supports_xhigh,
      supports_max: row.supports_max,
    })
  }
  return models
}

async function submitForm() {
  if (saving.value) return
  const slug = form.slug.trim()
  const displayName = form.display_name.trim()
  if (!slug) {
    ElMessage.error(t('login.required', { field: t('modelProviders.form.slug') }))
    return
  }
  if (!displayName) {
    ElMessage.error(t('login.required', { field: t('modelProviders.form.displayName') }))
    return
  }
  const endpoints = buildEndpoints()
  if (!endpoints) return
  const models = buildModels()
  if (!models) return
  const apiKey = form.api_key.trim()
  if (!form.id && !apiKey) {
    ElMessage.error(t('login.required', { field: t('modelProviders.form.apiKey') }))
    return
  }
  if (form.id && endpointsChanged.value) {
    if (!apiKey || apiKey.includes('•')) {
      ElMessage.error(t('modelProviders.form.apiKeyRequiredOnEndpointChange'))
      return
    }
    if (Object.values(form.extra_headers).some(value => value.includes('•'))) {
      ElMessage.error(t('modelProviders.form.extraHeadersReenter'))
      return
    }
  }

  saving.value = true
  try {
    if (form.id) {
      const body: ModelProviderPatch = {
        slug,
        display_name: displayName,
        endpoints,
        extra_headers: { ...form.extra_headers },
        models,
        is_active: form.is_active,
        version: form.version,
      }
      if (apiKey) body.api_key = apiKey
      await modelProviders.update(form.id, body)
      ElMessage.success(t('modelProviders.messages.updated'))
    } else {
      const body: ModelProviderIn = {
        slug,
        display_name: displayName,
        endpoints,
        api_key: apiKey,
        extra_headers: { ...form.extra_headers },
        models,
        is_active: form.is_active,
      }
      await modelProviders.create(body)
      ElMessage.success(t('modelProviders.messages.created'))
    }
    dialogVisible.value = false
    await load()
  } catch (error) {
    // 乐观锁冲突：关闭旧表单并重载最新数据；其它 409（slug 重复、仍有绑定）保留表单并显示后端原话。
    if (isVersionConflict(error)) {
      ElMessage.warning(t('common.conflict'))
      dialogVisible.value = false
      await load()
    } else {
      ElMessage.error(errorMessage(error))
    }
  } finally {
    saving.value = false
  }
}

async function removeProvider(row: ModelProviderOut) {
  try {
    await ElMessageBox.confirm(
      t('modelProviders.deleteConfirm', { name: row.display_name || row.slug }),
      t('common.delete'),
      { type: 'warning', confirmButtonText: t('common.confirm'), cancelButtonText: t('common.cancel') },
    )
  } catch {
    return
  }
  try {
    await modelProviders.remove(row.id)
    ElMessage.success(t('common.deleted'))
    await load()
  } catch (error) {
    // 绑定时后端回 409「仍有运行时实例绑定该供应商」，直接显示原话。
    ElMessage.error(errorMessage(error))
  }
}

const testVisible = ref(false)
const testProvider = ref<ModelProviderOut | null>(null)
const testProtocol = ref<ProviderProtocol>('anthropic')
const testModel = ref('')
const testing = ref(false)
const testResult = ref<ProviderTestOut | null>(null)
const testProtocols = computed<ProviderProtocol[]>(() => {
  const provider = testProvider.value
  return provider ? PROTOCOLS.filter(protocol => !!provider.endpoints[protocol]) : []
})
const canRunTest = computed(() => !testing.value && !!testProtocol.value && !!testModel.value)

function openTest(row: ModelProviderOut) {
  testProvider.value = row
  testProtocol.value = PROTOCOLS.find(protocol => !!row.endpoints[protocol]) ?? 'anthropic'
  testModel.value = row.models[0]?.id ?? ''
  testResult.value = null
  testVisible.value = true
}

async function runTest() {
  const provider = testProvider.value
  if (!provider || testing.value) return
  testing.value = true
  testResult.value = null
  try {
    testResult.value = await modelProviders.test(provider.id, {
      protocol: testProtocol.value,
      model_id: testModel.value || null,
    })
  } catch (error) {
    ElMessage.error(errorMessage(error))
  } finally {
    testing.value = false
  }
}

onMounted(load)

defineExpose({
  rows, form, dialogVisible, saving, editingBound, openCreate, openEdit, addModel, removeModel,
  submitForm, removeProvider, isBound, testVisible, testProvider, testProtocol, testModel,
  testResult, testProtocols, canRunTest, openTest, runTest, load,
})
</script>

<template>
  <div class="model-providers-view">
    <header class="page-header">
      <div>
        <h2>{{ t('modelProviders.title') }}</h2>
        <p class="cm-page-intro">
          {{ t('modelProviders.intro') }}
        </p>
      </div>
      <el-button
        type="primary"
        data-test="create-provider"
        @click="openCreate"
      >
        {{ t('modelProviders.create') }}
      </el-button>
    </header>

    <LoadState
      :error="loadError"
      @retry="load"
    />

    <div class="table-scroll">
      <el-table
        v-loading="loading"
        :data="rows"
        row-key="id"
        class="provider-table cm-list"
        :empty-text="t('modelProviders.empty')"
      >
        <el-table-column
          :label="t('modelProviders.column.slug')"
          min-width="120"
        >
          <template #default="{ row }: { row: ModelProviderOut }">
            <code data-test="provider-slug-cell">{{ row.slug }}</code>
          </template>
        </el-table-column>
        <el-table-column
          :label="t('modelProviders.column.displayName')"
          min-width="150"
        >
          <template #default="{ row }: { row: ModelProviderOut }">
            <strong>{{ row.display_name }}</strong>
          </template>
        </el-table-column>
        <el-table-column
          :label="t('modelProviders.column.protocols')"
          min-width="190"
        >
          <template #default="{ row }: { row: ModelProviderOut }">
            <div class="tag-list">
              <el-tag
                v-for="protocol in PROTOCOLS.filter(p => !!row.endpoints[p])"
                :key="protocol"
                size="small"
                type="info"
              >
                {{ protocolLabel(protocol) }}
              </el-tag>
            </div>
          </template>
        </el-table-column>
        <el-table-column
          :label="t('modelProviders.column.models')"
          width="110"
        >
          <template #default="{ row }: { row: ModelProviderOut }">
            <span
              v-if="row.models.length"
              :title="row.models.map(m => m.id).join(', ')"
            >{{ t('modelProviders.modelsCount', { n: row.models.length }) }}</span>
            <span
              v-else
              class="muted"
            >{{ t('modelProviders.noModels') }}</span>
          </template>
        </el-table-column>
        <el-table-column
          :label="t('modelProviders.column.status')"
          width="100"
        >
          <template #default="{ row }: { row: ModelProviderOut }">
            <el-tag
              size="small"
              :type="row.is_active ? 'success' : 'info'"
            >
              {{ row.is_active ? t('common.enabled') : t('common.disabled') }}
            </el-tag>
          </template>
        </el-table-column>
        <el-table-column
          :label="t('modelProviders.column.apiKey')"
          min-width="150"
        >
          <template #default="{ row }: { row: ModelProviderOut }">
            <code>{{ row.api_key_masked }}</code>
          </template>
        </el-table-column>
        <el-table-column
          :label="t('modelProviders.column.updatedAt')"
          width="170"
        >
          <template #default="{ row }: { row: ModelProviderOut }">
            <span class="muted">{{ formatDateTime(row.updated_at) }}</span>
          </template>
        </el-table-column>
        <el-table-column
          :label="t('modelProviders.column.actions')"
          width="230"
          fixed="right"
        >
          <template #default="{ row }: { row: ModelProviderOut }">
            <div class="row-actions">
              <el-button
                link
                type="primary"
                data-test="test-provider"
                @click="openTest(row)"
              >
                {{ t('modelProviders.test') }}
              </el-button>
              <el-button
                link
                type="primary"
                data-test="edit-provider"
                @click="openEdit(row)"
              >
                {{ t('common.edit') }}
              </el-button>
              <el-button
                link
                type="danger"
                data-test="delete-provider"
                @click="removeProvider(row)"
              >
                {{ t('common.delete') }}
              </el-button>
            </div>
          </template>
        </el-table-column>
      </el-table>
    </div>

    <el-dialog
      v-model="dialogVisible"
      :title="form.id ? t('modelProviders.edit') : t('modelProviders.create')"
      width="min(760px, 96vw)"
      :close-on-click-modal="false"
      destroy-on-close
    >
      <el-form
        label-position="top"
        @submit.prevent="submitForm"
      >
        <div class="form-grid">
          <el-form-item
            :label="t('modelProviders.form.slug')"
            required
          >
            <el-input
              v-model="form.slug"
              data-test="provider-slug"
              :disabled="saving || (!!form.id && editingBound)"
              maxlength="50"
              autocomplete="off"
            />
            <p class="field-hint">
              {{ !!form.id && editingBound ? t('modelProviders.form.slugBoundHint') : t('modelProviders.form.slugHint') }}
            </p>
          </el-form-item>
          <el-form-item
            :label="t('modelProviders.form.displayName')"
            required
          >
            <el-input
              v-model="form.display_name"
              data-test="provider-display-name"
              :disabled="saving"
              maxlength="200"
            />
          </el-form-item>
        </div>

        <el-form-item
          :label="t('modelProviders.form.endpoints')"
          required
        >
          <div class="endpoint-grid">
            <div
              v-for="protocol in PROTOCOLS"
              :key="protocol"
              class="endpoint-row"
              :data-test="'provider-endpoint-' + protocol"
            >
              <span class="endpoint-label">{{ protocolLabel(protocol) }}</span>
              <el-input
                v-model="form.endpoints[protocol]"
                :disabled="saving"
                placeholder="https://api.example.com/v1"
                autocomplete="off"
              />
            </div>
          </div>
          <p class="field-hint">
            {{ t('modelProviders.form.endpointsHint') }}
          </p>
          <p
            v-if="endpointsChanged"
            class="field-hint"
            data-test="endpoint-change-warning"
          >
            {{ t('modelProviders.form.endpointsChangedHint') }}
          </p>
        </el-form-item>

        <el-form-item :label="t('modelProviders.form.apiKey')">
          <el-input
            v-model="form.api_key"
            data-test="provider-api-key"
            type="password"
            show-password
            autocomplete="new-password"
            :disabled="saving"
            :placeholder="form.id
              ? t('modelProviders.form.apiKeyPlaceholderEdit', { masked: editingRow?.api_key_masked ?? '' })
              : t('modelProviders.form.apiKeyPlaceholderCreate')"
          />
          <p class="field-hint">
            {{ t('modelProviders.form.apiKeyHint') }}
          </p>
        </el-form-item>

        <el-form-item :label="t('modelProviders.form.extraHeaders')">
          <div
            class="full-width"
            data-test="provider-extra-headers"
          >
            <EnvVarsEditor
              v-model="form.extra_headers"
              @invalid="onExtraHeadersInvalid"
            />
          </div>
          <p class="field-hint">
            {{ t('modelProviders.form.extraHeadersHint') }}
          </p>
        </el-form-item>

        <el-form-item :label="t('modelProviders.form.models')">
          <div class="models-editor">
            <p
              v-if="!form.models.length"
              class="muted"
            >
              {{ t('modelProviders.form.noModels') }}
            </p>
            <div
              v-for="(model, index) in form.models"
              :key="index"
              class="model-row"
            >
              <div
                class="model-cell"
                :data-test="'provider-model-id-' + index"
              >
                <el-input
                  v-model="model.id"
                  :disabled="saving"
                  :placeholder="t('modelProviders.form.modelId')"
                />
              </div>
              <div
                class="model-cell"
                :data-test="'provider-model-name-' + index"
              >
                <el-input
                  v-model="model.display_name"
                  :disabled="saving"
                  :placeholder="t('modelProviders.form.modelDisplayName')"
                />
              </div>
              <el-checkbox
                v-model="model.supports_xhigh"
                :disabled="saving"
              >
                {{ t('modelProviders.form.supportsXhigh') }}
              </el-checkbox>
              <el-checkbox
                v-model="model.supports_max"
                :disabled="saving"
              >
                {{ t('modelProviders.form.supportsMax') }}
              </el-checkbox>
              <el-button
                type="danger"
                plain
                size="small"
                :disabled="saving"
                :data-test="'provider-model-remove-' + index"
                @click="removeModel(index)"
              >
                {{ t('common.delete') }}
              </el-button>
            </div>
            <el-button
              size="small"
              data-test="provider-add-model"
              :disabled="saving"
              @click="addModel"
            >
              {{ t('modelProviders.form.addModel') }}
            </el-button>
          </div>
          <p class="field-hint">
            {{ t('modelProviders.form.modelsHint') }}
          </p>
        </el-form-item>

        <el-form-item :label="t('modelProviders.form.active')">
          <el-switch
            v-model="form.is_active"
            data-test="provider-active"
            :disabled="saving"
          />
          <p class="field-hint">
            {{ t('modelProviders.form.activeHint') }}
          </p>
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button
          :disabled="saving"
          @click="dialogVisible = false"
        >
          {{ t('common.cancel') }}
        </el-button>
        <el-button
          type="primary"
          data-test="provider-save"
          :loading="saving"
          @click="submitForm"
        >
          {{ t('common.save') }}
        </el-button>
      </template>
    </el-dialog>

    <el-dialog
      v-model="testVisible"
      :title="t('modelProviders.testDialog.title', { name: testProvider?.display_name ?? '' })"
      width="min(540px, 95vw)"
      destroy-on-close
    >
      <el-form label-position="top">
        <el-form-item :label="t('modelProviders.testDialog.protocol')">
          <el-select
            v-model="testProtocol"
            data-test="test-protocol"
            :disabled="testing"
          >
            <el-option
              v-for="protocol in testProtocols"
              :key="protocol"
              :label="protocolLabel(protocol)"
              :value="protocol"
            />
          </el-select>
        </el-form-item>
        <el-form-item :label="t('modelProviders.testDialog.model')">
          <el-select
            v-model="testModel"
            data-test="test-model"
            :disabled="testing || !testProvider?.models.length"
          >
            <el-option
              v-for="model in testProvider?.models ?? []"
              :key="model.id"
              :label="model.display_name ? `${model.display_name} (${model.id})` : model.id"
              :value="model.id"
            />
          </el-select>
          <p
            v-if="!testProvider?.models.length"
            class="field-hint"
          >
            {{ t('modelProviders.testDialog.noModels') }}
          </p>
        </el-form-item>
      </el-form>
      <el-button
        type="primary"
        data-test="test-run"
        :loading="testing"
        :disabled="!canRunTest"
        @click="runTest"
      >
        {{ testing ? t('modelProviders.testDialog.running') : t('modelProviders.testDialog.run') }}
      </el-button>
      <div
        v-if="testResult"
        class="test-result"
        data-test="test-result"
        :data-ok="String(testResult.ok)"
      >
        <el-alert
          :type="testResult.ok ? 'success' : 'error'"
          :closable="false"
          :title="testResult.ok ? t('modelProviders.testDialog.ok') : t('modelProviders.testDialog.failed')"
        />
        <dl class="result-list">
          <div>
            <dt>{{ t('modelProviders.testDialog.latency') }}</dt>
            <dd>{{ t('modelProviders.testDialog.latencyValue', { ms: testResult.latency_ms }) }}</dd>
          </div>
          <div>
            <dt>{{ t('modelProviders.testDialog.statusCode') }}</dt>
            <dd>{{ testResult.status_code ?? t('modelProviders.testDialog.noStatusCode') }}</dd>
          </div>
          <div>
            <dt>{{ t('modelProviders.testDialog.message') }}</dt>
            <dd>{{ testResult.message || '—' }}</dd>
          </div>
        </dl>
      </div>
    </el-dialog>
  </div>
</template>

<style scoped>
.page-header { display: flex; align-items: flex-start; justify-content: space-between; gap: 16px; margin-bottom: 20px; }
.page-header h2 { margin: 0 0 8px; }
.table-scroll { overflow-x: auto; }
.tag-list, .row-actions { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; }
.row-actions .el-button { margin: 0; }
.muted { color: var(--el-text-color-secondary); font-size: 12px; }
.form-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 0 16px; }
.endpoint-grid { display: flex; flex-direction: column; gap: 8px; width: 100%; }
.endpoint-row { display: grid; grid-template-columns: 180px minmax(0, 1fr); align-items: center; gap: 10px; }
.endpoint-label { color: var(--el-text-color-secondary); font-size: 13px; }
.full-width { width: 100%; }
.field-hint { width: 100%; margin: 6px 0 0; color: var(--el-text-color-secondary); font-size: 12px; line-height: 1.6; }
.models-editor { display: flex; flex-direction: column; gap: 8px; width: 100%; }
.model-row { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }
.model-cell { flex: 1 1 180px; min-width: 0; }
.test-result { display: flex; flex-direction: column; gap: 10px; margin-top: 16px; }
.result-list { display: flex; flex-direction: column; gap: 6px; margin: 0; font-size: 13px; }
.result-list > div { display: grid; grid-template-columns: 110px minmax(0, 1fr); gap: 8px; }
.result-list dt { color: var(--el-text-color-secondary); }
.result-list dd { margin: 0; overflow-wrap: anywhere; }
@media (max-width: 640px) {
  .page-header { flex-direction: column; }
  .form-grid { grid-template-columns: 1fr; }
  .endpoint-row { grid-template-columns: 1fr; gap: 4px; }
}
</style>
