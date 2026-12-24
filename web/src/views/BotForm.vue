<script setup lang="ts">
import { errorMessage, fieldErrorMap, isVersionConflict } from '@/utils/errors'
import { fitEffort, supportedEfforts } from '@/utils/effort'
import { relayUnavailable, selectableRelays } from '@/utils/models'
import { useUnsavedChanges } from '@/composables/useUnsavedChanges'
import { ElMessage, ElMessageBox, type FormInstance } from 'element-plus'
import { computed, nextTick, onMounted, provide, reactive, ref, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import { bots, catalog, relays, settings, teams as teamsApi } from '@/api/admin'
import { ApiError } from '@/api/client'
import type { BotIn, BotOut, BotPatch, CatalogOut, RelayOut, TeamOut } from '@/api/types'
import type { FeishuRegistration } from '@/api/feishuApps'
import type { WecomProvision } from '@/api/wecomBots'
import BotFormExperience from '@/components/botForm/BotFormExperience.vue'
import BotFormIdentity from '@/components/botForm/BotFormIdentity.vue'
import BotFormRuntime from '@/components/botForm/BotFormRuntime.vue'
import BotFormSecurity from '@/components/botForm/BotFormSecurity.vue'
import { botFormKey } from '@/components/botForm/context'
import FeishuRegistrationDialog from '@/components/feishuApp/FeishuRegistrationDialog.vue'
import WecomProvisionDialog from '@/components/wecomBot/WecomProvisionDialog.vue'
import { useAuthStore } from '@/stores/auth'
import { CRED_KEYS, botKeyFromName, credDefaults, emptyBotForm, pickDefaultRelay } from '@/utils/botDefaults'

const props = defineProps<{ mode: 'create' | 'edit'; bot?: BotOut }>()
const emit = defineEmits<{ saved: [BotOut]; cancel: [] }>()

const { t } = useI18n()
const auth = useAuthStore()
const isManager = computed(() => ['ai_committee', 'platform_admin'].includes(auth.user?.role ?? ''))

const BOT_KEY_RE = /^[a-z0-9][a-z0-9_-]{1,49}$/

/** 新建时直接展示的必填项；其余字段（含自动挑好的运行时）收在「更多设置」里，出错时自动展开。 */
const ESSENTIAL_FIELDS = new Set(['platform', 'bot_key', 'name'])

const emptyForm = (): BotIn => emptyBotForm(auth.user)

const form = reactive<BotIn>(emptyForm())
const formRef = ref<FormInstance>()
const fieldErrors = reactive<Record<string, string>>({})
const saving = ref(false)
const moreOpen = ref<string[]>([])
const manualCredentials = ref(false)
/** 新建飞书员工默认扫码创建应用：凭证不在表单里填，由扫码会话交付给后端。 */
const oneClickFeishu = computed(() => props.mode === 'create' && form.platform === 'feishu' && !manualCredentials.value)
const registrationVisible = ref(false)
const creatingFromRegistration = ref(false)
/** 平台设置里的扫码开关：服务端明确开启时，新建企微员工默认扫码创建机器人。 */
const wecomQrEnabled = ref(false)
const oneClickWecom = computed(() => props.mode === 'create' && form.platform === 'wecom' && wecomQrEnabled.value && !manualCredentials.value)
const provisionVisible = ref(false)
const creatingFromProvision = ref(false)
/** If-Match 用的版本号：版本冲突后会刷新成最新值，表单内容保留。 */
const version = ref(props.bot?.version ?? 0)
let originalForm = ''
const { confirmDiscard } = useUnsavedChanges(() => !!originalForm && originalForm !== JSON.stringify(form))
async function cancel() { if (await confirmDiscard()) emit('cancel') }
const relayList = ref<RelayOut[]>([])
const runtimeGroups = computed(() => [...new Map(relayList.value.filter(r => r.runtime_node_id).map(r => [r.runtime_node_id!, { id: r.runtime_node_id!, name: r.runtime_name ?? r.name }])).values()])
const chosenRuntime = ref<string | null>(null)
const selectedRuntime = computed(() => chosenRuntime.value ?? relayList.value.find(r => r.id === form.relay_server_id)?.runtime_node_id ?? null)
const runtimeBackends = computed(() => relayList.value.filter(r => r.runtime_node_id === selectedRuntime.value))
async function selectRuntime(id: string | null) {
  chosenRuntime.value = id
  const providers = relayList.value.filter(r => r.runtime_node_id === id)
  const picked = providers.find(r => !relayUnavailable(r) && r.effective_models.length)
  await selectRelay(picked?.id ?? null)
}
const catalogRows = ref<CatalogOut[]>([])
const teamList = ref<TeamOut[]>([])
/** 选了 relay 时是该 relay 的有效模型集；未选时为 null，走目录全集。 */
const relayModels = ref<string[] | null>(null)
/** 上一次由 bot_key 自动填进 working_dir 的值：用户手改过就不再联动。 */
const autoWorkingDir = ref('')
/** 上一次由名称自动生成的标识，以及去重前的原值：用户手改过标识就不再联动。 */
const autoBotKey = ref('')
let autoBotKeyBase = ''
let nameSeq = 0

const credKeys = computed(() => CRED_KEYS[form.platform])
// 敏感字段（提示词/凭证/环境变量）只有 can_view_sensitive 时后端才下发；没下发就别渲染，
// 否则空值会在编辑提交时把线上配置清掉。
const sensitiveVisible = computed(() => props.mode === 'create' || props.bot?.credentials !== undefined)
const modelOptions = computed<string[]>(() =>
  relayModels.value ?? [...new Set(catalogRows.value.filter((r) => !r.retired).map((r) => r.model))])
const supportedEffortList = computed(() => supportedEfforts(form.model, catalogRows.value))

// 换模型后原档位不再支持时降到新模型支持的最高档。编辑时模型没换就不动，保存时不会顺带改掉原值。
watch(() => supportedEffortList.value.join(), () => {
  if (props.mode === 'edit' && form.model === props.bot?.model) return
  if (form.effort_level) form.effort_level = fitEffort(form.effort_level, supportedEffortList.value)
})

/** 后端 422 明细里的字段名 → 表单标签：提示里用人话，表单项上就地标红。 */
const fieldLabels = computed<Record<string, string>>(() => ({
  bot_key: t('bots.botKey'), platform: t('bots.platform'), name: t('bots.name'), description: t('bots.description'),
  team_id: t('bots.team'), relay_server_id: t('bots.relay'), model: t('bots.model'), effort_level: t('bots.effort'),
  verbosity_level: t('bots.verbosity'), working_dir: t('bots.workingDir'), sse_timeout_seconds: t('bots.sseTimeout'),
  system_prompt: t('bots.systemPrompt'), credentials: t('bots.credentials'), env_vars: t('bots.envVars'),
  welcome_message: t('bots.welcome'),
}))

function fail(e: unknown): void {
  ElMessage.error(errorMessage(e, fieldLabels.value))
}

/** 选 relay：换成该 relay 的有效模型集；当前模型不在里面就落到 relay 的默认模型。 */
async function selectRelay(id: string | null, keepModel = false): Promise<void> {
  if (props.mode === 'create' && id) {
    const target = relayList.value.find(r => r.id === id)
    if (target && relayUnavailable(target)) return
  }
  form.relay_server_id = id
  const selected = relayList.value.find(r => r.id === id)
  if (!props.bot && selected?.workspace_root) {
    autoWorkingDir.value = `${selected.workspace_root}/${form.bot_key || 'project'}`
    form.working_dir = autoWorkingDir.value
  }
  if (!id) {
    relayModels.value = null
    return
  }
  try {
    const res = await relays.models(id)
    relayModels.value = res.models
    if (!keepModel && !res.models.includes(form.model)) form.model = res.default ?? res.models[0] ?? form.model
  } catch (e) {
    // 机器人绑在一台自己看不见的 relay 上（visibility=admins，此时 bot.relay_url 也是 null）时
    // /models 就是 404：这不是错误，回落到目录全集，不要弹红条。
    if (e instanceof ApiError && e.status === 404) relayModels.value = null
    else fail(e)
  }
}

function onBotKeyInput(): void {
  if (props.mode !== 'create') return
  // 空着，或还是上一次自动填的值，才继续联动；手改过就停。
  if (form.working_dir && form.working_dir !== autoWorkingDir.value) return
  const root = relayList.value.find(r => r.id === form.relay_server_id)?.workspace_root ?? '/home/ai'
  autoWorkingDir.value = form.bot_key ? `${root}/${form.bot_key}` : ''
  form.working_dir = autoWorkingDir.value
}

async function onNameInput(): Promise<void> {
  if (props.mode !== 'create') return
  if (form.bot_key && form.bot_key !== autoBotKey.value) return
  const seq = ++nameSeq
  const key = await botKeyFromName(form.name)
  // 拼音字典是异步加载的：只认最后一次输入的结果，期间用户手改了标识也不覆盖。
  if (seq !== nameSeq || (form.bot_key && form.bot_key !== autoBotKey.value)) return
  form.bot_key = key
  autoBotKey.value = key
  autoBotKeyBase = key
  onBotKeyInput()
}

/** 自动生成的标识撞了已有员工时依次加 -2、-3…；用户自己填的标识原样报错。 */
async function validateCreate(): Promise<void> {
  for (let n = 2; ; n++) {
    try {
      await bots.validate(payload())
      return
    } catch (e) {
      const duplicate = e instanceof ApiError && e.status === 409 && e.message.includes('标识已存在')
      if (!duplicate || n > 20 || !autoBotKeyBase || form.bot_key !== autoBotKey.value) throw e
      const suffix = `-${n}`
      form.bot_key = `${autoBotKeyBase.slice(0, 50 - suffix.length)}${suffix}`
      autoBotKey.value = form.bot_key
      onBotKeyInput()
    }
  }
}

function onPlatformChange(): void {
  form.credentials = credDefaults(form.platform)
}

/** 环境变量编辑区里还有读不懂的内容时的原因：form.env_vars 仍是旧值，此时不能提交。 */
const envProblem = ref('')
function onEnvChange(values: Record<string, string>): void {
  form.env_vars = values
  envProblem.value = ''
}

function onEnvInvalid(message: string): void {
  envProblem.value = message
  ElMessage.warning(message)
}

function fillFromBot(b: BotOut): void {
  Object.assign(form, {
    bot_key: b.bot_key,
    platform: b.platform,
    name: b.name,
    description: b.description,
    avatar_url: b.avatar_url,
    team_id: b.team_id,
    relay_server_id: b.relay_server_id,
    model: b.model,
    working_dir: b.working_dir,
    system_prompt: b.system_prompt ?? '',
    verbosity_level: b.verbosity_level,
    effort_level: b.effort_level,
    sse_timeout_seconds: b.sse_timeout_seconds,
    credentials: { ...credDefaults(b.platform), ...(b.credentials ?? {}) },
    env_vars: { ...(b.env_vars ?? {}) },
    welcome_message: b.welcome_message,
    rich_cards: b.rich_cards,
    dev_mode: b.dev_mode,
    group_observe: b.group_observe,
    group_observe_scope: b.group_observe_scope,
    group_role: b.group_role,
    unprompted_system_tokens: b.unprompted_system_tokens,
    auto_switch: b.auto_switch,
    model_pinned: b.model_pinned ?? false,
    // 后端只在 can_view_sensitive 时下发（且是脱敏值）；没下发就按空处理。
    enabled: b.enabled,
  } satisfies BotIn)
  // 编辑态不能换 relay（PATCH 带 relay_server_id 后端直接 409），只把模型选项load出来。
  if (b.relay_server_id) void selectRelay(b.relay_server_id, true)
}

/** 空值的凭证键不提交：编辑时「键缺失 = 删除」，正好用来清掉可选凭证。 */
function credentialsPayload(): Record<string, string> {
  if (oneClickFeishu.value || oneClickWecom.value) return {}
  return Object.fromEntries(
    credKeys.value.map((k) => [k, form.credentials[k] ?? '']).filter(([, v]) => v !== ''),
  )
}

function payload(): BotIn {
  return {
    ...form,
    credentials: credentialsPayload(),
    env_vars: { ...form.env_vars },
  }
}

function sameDict(a: Record<string, string>, b: Record<string, string>): boolean {
  const ka = Object.keys(a).sort()
  const kb = Object.keys(b).sort()
  return ka.length === kb.length && ka.every((k, i) => k === kb[i] && a[k] === b[k])
}

/** 只挑真正改过的字段：脱敏值原样带回去，后端按「未修改」处理。 */
function changedFields(b: BotOut): BotPatch {
  const p = payload()
  const out: BotPatch = {}
  if (p.name !== b.name) out.name = p.name
  if (p.description !== b.description) out.description = p.description
  if (p.avatar_url !== b.avatar_url) out.avatar_url = p.avatar_url
  if (isManager.value && p.team_id !== b.team_id) out.team_id = p.team_id
  if (p.model !== b.model) out.model = p.model
  if (p.working_dir !== b.working_dir) out.working_dir = p.working_dir
  if (p.verbosity_level !== b.verbosity_level) out.verbosity_level = p.verbosity_level
  if (p.effort_level !== b.effort_level) out.effort_level = p.effort_level
  if (p.sse_timeout_seconds !== b.sse_timeout_seconds) out.sse_timeout_seconds = p.sse_timeout_seconds
  if (p.welcome_message !== b.welcome_message) out.welcome_message = p.welcome_message
  if (p.rich_cards !== b.rich_cards) out.rich_cards = p.rich_cards
  if (p.dev_mode !== b.dev_mode) out.dev_mode = p.dev_mode
  if (p.group_observe !== undefined && p.group_observe !== b.group_observe) out.group_observe = p.group_observe
  if (p.group_role !== undefined && p.group_role !== b.group_role) out.group_role = p.group_role
  if (p.unprompted_system_tokens !== undefined && p.unprompted_system_tokens !== b.unprompted_system_tokens) {
    out.unprompted_system_tokens = p.unprompted_system_tokens
  }
  if (!b.auto_switch_locked && p.auto_switch !== undefined && p.auto_switch !== b.auto_switch) out.auto_switch = p.auto_switch
  if (!b.auto_switch_locked && p.model_pinned !== undefined && p.model_pinned !== (b.model_pinned ?? false)) out.model_pinned = p.model_pinned
  if (p.group_observe_scope !== undefined && p.group_observe_scope !== b.group_observe_scope) {
    out.group_observe_scope = p.group_observe_scope
  }
  // 后端没下发的敏感字段一律不比：表单里是空值，提交就等于清空线上配置。
  if (b.system_prompt !== undefined && p.system_prompt !== b.system_prompt) out.system_prompt = p.system_prompt
  if (b.credentials !== undefined && !sameDict(p.credentials, b.credentials)) out.credentials = p.credentials
  if (b.env_vars !== undefined && !sameDict(p.env_vars, b.env_vars)) out.env_vars = p.env_vars
  return out
}

/** 定位第一个出错字段：新建时它可能收在「更多设置」里，先展开再聚焦。 */
function revealField(first: string): void {
  if (props.mode === 'create' && !ESSENTIAL_FIELDS.has(first)) moreOpen.value = ['more']
  const testId = first === 'relay_server_id' ? 'relay' : first
  void nextTick(() => { const element = formRef.value?.$el.querySelector(`[data-test="${testId}"] input`); element?.focus() })
}

/** 掩码只表示「不修改」：只改掉一部分时后端认不出新值，要求保留完整掩码或填写完整新值。 */
function maskModified(): boolean {
  const saved = props.bot?.env_vars ?? {}
  return Object.entries(form.env_vars).some(([key, value]) =>
    value !== saved[key] && value.includes(saved[key] === undefined ? '••••' : '•'))
}

function validate(): boolean {
  for (const key of Object.keys(fieldErrors)) delete fieldErrors[key]
  if (props.mode === 'create' && !BOT_KEY_RE.test(form.bot_key)) fieldErrors.bot_key = t('bots.botKeyHint')
  for (const [key, label, value] of [['name', 'bots.name', form.name], ['model', 'bots.model', form.model], ['working_dir', 'bots.workingDir', form.working_dir]] as const) {
    if (!String(value).trim()) fieldErrors[key] = t('login.required', { field: t(label) })
  }
  if (props.mode === 'create' && !form.relay_server_id) fieldErrors.relay_server_id = t('login.required', { field: t('bots.relay') })
  if (envProblem.value) fieldErrors.env_vars = envProblem.value
  else if (maskModified()) fieldErrors.env_vars = t('skillEditor.modifiedMask')
  const first = Object.keys(fieldErrors).sort((a, b) => Number(!ESSENTIAL_FIELDS.has(a)) - Number(!ESSENTIAL_FIELDS.has(b)))[0]
  if (!first) return true
  ElMessage.error(fieldErrors[first])
  revealField(first)
  return false
}

function failWithFields(e: unknown): void {
  Object.assign(fieldErrors, fieldErrorMap(e, fieldLabels.value))
  fail(e)
  const first = Object.keys(fieldErrors)[0]
  if (first) revealField(first)
}

/** 扫码成功后用服务端暂存的凭证创建员工；失败时应用仍可在下次扫码时复用，不会重复建应用。 */
async function onRegistered(registration: FeishuRegistration): Promise<void> {
  creatingFromRegistration.value = true
  try {
    const created = await bots.create({ ...payload(), credentials: {}, feishu_registration_id: registration.id })
    ElMessage.success(t('bots.created'))
    originalForm = JSON.stringify(form)
    registrationVisible.value = false
    emit('saved', created)
  } catch (e) {
    registrationVisible.value = false
    failWithFields(e)
  } finally {
    creatingFromRegistration.value = false
  }
}

/** 扫码取回并校验过的企微机器人交给后端创建员工；失败时机器人仍可在下次扫码时复用。 */
async function onProvisioned(provision: WecomProvision): Promise<void> {
  creatingFromProvision.value = true
  try {
    const created = await bots.create({ ...payload(), credentials: {}, wecom_provision_id: provision.id })
    ElMessage.success(t('bots.created'))
    originalForm = JSON.stringify(form)
    provisionVisible.value = false
    emit('saved', created)
    // 扫码建的机器人默认只有创建者能用：弹窗一关提示就看不到了，单独再提醒一次。
    void ElMessageBox.alert(t('wecomBot.usageModeHint'), t('wecomBot.created', { botId: provision.wecom_bot_id ?? '' }), {
      type: 'warning',
    }).catch(() => undefined)
  } catch (e) {
    provisionVisible.value = false
    failWithFields(e)
  } finally {
    creatingFromProvision.value = false
  }
}

async function submit(): Promise<void> {
  if (saving.value || !validate()) return
  saving.value = true
  try {
    // 先确认标识、工作目录等都可用（自动生成的标识重名时顺带换一个），再让用户扫码，
    // 避免飞书或企业微信侧留下建好却用不上的应用。
    if (props.mode === 'create') await validateCreate()
    if (oneClickFeishu.value) {
      registrationVisible.value = true
      return
    }
    if (oneClickWecom.value) {
      provisionVisible.value = true
      return
    }
    if (props.mode === 'create') {
      const created = await bots.create(payload())
      ElMessage.success(t('bots.created'))
      originalForm = JSON.stringify(form)
      emit('saved', created)
      return
    }
    const b = props.bot
    if (!b) return
    const changed = changedFields(b)
    if (!Object.keys(changed).length) {
      ElMessage.info(t('bots.noChanges'))
      emit('cancel')
      return
    }
    const updated = await bots.patch(b.id, changed, version.value)
    ElMessage.success(t('bots.saved'))
    originalForm = JSON.stringify(form)
    emit('saved', updated)
  } catch (e) {
    // 只有乐观锁版本冲突才用统一文案；其它 409（工作目录被占用、飞书应用已分配）与 422 直接给后端原话。
    if (props.mode === 'edit' && isVersionConflict(e)) await reloadVersion()
    else failWithFields(e)
  } finally {
    saving.value = false
  }
}

/**
 * 版本冲突后只刷新版本号：changedFields 仍以打开表单时的快照为基准，再次保存只提交用户改过的字段，
 * 不会把别人刚改的其它字段用旧值覆盖回去。
 */
async function reloadVersion(): Promise<void> {
  ElMessage.warning(t('common.conflictReloaded'))
  if (!props.bot) return
  try {
    version.value = (await bots.get(props.bot.id)).version
  } catch (e) {
    fail(e)
  }
}

onMounted(async () => {
  try {
    const [relayPage, rows] = await Promise.all([relays.list({ is_active: true, per_page: 200 }), catalog.list()])
    relayList.value = selectableRelays(relayPage.items, props.bot?.relay_server_id)
    catalogRows.value = rows
  } catch (e) {
    fail(e)
  }
  if (isManager.value) {
    try {
      teamList.value = await teamsApi.list()
    } catch (e) {
      fail(e)
    }
  }
  if (props.mode === 'edit') {
    if (props.bot) fillFromBot(props.bot)
    originalForm = JSON.stringify(form)
    return
  }
  try {
    const d = await settings.defaults()
    // 模型目录为空或全部退役时没有默认模型（null）：保持空，不覆盖已有值，交给必填校验提示。
    if (d.default_model) form.model = d.default_model
    form.verbosity_level = d.default_verbosity_level
    // 平台默认档位可能高于默认模型支持的档位（例如 max 配 Haiku），按模型降档。
    form.effort_level = d.default_effort_level && fitEffort(d.default_effort_level, supportedEffortList.value)
    wecomQrEnabled.value = d.wecom_qr_provisioning_enabled === true
  } catch (e) {
    fail(e)
  }
  // 运行时默认挑一台正常服务、额度充足的（在默认模型之后挑：默认模型它不支持时换成它的默认模型）。
  const picked = pickDefaultRelay(relayList.value)
  if (picked) await selectRelay(picked.id)
  originalForm = JSON.stringify(form)
})

// 身份、运行配置、凭据与环境三个分区是子组件，共享这里维护的同一份表单状态与联动逻辑。
provide(botFormKey, {
  mode: props.mode, botId: props.bot?.id, savedBot: props.bot, form, fieldErrors, isManager, teamList, relayList, runtimeGroups, selectedRuntime, runtimeBackends,
  modelOptions, supportedEfforts: supportedEffortList, sensitiveVisible, credKeys, manualCredentials, wecomQrEnabled, onBotKeyInput,
  onNameInput: () => void onNameInput(), onPlatformChange, onEnvChange, onEnvInvalid, selectRuntime, selectRelay,
  observeReady: computed(() => props.bot?.group_observe_ready ?? false),
})

defineExpose({ form, selectRelay, modelOptions, confirmDiscard, moreOpen })
</script>

<template>
  <el-form
    ref="formRef"
    :model="form"
    label-width="150px"
    class="employee-form"
    @submit.prevent
  >
    <div
      v-if="mode === 'create'"
      class="employee-form-fields"
    >
      <BotFormIdentity part="essential" />
      <el-form-item
        v-if="oneClickFeishu"
        :label="t('feishuApp.bot')"
        data-test="feishu-one-click"
      >
        <div class="muted">
          {{ t('feishuApp.oneClickHint') }}
        </div>
      </el-form-item>
      <el-form-item
        v-if="oneClickWecom"
        :label="t('wecomBot.bot')"
        data-test="wecom-one-click"
      >
        <div class="muted">
          {{ t('wecomBot.oneClickHint') }}
        </div>
      </el-form-item>
      <el-collapse
        v-model="moreOpen"
        class="more-settings"
      >
        <el-collapse-item
          name="more"
          :title="t('bots.moreSettings')"
          data-test="more-settings"
        >
          <BotFormIdentity part="extra" />
          <BotFormRuntime part="extra" />
          <BotFormSecurity part="extra" />
          <BotFormExperience part="extra" />
        </el-collapse-item>
      </el-collapse>
    </div>
    <div
      v-else
      class="employee-form-fields"
    >
      <nav
        class="cm-section-nav"
        :aria-label="t('workspace.sections')"
      >
        <a href="#form-identity">01 {{ t('workspace.identity') }}</a><a href="#form-runtime">02 {{ t('workspace.configuration') }}</a><a
          v-if="sensitiveVisible"
          href="#form-security"
        >03 {{ t('workspace.security') }}</a><a href="#form-experience">04 {{ t('workspace.experience') }}</a>
      </nav>
      <BotFormIdentity />

      <BotFormRuntime />

      <BotFormSecurity />

      <BotFormExperience />
    </div>
    <el-form-item class="form-footer">
      <el-button
        data-test="cancel"
        @click="cancel"
      >
        {{ t('common.cancel') }}
      </el-button>
      <el-button
        type="primary"
        :loading="saving"
        data-test="submit"
        @click="submit"
      >
        {{ oneClickFeishu ? t('feishuApp.scanAndCreate') : oneClickWecom ? t('wecomBot.scanAndCreate') : t('common.save') }}
      </el-button>
    </el-form-item>
    <FeishuRegistrationDialog
      v-if="oneClickFeishu"
      v-model:visible="registrationVisible"
      purpose="create"
      :preset="{ name: form.name, description: form.description, avatar_url: form.avatar_url }"
      :busy="creatingFromRegistration"
      @succeeded="onRegistered"
    />
    <WecomProvisionDialog
      v-if="oneClickWecom"
      v-model:visible="provisionVisible"
      :busy="creatingFromProvision"
      @succeeded="onProvisioned"
    />
  </el-form>
</template>

<style scoped>
.muted { color: var(--el-text-color-secondary); font-size: 12px; line-height: 1.6; }
.more-settings { margin: 4px 0 16px; }
</style>
