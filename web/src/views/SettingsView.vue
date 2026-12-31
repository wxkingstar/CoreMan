<script setup lang="ts">
import { errorMessage } from '@/utils/errors'
import LoadState from '@/components/LoadState.vue'
import { useUnsavedChanges } from '@/composables/useUnsavedChanges'
import { ElMessage } from 'element-plus'
import { computed, onMounted, reactive, ref } from 'vue'
import { useI18n } from 'vue-i18n'
import { bots, settings } from '@/api/admin'
import { useAuthStore } from '@/stores/auth'
import AlertSettings from '@/components/AlertSettings.vue'
import AssistantAddressNotice from '@/components/AssistantAddressNotice.vue'
import AssistantPlatformSettings from '@/components/AssistantPlatformSettings.vue'
import NotificationSettings from '@/components/NotificationSettings.vue'
import { PROMPT_SEGMENTS, type EffortLevel, type SettingsOut, type SettingsPatch } from '@/api/types'
import { EFFORT_LEVELS } from '@/utils/effort'

const { t } = useI18n()
// AI 委员会能看全部设置；登录方式、会话时长、令牌签发方、安全策略提示词和通知凭证只给平台管理员改
// （后端 coreman/api/routers/settings.py::ADMIN_ONLY_KEYS）。
const isPlatformAdmin = computed(() => useAuthStore().user?.role === 'platform_admin')
const ADMIN_ONLY_PROMPTS = new Set(['security_policy'])

const VERBOSITY_OPTIONS = [1, 2, 3, 4]
const AUTO_SWITCH_MODES = ['off', 'observe', 'on'] as const
// 组织背景单独放在折叠区外：它是部署方最常改的一段，而且允许留空；其余段落是出厂文案的覆盖。
const ADVANCED_PROMPT_SEGMENTS = PROMPT_SEGMENTS.filter((seg) => seg !== 'org_context')
// 可写设置项：coreman/core/settings_schema.py::SETTING_DEFAULTS 里除只读的 default_model 以外的键。
// save() 只按这几个键做浅比较，default_model 永远不会进 PUT 请求体。
const KEYS = [
  'bootstrap_admin_enabled',
  'feishu_login_enabled',
  'wecom_login_enabled',
  'default_verbosity_level',
  'default_effort_level',
  'max_context_tokens',
  'session_ttl_hours',
  'jwt_issuer',
  'max_concurrent_tasks',
  'fast_lane_slots',
  'card_icon_url',
  'wecom_qr_provisioning_enabled',
  'group_observe_threshold',
  'group_observe_quiet_seconds',
  'group_observe_max_wait_seconds',
  'group_observe_bot_streak_limit',
  'busy_confirm_minutes',
  'auto_switch_mode',
  'work_task_tier_mode',
  'work_task_notifier_bot_id',
  'prompt_org_context',
  'prompt_security_policy',
  'prompt_codex_contract',
  'prompt_runtime_mode',
  'prompt_cron_mode',
  'prompt_runtime_tail',
  'prompt_verbosity_1',
  'prompt_verbosity_2',
  'prompt_verbosity_3',
] as const

function empty(): SettingsOut {
  return {
    bootstrap_admin_enabled: true,
    feishu_login_enabled: true,
    wecom_login_enabled: true,
    default_model: null,
    default_verbosity_level: 4,
    default_effort_level: null,
    max_context_tokens: null,
    session_ttl_hours: 72,
    jwt_issuer: 'coreman',
    max_concurrent_tasks: 30,
    fast_lane_slots: 2,
    card_icon_url: '',
    wecom_qr_provisioning_enabled: true,
    group_observe_threshold: 0.3,
    group_observe_quiet_seconds: 15,
    group_observe_max_wait_seconds: 60,
    group_observe_bot_streak_limit: 3,
    busy_confirm_minutes: 10,
    auto_switch_mode: 'observe',
    work_task_tier_mode: 'observe',
    work_task_notifier_bot_id: '',
    prompt_org_context: '',
    prompt_security_policy: '',
    prompt_codex_contract: '',
    prompt_runtime_mode: '',
    prompt_cron_mode: '',
    prompt_runtime_tail: '',
    prompt_verbosity_1: '',
    prompt_verbosity_2: '',
    prompt_verbosity_3: '',
  }
}

const form = reactive<SettingsOut>(empty())
/** 上一次从后端拿到的值：save() 靠它算出「改了哪些键」，PUT 只提交这些键。 */
let original: SettingsOut = empty()
const initialized = ref(false), loadError = ref('')
useUnsavedChanges(() => initialized.value && Object.keys(changes()).length > 0)

const loading = ref(false)
const saving = ref(false)
const notifierOptions = ref<{ id: string; name: string }[]>([])

let searches = 0
async function searchNotifier(keyword: string): Promise<void> {
  const request = ++searches
  try {
    const page = await bots.list({ scope: 'all', platform: 'feishu', keyword, per_page: 50 })
    if (request === searches) notifierOptions.value = page.items.map(b => ({ id: b.id, name: b.name }))
  } catch {
    if (request === searches) notifierOptions.value = []
  }
}
/** 设置里只存编号：打开页面时取一次名字，取不到（员工已删除）就仍显示编号。 */
async function loadNotifierName(): Promise<void> {
  const id = form.work_task_notifier_bot_id
  if (!id) return
  const request = ++searches
  try {
    const bot = await bots.get(id)
    if (request === searches) notifierOptions.value = [{ id: bot.id, name: bot.name }]
  } catch { /* 显示编号 */ }
}

function fail(e: unknown): void {
  // 422（设置项不能置空 / 关引导登录前先配登录应用）都是后端写好的中文，直接透传。
  ElMessage.error(errorMessage(e))
}

function apply(data: SettingsOut): void {
  // 旧版后端可能缺少可选键（如 max_context_tokens）：先合并出厂默认，避免被当成「改过」提交。
  const merged = { ...empty(), ...data }
  Object.assign(form, merged)
  original = { ...merged }
  initialized.value = true
}

type NumberKey = 'session_ttl_hours' | 'max_concurrent_tasks' | 'fast_lane_slots'
  | 'group_observe_threshold' | 'group_observe_quiet_seconds' | 'group_observe_max_wait_seconds'
  | 'group_observe_bot_streak_limit'
  | 'busy_confirm_minutes'

/** el-input-number 清空时发 undefined；这些键后端不接受 null，保持原值不动。 */
function setNumber(key: NumberKey, v: number | null | undefined): void {
  if (v !== null && v !== undefined) form[key] = v
}

/** 上下文压缩阈值可清空：清空即 null，表示关闭并沿用各运行时默认。 */
function setContextLimit(v: number | null | undefined): void {
  form.max_context_tokens = v ?? null
}

function changes(): SettingsPatch {
  const out: Record<string, unknown> = {}
  for (const k of KEYS) if (form[k] !== original[k]) out[k] = form[k]
  return out as SettingsPatch
}

async function save(section: 'all' | 'runtime' | 'prompts' = 'all'): Promise<void> {
  if (saving.value) return
  const pending = changes()
  const body = Object.fromEntries(Object.entries(pending).filter(([key]) => section === 'all' || (section === 'prompts' ? key.startsWith('prompt_') : !key.startsWith('prompt_')))) as SettingsPatch
  if (!Object.keys(body).length) {
    ElMessage.info(t('settings.nothingChanged'))
    return
  }
  saving.value = true
  try {
    const remaining = Object.fromEntries(Object.entries(pending).filter(([key]) => !(key in body)))
    apply(await settings.update(body))
    Object.assign(form, remaining)
    ElMessage.success(t('settings.saved'))
  } catch (e) {
    fail(e)
  } finally {
    saving.value = false
  }
}

async function load() {
  loading.value = true; loadError.value = ''
  try {
    apply(await settings.get())
    void loadNotifierName()
  } catch (e) {
    loadError.value = errorMessage(e)
    fail(e)
  } finally {
    loading.value = false
  }
}
onMounted(load)

defineExpose({ form })
</script>

<template>
  <div class="settings-view">
    <div class="page-header cm-page-header">
      <h2>{{ t('settings.title') }}</h2>
      <p class="cm-page-intro">
        {{ t('workspace.intro.settings') }}
      </p>
    </div>

    <nav
      class="cm-section-nav"
      :aria-label="t('workspace.sections')"
    >
      <a href="#settings-runtime">{{ t('workspace.configuration') }}</a><a href="#settings-prompts">{{ t('workspace.prompts') }}</a><a href="#settings-assistant">{{ t('assistant.platform.title') }}</a><a href="#settings-notifications">{{ t('workspace.notifications') }}</a>
    </nav>
    <h3
      id="settings-runtime"
      class="cm-section-title"
    >
      {{ t('workspace.configuration') }}
    </h3>
    <LoadState
      :error="loadError"
      @retry="load"
    />
    <el-form
      v-loading="loading"
      :disabled="!initialized"
      :model="form"
      label-width="220px"
      class="settings-form"
      @submit.prevent
    >
      <el-form-item
        :label="t('settings.bootstrapEnabled')"
        data-test="bootstrap"
      >
        <el-switch
          v-model="form.bootstrap_admin_enabled"
          :disabled="!isPlatformAdmin"
        />
      </el-form-item>
      <el-form-item v-if="!form.bootstrap_admin_enabled">
        <el-alert
          type="warning"
          :closable="false"
          show-icon
          data-test="bootstrap-hint"
        >
          {{ t('settings.bootstrapHint') }}
        </el-alert>
      </el-form-item>
      <el-form-item
        :label="t('settings.feishuLoginEnabled')"
        data-test="feishu-login"
      >
        <el-switch
          v-model="form.feishu_login_enabled"
          :disabled="!isPlatformAdmin"
        />
      </el-form-item>
      <el-form-item
        :label="t('settings.wecomLoginEnabled')"
        data-test="wecom-login"
      >
        <el-switch
          v-model="form.wecom_login_enabled"
          :disabled="!isPlatformAdmin"
        />
        <div class="hint">
          {{ t('settings.loginMethodsHint') }}
        </div>
      </el-form-item>

      <el-form-item
        :label="t('settings.defaultModel')"
        data-test="default-model"
      >
        <!-- 只读：默认模型由模型目录派生，在「运行时管理 → 模型目录」里改。 -->
        <code v-if="form.default_model">
          {{ form.default_model }}
        </code>
        <span
          v-else
          class="muted"
        >
          {{ t('settings.defaultModelNone') }}
        </span>
        <div class="hint">
          {{ t('settings.defaultModelHint') }}
        </div>
      </el-form-item>

      <el-form-item
        :label="t('settings.defaultVerbosity')"
        data-test="default-verbosity"
      >
        <el-select
          v-model="form.default_verbosity_level"
          style="width: 200px"
        >
          <el-option
            v-for="lv in VERBOSITY_OPTIONS"
            :key="lv"
            :label="t(`bots.verbosityLevels.${lv}`)"
            :value="lv"
          />
        </el-select>
      </el-form-item>

      <el-form-item
        :label="t('settings.defaultEffort')"
        data-test="default-effort"
      >
        <el-select
          :model-value="form.default_effort_level"
          clearable
          :placeholder="t('settings.effortNone')"
          style="width: 200px"
          @update:model-value="form.default_effort_level = ($event as EffortLevel) ?? null"
        >
          <el-option
            v-for="lv in EFFORT_LEVELS"
            :key="lv"
            :label="lv"
            :value="lv"
          />
        </el-select>
      </el-form-item>

      <el-form-item
        :label="t('settings.maxContextTokens')"
        data-test="max-context-tokens"
      >
        <el-input-number
          :model-value="form.max_context_tokens ?? null"
          :min="100000"
          :max="2000000"
          :step="1000"
          :value-on-clear="null"
          :placeholder="t('settings.maxContextTokensPlaceholder')"
          style="width: 220px"
          @update:model-value="setContextLimit"
        />
        <div class="hint">
          {{ t('settings.maxContextTokensHint') }}
        </div>
      </el-form-item>

      <el-form-item
        :label="t('settings.sessionTtl')"
        data-test="session-ttl"
      >
        <el-input-number
          :model-value="form.session_ttl_hours"
          :disabled="!isPlatformAdmin"
          :min="1"
          :max="720"
          @update:model-value="setNumber('session_ttl_hours', $event)"
        />
      </el-form-item>

      <el-form-item
        :label="t('settings.jwtIssuer')"
        data-test="jwt-issuer"
      >
        <el-input
          v-model="form.jwt_issuer"
          :disabled="!isPlatformAdmin"
          style="width: 320px"
        />
      </el-form-item>

      <el-form-item
        :label="t('settings.maxConcurrent')"
        data-test="max-concurrent"
      >
        <el-input-number
          :model-value="form.max_concurrent_tasks"
          :min="1"
          :max="500"
          @update:model-value="setNumber('max_concurrent_tasks', $event)"
        />
      </el-form-item>

      <el-form-item
        :label="t('settings.fastLaneSlots')"
        data-test="fast-lane-slots"
      >
        <el-input-number
          :model-value="form.fast_lane_slots"
          :min="0"
          :max="50"
          @update:model-value="setNumber('fast_lane_slots', $event)"
        />
      </el-form-item>

      <el-form-item
        :label="t('settings.cardIconUrl')"
        data-test="card-icon-url"
      >
        <el-input
          v-model="form.card_icon_url"
          placeholder="https://"
          clearable
          style="width: 320px"
        />
        <div class="hint">
          {{ t('settings.cardIconHint') }}
        </div>
      </el-form-item>

      <el-form-item
        :label="t('settings.wecomQr')"
        data-test="wecom-qr"
      >
        <el-switch v-model="form.wecom_qr_provisioning_enabled" />
        <div class="hint">
          {{ t('settings.wecomQrHint') }}
        </div>
      </el-form-item>

      <el-form-item
        :label="t('settings.groupObserve')"
        data-test="group-observe-settings"
      >
        <div class="observe-settings">
          <span>{{ t('settings.observeThreshold') }}</span>
          <el-input-number
            :model-value="form.group_observe_threshold"
            :min="0.05"
            :max="0.95"
            :step="0.05"
            :precision="2"
            @update:model-value="setNumber('group_observe_threshold', $event)"
          />
          <span>{{ t('settings.observeQuiet') }}</span>
          <el-input-number
            :model-value="form.group_observe_quiet_seconds"
            :min="1"
            :max="600"
            @update:model-value="setNumber('group_observe_quiet_seconds', $event)"
          />
          <span>{{ t('settings.observeMaxWait') }}</span>
          <el-input-number
            :model-value="form.group_observe_max_wait_seconds"
            :min="1"
            :max="3600"
            @update:model-value="setNumber('group_observe_max_wait_seconds', $event)"
          />
          <span>{{ t('settings.observeStreak') }}</span>
          <el-input-number
            :model-value="form.group_observe_bot_streak_limit"
            :min="1"
            :max="100"
            @update:model-value="setNumber('group_observe_bot_streak_limit', $event)"
          />
        </div>
        <div class="hint">
          {{ t('settings.groupObserveHint') }}
        </div>
      </el-form-item>
      <el-form-item :label="t('settings.busyConfirmMinutes')">
        <el-input-number
          :model-value="form.busy_confirm_minutes"
          :min="0"
          :max="1440"
          @update:model-value="setNumber('busy_confirm_minutes', $event)"
        />
        <div class="hint">
          {{ t('settings.busyConfirmHint') }}
        </div>
      </el-form-item>
      <el-form-item
        :label="t('settings.autoSwitchMode')"
        data-test="auto-switch-mode"
      >
        <el-select
          v-model="form.auto_switch_mode"
          style="width: 200px"
        >
          <el-option
            v-for="mode in AUTO_SWITCH_MODES"
            :key="mode"
            :label="t(`settings.autoSwitchModes.${mode}`)"
            :value="mode"
          />
        </el-select>
        <div class="hint">
          {{ t('settings.autoSwitchModeHint') }}
        </div>
      </el-form-item>
      <el-form-item
        :label="t('settings.tierMode')"
        data-test="tier-mode"
      >
        <el-select
          v-model="form.work_task_tier_mode"
          style="width: 200px"
        >
          <el-option
            v-for="mode in AUTO_SWITCH_MODES"
            :key="mode"
            :label="t(`settings.autoSwitchModes.${mode}`)"
            :value="mode"
          />
        </el-select>
        <div class="hint">
          {{ t('settings.tierModeHint') }}
        </div>
      </el-form-item>
      <el-form-item :label="t('settings.workTaskNotifier')">
        <el-select
          v-model="form.work_task_notifier_bot_id"
          filterable
          remote
          clearable
          :remote-method="searchNotifier"
          :placeholder="t('settings.workTaskNotifierPlaceholder')"
          data-test="work-task-notifier"
          style="width: 280px"
          @visible-change="(open: boolean) => open && searchNotifier('')"
          @clear="form.work_task_notifier_bot_id = ''"
        >
          <el-option
            v-for="bot in notifierOptions"
            :key="bot.id"
            :label="bot.name"
            :value="bot.id"
          />
        </el-select>
        <div class="hint">
          {{ t('settings.workTaskNotifierHint') }}
        </div>
      </el-form-item>

      <el-form-item class="settings-actions">
        <el-button
          :loading="saving"
          data-test="save-runtime"
          @click="save('runtime')"
        >
          {{ t('common.save') }} · {{ t('workspace.configuration') }}
        </el-button>
      </el-form-item>
      <el-form-item
        id="settings-prompts"
        :label="t('settings.prompt.org_context')"
        data-test="prompt-org_context"
      >
        <el-input
          v-model="form.prompt_org_context"
          type="textarea"
          :rows="8"
          :maxlength="20000"
          :placeholder="t('settings.orgContextPlaceholder')"
          show-word-limit
        />
        <div class="hint">
          {{ t('settings.orgContextHint') }}
        </div>
      </el-form-item>
      <el-collapse class="prompts">
        <el-collapse-item
          :title="t('settings.prompts')"
          name="prompts"
        >
          <el-alert
            type="info"
            :closable="false"
            show-icon
            class="prompt-hint"
          >
            {{ t('settings.promptHint') }}
          </el-alert>
          <el-form-item
            v-for="seg in ADVANCED_PROMPT_SEGMENTS"
            :key="seg"
            :label="t(`settings.prompt.${seg}`)"
            :data-test="'prompt-' + seg"
          >
            <el-input
              v-model="form[`prompt_${seg}`]"
              :disabled="!isPlatformAdmin && ADMIN_ONLY_PROMPTS.has(seg)"
              type="textarea"
              :rows="8"
              :maxlength="20000"
              show-word-limit
            />
          </el-form-item>
          <el-form-item class="settings-actions">
            <el-button
              :loading="saving"
              data-test="save-prompts"
              @click="save('prompts')"
            >
              {{ t('common.save') }} · {{ t('workspace.prompts') }}
            </el-button>
          </el-form-item>
        </el-collapse-item>
      </el-collapse>

      <el-form-item>
        <el-button
          type="primary"
          :loading="saving"
          data-test="save"
          @click="save('all')"
        >
          {{ t('common.save') }}
        </el-button>
      </el-form-item>
    </el-form>
    <h3
      id="settings-assistant"
      class="cm-section-title"
    >
      {{ t('assistant.platform.title') }}
    </h3>
    <AssistantAddressNotice />
    <AssistantPlatformSettings :is-platform-admin="isPlatformAdmin" />
    <h3
      id="settings-notifications"
      class="cm-section-title"
    >
      {{ t('workspace.notifications') }}
    </h3>
    <NotificationSettings v-if="isPlatformAdmin" />
    <AlertSettings />
  </div>
</template>

<style scoped>
.observe-settings { display: grid; grid-template-columns: max-content max-content; gap: 8px 12px; align-items: center; }
.settings-form { max-width: 720px; }
.prompts { margin-bottom: 18px; }
.prompt-hint { margin-bottom: 12px; }
/* el-form-item__content 是 flex，width: 100% 让提示文案整行落到输入框下面。 */
.hint { width: 100%; color: var(--el-text-color-secondary); font-size: 12px; }
.muted { color: var(--el-text-color-secondary); }
</style>
