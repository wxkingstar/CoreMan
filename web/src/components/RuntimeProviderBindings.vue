<script setup lang="ts">
import { computed, reactive, ref, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import { ElMessage, ElMessageBox } from 'element-plus'
import { providerBindings } from '@/api/modelProviders'
import type {
  ModelProviderOut,
  ProviderBindingSummary,
  ProviderProtocol,
  RelayOut,
} from '@/api/types'
import type { RuntimeNode } from '@/api/runtimeNodes'
import { errorMessage } from '@/utils/errors'
import { compatibleProtocols, providerLabel } from '@/utils/models'

/** 运行时实例 ↔ 外部模型供应商绑定区块；父组件只对管理员渲染。 */
const props = defineProps<{
  backend: RelayOut
  node: RuntimeNode
  providers: ModelProviderOut[]
}>()
const emit = defineEmits<{ changed: [] }>()
const { t } = useI18n()

const protocolLabel = (protocol: string) => t(`modelProviders.protocols.${protocol}`)

const bindings = ref<ProviderBindingSummary[]>([...(props.backend.provider_bindings ?? [])])
watch(() => props.backend.provider_bindings, (value) => {
  bindings.value = [...(value ?? [])]
}, { deep: true })
watch(() => props.backend.id, () => {
  bindings.value = [...(props.backend.provider_bindings ?? [])]
})

const allowSubscription = ref(props.backend.allow_subscription_models !== false)
watch(() => props.backend.allow_subscription_models, (value) => {
  allowSubscription.value = value !== false
})

const backendUnsupported = computed(() => props.backend.model_provider === 'antigravity')
const assistantUnsupported = computed(() => {
  if (props.backend.assistant_pool || props.backend.assistant_sandbox) return true
  // 助理池节点上的任何实例都不能绑定外部供应商；节点的其它实例也会在列表里。
  if ((props.node.backends ?? []).some(item => item.assistant_pool || item.assistant_sandbox)) return true
  return Object.values(props.node.capabilities ?? {}).some(
    cap => (cap as unknown as Record<string, unknown>).assistant_sandbox_v1 === true,
  )
})
const supported = computed(() => props.node.capabilities[props.backend.model_provider]?.custom_provider_v1 === true)
const blockedReason = computed<'unsupportedBackend' | 'assistantUnsupported' | 'upgradeRequired' | ''>(() => {
  if (backendUnsupported.value) return 'unsupportedBackend'
  if (assistantUnsupported.value) return 'assistantUnsupported'
  if (!supported.value) return 'upgradeRequired'
  return ''
})
const canEditBindings = computed(() => !blockedReason.value)

function bindingStatus(binding: ProviderBindingSummary): { type: 'success' | 'info' | 'warning'; label: string } {
  if (!binding.is_active) return { type: 'info', label: t('runtimeBindings.status.inactive') }
  if (!binding.provider_active) return { type: 'warning', label: t('runtimeBindings.status.providerInactive') }
  return { type: 'success', label: t('runtimeBindings.status.active') }
}

const subscriptionBusy = ref(false)
async function toggleSubscription(value: boolean | string | number) {
  const next = Boolean(value)
  if (subscriptionBusy.value) return
  subscriptionBusy.value = true
  try {
    const relay = await providerBindings.setSubscriptionModels(props.backend.id, next)
    allowSubscription.value = relay?.allow_subscription_models !== undefined
      ? relay.allow_subscription_models !== false
      : next
    ElMessage.success(t('runtimeBindings.subscriptionUpdated'))
    emit('changed')
  } catch (error) {
    ElMessage.error(errorMessage(error))
    allowSubscription.value = props.backend.allow_subscription_models !== false
  } finally {
    subscriptionBusy.value = false
  }
}

interface BindingForm {
  id: string | null
  provider_id: string
  protocol: string
  allowed_models: string[]
  is_active: boolean
}

const dialogVisible = ref(false)
const saving = ref(false)
const form = reactive<BindingForm>({ id: null, provider_id: '', protocol: '', allowed_models: [], is_active: true })

const providerOptions = computed(() => props.providers.filter(
  provider => provider.is_active || provider.id === form.provider_id,
))
const selectedProvider = computed(() => props.providers.find(provider => provider.id === form.provider_id) ?? null)
const protocolOptions = computed<ProviderProtocol[]>(() => selectedProvider.value
  ? compatibleProtocols(props.backend.model_provider, selectedProvider.value.endpoints)
  : [])
const modelOptions = computed(() => selectedProvider.value?.models ?? [])
const canSave = computed(() => !!form.provider_id && !!form.protocol && form.allowed_models.length > 0 && !saving.value)
const boundProviderIds = computed(() => new Set(bindings.value.map(binding => binding.provider_id)))
function isProviderDisabled(providerId: string) {
  return !form.id && boundProviderIds.value.has(providerId)
}

function onProviderChange() {
  const provider = selectedProvider.value
  if (!provider) {
    form.protocol = ''
    form.allowed_models = []
    return
  }
  const protocols = compatibleProtocols(props.backend.model_provider, provider.endpoints)
  if (!protocols.includes(form.protocol as ProviderProtocol)) form.protocol = protocols[0] ?? ''
  // 新建绑定默认放行该供应商的全部模型；编辑时只保留仍存在的模型。
  const known = new Set(provider.models.map(model => model.id))
  form.allowed_models = form.id
    ? form.allowed_models.filter(id => known.has(id))
    : provider.models.map(model => model.id)
}

function openCreate() {
  if (!canEditBindings.value) return
  Object.assign(form, { id: null, provider_id: '', protocol: '', allowed_models: [], is_active: true })
  dialogVisible.value = true
}

function openEdit(binding: ProviderBindingSummary) {
  if (!canEditBindings.value) return
  const provider = props.providers.find(item => item.id === binding.provider_id) ?? null
  const protocols = provider ? compatibleProtocols(props.backend.model_provider, provider.endpoints) : []
  Object.assign(form, {
    id: binding.id,
    provider_id: binding.provider_id,
    protocol: protocols.includes(binding.protocol as ProviderProtocol) ? binding.protocol : (protocols[0] ?? binding.protocol),
    allowed_models: [...binding.allowed_models],
    is_active: binding.is_active,
  })
  dialogVisible.value = true
}

async function saveBinding() {
  if (saving.value) return
  if (!form.provider_id) {
    ElMessage.error(t('login.required', { field: t('runtimeBindings.provider') }))
    return
  }
  if (!form.protocol) {
    ElMessage.error(t('login.required', { field: t('runtimeBindings.protocol') }))
    return
  }
  if (!form.allowed_models.length) {
    ElMessage.error(t('runtimeBindings.allowedModelsRequired'))
    return
  }
  saving.value = true
  try {
    if (form.id) {
      const saved = await providerBindings.update(props.backend.id, form.id, {
        protocol: form.protocol,
        allowed_models: [...form.allowed_models],
        is_active: form.is_active,
      })
      bindings.value = bindings.value.map(item => item.id === saved.id ? saved : item)
      ElMessage.success(t('runtimeBindings.messages.updated'))
    } else {
      const saved = await providerBindings.create(props.backend.id, {
        provider_id: form.provider_id,
        protocol: form.protocol,
        allowed_models: [...form.allowed_models],
        is_active: form.is_active,
      })
      bindings.value = [...bindings.value, saved]
      ElMessage.success(t('runtimeBindings.messages.created'))
    }
    dialogVisible.value = false
    emit('changed')
  } catch (error) {
    ElMessage.error(errorMessage(error))
  } finally {
    saving.value = false
  }
}

async function removeBinding(binding: ProviderBindingSummary) {
  const name = binding.provider_display_name || binding.provider_slug || binding.provider_id
  try {
    await ElMessageBox.confirm(
      t('runtimeBindings.removeConfirm', { name }),
      t('runtimeBindings.remove'),
      { type: 'warning', confirmButtonText: t('common.confirm'), cancelButtonText: t('common.cancel') },
    )
  } catch {
    return
  }
  try {
    await providerBindings.remove(props.backend.id, binding.id)
    bindings.value = bindings.value.filter(item => item.id !== binding.id)
    ElMessage.success(t('runtimeBindings.messages.removed'))
    emit('changed')
  } catch (error) {
    ElMessage.error(errorMessage(error))
  }
}

defineExpose({
  bindings, allowSubscription, blockedReason, canEditBindings, backendUnsupported, assistantUnsupported,
  dialogVisible, form, providerOptions, selectedProvider, protocolOptions, modelOptions, canSave,
  boundProviderIds, isProviderDisabled, onProviderChange, openCreate, openEdit, saveBinding, removeBinding,
  toggleSubscription, bindingStatus,
})
</script>

<template>
  <div
    class="provider-bindings"
    data-test="provider-bindings"
  >
    <div class="bindings-head">
      <strong>{{ t('runtimeBindings.title') }}</strong>
      <el-button
        v-if="!blockedReason"
        size="small"
        data-test="binding-add"
        @click="openCreate"
      >
        {{ t('runtimeBindings.add') }}
      </el-button>
      <el-button
        v-else
        size="small"
        data-test="binding-add"
        disabled
      >
        {{ t('runtimeBindings.add') }}
      </el-button>
    </div>

    <p
      v-if="backendUnsupported"
      class="muted"
      data-test="bindings-unsupported"
    >
      {{ t('runtimeBindings.unsupportedBackend') }}
    </p>
    <p
      v-else-if="assistantUnsupported"
      class="muted"
      data-test="bindings-assistant-unsupported"
    >
      {{ t('runtimeBindings.assistantUnsupported') }}
    </p>
    <el-alert
      v-else-if="!supported"
      type="warning"
      :closable="false"
      data-test="bindings-upgrade"
      :title="t('runtimeBindings.upgradeRequired')"
    />

    <template v-if="!backendUnsupported && !assistantUnsupported">
      <div class="subscription-row">
        <el-switch
          :model-value="allowSubscription"
          :loading="subscriptionBusy"
          :disabled="!supported"
          data-test="allow-subscription"
          @change="toggleSubscription"
        />
        <div class="subscription-text">
          <span>{{ t('runtimeBindings.subscriptionModels') }}</span>
          <small class="muted">{{ t('runtimeBindings.subscriptionModelsHint') }}</small>
        </div>
      </div>
    </template>

    <p
      v-if="!bindings.length && !blockedReason"
      class="muted"
      data-test="bindings-empty"
    >
      {{ t('runtimeBindings.empty') }}
    </p>

    <div
      v-for="binding in bindings"
      :key="binding.id"
      class="binding-row"
      :data-test="'binding-' + binding.id"
    >
      <div class="binding-main">
        <strong>{{ binding.provider_display_name || binding.provider_slug || binding.provider_id }}</strong>
        <code
          v-if="binding.provider_slug"
          class="muted"
        >{{ binding.provider_slug }}</code>
        <el-tag
          size="small"
          type="info"
        >
          {{ protocolLabel(binding.protocol) }}
        </el-tag>
        <el-tag
          size="small"
          :type="bindingStatus(binding).type"
        >
          {{ bindingStatus(binding).label }}
        </el-tag>
      </div>
      <div class="binding-models muted">
        {{ t('runtimeBindings.allowedModels') }}: {{ binding.allowed_models.join(', ') || t('runtimeBindings.noModels') }}
      </div>
      <div class="binding-actions">
        <el-button
          link
          type="primary"
          size="small"
          :disabled="!canEditBindings"
          data-test="binding-edit"
          @click="openEdit(binding)"
        >
          {{ t('runtimeBindings.edit') }}
        </el-button>
        <el-button
          link
          type="danger"
          size="small"
          :disabled="backendUnsupported || assistantUnsupported"
          data-test="binding-remove"
          @click="removeBinding(binding)"
        >
          {{ t('runtimeBindings.remove') }}
        </el-button>
      </div>
    </div>

    <el-dialog
      v-model="dialogVisible"
      :title="form.id ? t('runtimeBindings.edit') : t('runtimeBindings.add')"
      width="min(560px, 95vw)"
      :close-on-click-modal="false"
      destroy-on-close
    >
      <el-form
        label-position="top"
        @submit.prevent="saveBinding"
      >
        <el-form-item
          :label="t('runtimeBindings.provider')"
          required
        >
          <el-select
            v-model="form.provider_id"
            data-test="binding-provider"
            :disabled="!!form.id || saving"
            :placeholder="t('runtimeBindings.providerPlaceholder')"
            @change="onProviderChange"
          >
            <el-option
              v-for="provider in providerOptions"
              :key="provider.id"
              :label="`${provider.display_name} (${provider.slug})`"
              :value="provider.id"
              :disabled="isProviderDisabled(provider.id)"
            />
          </el-select>
          <p
            v-if="!providerOptions.length"
            class="field-hint"
          >
            {{ t('runtimeBindings.noProviders') }}
          </p>
        </el-form-item>

        <el-form-item
          :label="t('runtimeBindings.protocol')"
          required
        >
          <el-select
            v-model="form.protocol"
            data-test="binding-protocol"
            :disabled="saving || !form.provider_id"
          >
            <el-option
              v-for="protocol in protocolOptions"
              :key="protocol"
              :label="protocolLabel(protocol)"
              :value="protocol"
            />
          </el-select>
          <p
            v-if="selectedProvider && !protocolOptions.length"
            class="field-hint"
          >
            {{ t('runtimeBindings.noCompatibleProtocols', { backend: providerLabel(backend.model_provider) }) }}
          </p>
        </el-form-item>

        <el-form-item
          :label="t('runtimeBindings.allowedModels')"
          required
        >
          <el-checkbox-group
            v-model="form.allowed_models"
            class="models-checkboxes"
          >
            <el-checkbox
              v-for="model in modelOptions"
              :key="model.id"
              :value="model.id"
              :disabled="saving"
              :data-test="'binding-model-' + model.id"
            >
              {{ model.display_name ? `${model.display_name} (${model.id})` : model.id }}
            </el-checkbox>
          </el-checkbox-group>
          <p class="field-hint">
            {{ t('runtimeBindings.allowedModelsHint') }}
          </p>
        </el-form-item>

        <el-form-item :label="t('runtimeBindings.bindingActive')">
          <el-switch
            v-model="form.is_active"
            data-test="binding-active"
            :disabled="saving"
          />
          <p class="field-hint">
            {{ t('runtimeBindings.bindingActiveHint') }}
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
          data-test="binding-save"
          :loading="saving"
          :disabled="!canSave"
          @click="saveBinding"
        >
          {{ t('common.save') }}
        </el-button>
      </template>
    </el-dialog>
  </div>
</template>

<style scoped>
.provider-bindings { width: 100%; margin-top: 10px; padding: 12px 14px; border: 1px solid var(--el-border-color-lighter); border-radius: 6px; }
.bindings-head { display: flex; align-items: center; justify-content: space-between; gap: 8px; margin-bottom: 8px; }
.muted { color: var(--el-text-color-secondary); font-size: 12px; }
.subscription-row { display: flex; align-items: flex-start; gap: 10px; margin: 8px 0; }
.subscription-text { display: flex; flex-direction: column; gap: 2px; }
.binding-row { display: flex; flex-wrap: wrap; align-items: center; gap: 8px 12px; padding: 10px 0; border-top: 1px solid var(--el-border-color-lighter); }
.binding-main { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; }
.binding-models { flex: 1 1 220px; overflow-wrap: anywhere; }
.binding-actions { display: flex; gap: 6px; }
.binding-actions .el-button { margin: 0; }
.models-checkboxes { display: flex; flex-direction: column; align-items: flex-start; gap: 4px; }
.field-hint { width: 100%; margin: 6px 0 0; color: var(--el-text-color-secondary); font-size: 12px; line-height: 1.6; }
</style>
