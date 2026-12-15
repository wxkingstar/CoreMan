<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { useI18n } from 'vue-i18n'
import { useRouter } from 'vue-router'
import { ElMessage, ElMessageBox } from 'element-plus'
import { onboarding, type OnboardingStatus } from '@/api/onboarding'
import { runtimeNodes } from '@/api/runtimeNodes'
import { bots, catalog, relays, settings as settingsApi } from '@/api/admin'
import { ApiError } from '@/api/client'
import type { BotIn, Platform, SettingsDefaults } from '@/api/types'
import type { FeishuRegistration } from '@/api/feishuApps'
import type { WecomProvision } from '@/api/wecomBots'
import FeishuRegistrationDialog from '@/components/feishuApp/FeishuRegistrationDialog.vue'
import WecomProvisionDialog from '@/components/wecomBot/WecomProvisionDialog.vue'
import SetupAddressStep from '@/components/onboarding/SetupAddressStep.vue'
import SetupMessageStep from '@/components/onboarding/SetupMessageStep.vue'
import SetupRuntimeStep from '@/components/onboarding/SetupRuntimeStep.vue'
import LoadState from '@/components/LoadState.vue'
import { useAuthStore } from '@/stores/auth'
import { emptyBotForm } from '@/utils/botDefaults'
import { makeBotKey, suffixedBotKey } from '@/utils/botKey'
import { fitEffort, supportedEfforts } from '@/utils/effort'
import { errorMessage } from '@/utils/errors'

const { t } = useI18n()
const router = useRouter()
const auth = useAuthStore()
const status = ref<OnboardingStatus | null>(null)
/** 最近一次读引导进度失败的原因；下一次读到后清空。 */
const loadError = ref('')
/** 一次都没读到进度时不显示各步：没读到不等于没做，各步却都会被标成未完成。 */
const showSteps = computed(() => !!status.value || !loadError.value)
/** 每次轮询刷新的当前时间：各步「超过 N 分钟」类提示据此重新计算。 */
const now = ref(Date.now())
let timer: ReturnType<typeof setInterval> | undefined
let fetching = false

const ONE_MINUTE = 60 * 1000

async function refresh() {
  if (fetching) return
  fetching = true
  try {
    status.value = await onboarding.status()
    loadError.value = ''
    now.value = Date.now()
    if (allDone.value && timer) { clearInterval(timer); timer = undefined }
  } catch (e) {
    loadError.value = errorMessage(e)
  } finally {
    fetching = false
  }
}

const runtimeDone = computed(() => !!status.value?.steps.runtime.done)
const botDone = computed(() => !!status.value?.steps.bot.done)
const firstDone = computed(() => !!status.value?.steps.first_message.done)
const allDone = computed(() => runtimeDone.value && botDone.value && firstDone.value)

// 第 3 步：扫码创建第一个 AI 员工
const platform = ref<Platform>('feishu')
const botName = ref('')
const defaults = ref<SettingsDefaults | null>(null)
const wecomEnabled = computed(() => defaults.value?.wecom_qr_provisioning_enabled === true)
const payload = ref<BotIn | null>(null)
const feishuVisible = ref(false)
const wecomVisible = ref(false)
const preparing = ref(false)
const creating = ref(false)
const createdAt = ref<number | null>(null)
const createdPlatform = ref<Platform | null>(null)
/** 已创建过（等长连接建立中）或正在创建时不能再扫码，免得重复建应用和员工。 */
const canCreate = computed(() => runtimeDone.value && !creating.value && createdAt.value === null)
const statusBot = computed(() => status.value?.steps.bot.bot ?? null)
const connectFailed = computed(() => !botDone.value && createdAt.value !== null && now.value - createdAt.value > ONE_MINUTE)

/** 找一个在线、有就绪 CLI 的节点上可用的后端，按新建表单（BotForm selectRelay）的拼法组装员工配置。 */
async function buildPayload(name: string): Promise<BotIn | null> {
  const node = (await runtimeNodes.list()).find(n =>
    n.online && Object.values(n.capabilities).some(c => c.installed && c.login === 'ready'))
  if (!node) return null
  const relay = (await relays.list({ is_active: true, per_page: 200 })).items.find(r =>
    r.runtime_node_id === node.id && r.unavailable_reason === null && r.effective_models.length > 0)
  if (!relay) return null
  const [models, catalogRows] = await Promise.all([relays.models(relay.id), catalog.list()])
  // 与新建表单一致：平台默认模型在这个后端可用就用它，否则用后端默认；详细度、思考档位取平台默认，档位按模型降档。
  const d = defaults.value
  const model = d?.default_model && models.models.includes(d.default_model) ? d.default_model : models.default ?? models.models[0] ?? ''
  const form = emptyBotForm(auth.user)
  const botKey = makeBotKey(name)
  return {
    ...form,
    platform: platform.value,
    name,
    bot_key: botKey,
    relay_server_id: relay.id,
    model,
    verbosity_level: d?.default_verbosity_level ?? form.verbosity_level,
    effort_level: d?.default_effort_level ? fitEffort(d.default_effort_level, supportedEfforts(model, catalogRows)) : form.effort_level,
    working_dir: `${node.workspace_root}/${botKey}`,
    // 凭证由扫码会话交付给后端，表单里不带。
    credentials: {},
  }
}

function withBotKey(p: BotIn, botKey: string): BotIn {
  return { ...p, bot_key: botKey, working_dir: `${p.working_dir.slice(0, p.working_dir.lastIndexOf('/'))}/${botKey}` }
}

async function startScan() {
  const name = botName.value.trim()
  if (!name) {
    ElMessage.error(t('login.required', { field: t('onboarding.bot.name') }))
    return
  }
  if (preparing.value || creating.value || createdAt.value !== null) return
  preparing.value = true
  try {
    let next = await buildPayload(name)
    if (!next) {
      ElMessage.warning(t('onboarding.bot.noRuntime'))
      return
    }
    // 先确认配置可用再扫码，避免飞书或企业微信侧留下用不上的应用。
    try {
      await bots.validate(next)
    } catch (e) {
      // 标识（或由它拼出的工作目录）已被占用：加 4 位随机后缀再试一次。
      if (!(e instanceof ApiError && e.status === 409)) throw e
      next = withBotKey(next, suffixedBotKey(name))
      await bots.validate(next)
    }
    payload.value = next
    if (next.platform === 'wecom') wecomVisible.value = true
    else feishuVisible.value = true
  } catch (e) {
    ElMessage.error(errorMessage(e))
  } finally {
    preparing.value = false
  }
}

async function createBot(extra: { feishu_registration_id: string } | { wecom_provision_id: string }) {
  if (!payload.value) return
  creating.value = true
  try {
    await bots.create({ ...payload.value, credentials: {}, ...extra })
    createdAt.value = Date.now()
    createdPlatform.value = payload.value.platform
    void refresh()
  } catch (e) {
    ElMessage.error(errorMessage(e))
  } finally {
    creating.value = false
    feishuVisible.value = false
    wecomVisible.value = false
  }
}
const onFeishu = (reg: FeishuRegistration) => createBot({ feishu_registration_id: reg.id })
const onWecom = (p: WecomProvision) => createBot({ wecom_provision_id: p.id })

async function finish() {
  try {
    await onboarding.complete()
    await router.push({ name: 'home' })
  } catch (e) {
    ElMessage.error(errorMessage(e))
  }
}

async function skip() {
  try {
    await ElMessageBox.confirm(t('onboarding.skipConfirm'), t('onboarding.skip'), { type: 'warning' })
  } catch {
    return
  }
  await finish()
}

onMounted(async () => {
  await refresh()
  try {
    defaults.value = await settingsApi.defaults()
  } catch {
    // 读不到平台设置时只提供飞书。
  }
  if (!allDone.value) timer = setInterval(() => { void refresh() }, 3000)
})
onBeforeUnmount(() => { if (timer) clearInterval(timer) })
</script>

<template>
  <section class="setup-view">
    <header class="setup-header">
      <div>
        <h2>{{ t('onboarding.title') }}</h2>
        <p class="muted">
          {{ t('onboarding.intro') }}
        </p>
      </div>
      <el-button
        text
        @click="skip"
      >
        {{ t('onboarding.skip') }}
      </el-button>
    </header>

    <LoadState
      v-if="loadError"
      :error="loadError"
      @retry="refresh"
    />

    <SetupAddressStep
      v-if="showSteps"
      :status="status"
    />

    <SetupRuntimeStep
      v-if="showSteps"
      :done="runtimeDone"
      :nodes="status?.steps.runtime.nodes ?? []"
      :now="now"
    />

    <el-card
      v-if="showSteps"
      class="step"
      shadow="never"
    >
      <template #header>
        <span class="step-title">3. {{ t('onboarding.bot.title') }}</span>
        <el-tag
          :type="botDone ? 'success' : 'info'"
          size="small"
        >
          {{ botDone ? t('onboarding.done') : t('onboarding.pending') }}
        </el-tag>
      </template>
      <p v-if="botDone && statusBot">
        {{ statusBot.name }}
      </p>
      <template v-else>
        <p
          v-if="!runtimeDone"
          class="muted"
        >
          {{ t('onboarding.bot.needRuntime') }}
        </p>
        <el-form
          label-position="top"
          class="inline-form"
          :disabled="!canCreate"
          @submit.prevent
        >
          <el-form-item :label="t('onboarding.bot.platform')">
            <el-radio-group v-model="platform">
              <el-radio-button value="feishu">
                {{ t('onboarding.bot.feishu') }}
              </el-radio-button>
              <el-radio-button
                value="wecom"
                :disabled="!wecomEnabled"
              >
                {{ t('onboarding.bot.wecom') }}
              </el-radio-button>
            </el-radio-group>
          </el-form-item>
          <el-form-item
            :label="t('onboarding.bot.name')"
            required
          >
            <el-input
              v-model="botName"
              :placeholder="t('onboarding.bot.namePlaceholder')"
              maxlength="100"
              data-test="bot-name"
            />
          </el-form-item>
        </el-form>
        <el-button
          type="primary"
          :disabled="!canCreate"
          :loading="preparing"
          data-test="scan-create"
          @click="startScan"
        >
          {{ t('onboarding.bot.scan') }}
        </el-button>
        <p
          v-if="createdAt !== null && !connectFailed"
          class="muted"
        >
          {{ t('onboarding.bot.connecting') }}
        </p>
        <el-alert
          v-if="connectFailed"
          type="warning"
          :closable="false"
          :title="t('onboarding.bot.connectFailed', { state: statusBot?.connection_state ?? 'disconnected' })"
        />
      </template>
      <el-alert
        v-if="createdPlatform === 'wecom'"
        type="info"
        :closable="false"
        :title="t('onboarding.bot.wecomHint')"
      />
    </el-card>

    <SetupMessageStep
      v-if="showSteps"
      :done="firstDone"
      :bot="statusBot"
      :bot-done="botDone"
      :last="status?.steps.first_message.last ?? null"
      :now="now"
    />

    <el-card
      v-if="allDone"
      class="step"
      shadow="never"
    >
      <h3>{{ t('onboarding.finish.title') }}</h3>
      <p>{{ t('onboarding.finish.next') }}</p>
      <ul>
        <li>{{ t('onboarding.finish.login') }}</li>
        <li>{{ t('onboarding.finish.group') }}</li>
        <li>{{ t('onboarding.finish.bootstrap') }}</li>
        <li v-if="status?.deployment === 'quickstart'">
          {{ t('onboarding.finish.production') }}
        </li>
      </ul>
      <el-button
        type="primary"
        data-test="finish"
        @click="finish"
      >
        {{ t('onboarding.finish.enter') }}
      </el-button>
    </el-card>

    <FeishuRegistrationDialog
      v-if="payload && payload.platform === 'feishu'"
      v-model:visible="feishuVisible"
      purpose="create"
      :preset="{ name: payload.name, description: payload.description, avatar_url: payload.avatar_url }"
      :busy="creating"
      @succeeded="onFeishu"
    />
    <WecomProvisionDialog
      v-if="payload && payload.platform === 'wecom'"
      v-model:visible="wecomVisible"
      :busy="creating"
      @succeeded="onWecom"
    />
  </section>
</template>

<style>
/* 不加 scoped：各步骤子组件（components/onboarding）共用这些样式，都限定在 .setup-view 内。 */
.setup-view { max-width: 880px; display: flex; flex-direction: column; gap: 16px; }
.setup-view .setup-header { display: flex; justify-content: space-between; align-items: flex-start; gap: 16px; }
.setup-view .setup-header h2 { margin: 0 0 4px; }
.setup-view .step .el-card__header { display: flex; align-items: center; gap: 8px; }
.setup-view .step-title { font-weight: 600; }
.setup-view .muted { color: var(--el-text-color-secondary); }
.setup-view .hint { color: var(--el-text-color-secondary); font-size: 13px; }
.setup-view .inline-form { display: flex; flex-wrap: wrap; gap: 0 16px; }
.setup-view .inline-form .el-form-item { min-width: 240px; }
.setup-view .command { margin: 12px 0; display: flex; flex-direction: column; gap: 8px; align-items: flex-start; }
.setup-view .command .el-textarea { font-family: var(--el-font-family-mono, monospace); }
.setup-view .nodes { padding-left: 18px; }
.setup-view .nodes li { margin: 4px 0; }
.setup-view .nodes ul { padding-left: 18px; }
.setup-view .nodes code { margin-right: 6px; }
.setup-view .sample { margin: 8px 0; padding: 8px 12px; border-left: 3px solid var(--el-border-color); color: var(--el-text-color-regular); }
</style>
