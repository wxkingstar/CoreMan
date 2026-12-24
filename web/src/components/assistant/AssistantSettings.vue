<script setup lang="ts">
import { ElMessage, ElMessageBox } from 'element-plus'
import { computed, onMounted, reactive, ref } from 'vue'
import { useI18n } from 'vue-i18n'
import { myAssistant, type AssistantPrefs, type MessageRange } from '@/api/myAssistant'
import AssistantAccessLog from '@/components/assistant/AssistantAccessLog.vue'
import AssistantChatPicker from '@/components/assistant/AssistantChatPicker.vue'
import LoadState from '@/components/LoadState.vue'
import { MAX_DIGEST_TIMES, TIMEZONES, toForm, toPatch, validate, type PrefsField, type PrefsForm } from '@/utils/assistantSettings'
import { errorMessage } from '@/utils/errors'

const props = defineProps<{ name: string; runtime: string | null }>()
const emit = defineEmits<{ deprovisioned: [] }>()
const { t } = useI18n()

const WEEKDAYS = [1, 2, 3, 4, 5, 6, 7]
const prefs = ref<AssistantPrefs | null>(null)
const form = reactive<PrefsForm>({ timezone: '', always_on: true, work_start: '', work_end: '', workdays: [], focus_chats: [], chat_scope: 'all', ignored_chats: [], managed_chats: [], digest_times: '', quiet_enabled: true, quiet_start: '', quiet_end: '', follow_platform: true, daily_turn_budget: 0 })
const errors = ref<Partial<Record<PrefsField, string>>>({})
const error = ref(''), loading = ref(false), saving = ref(false)
const RANGES: MessageRange[] = ['all', 'group', 'p2p', 'none']
const range = ref<MessageRange>('all'), rangeSaving = ref(false), rangeLink = ref('')

/** 时区下拉：三个常用的，加上已存而不在其中的（保持原样，可以继续用）。 */
const zones = computed(() => (prefs.value && !(TIMEZONES as readonly string[]).includes(prefs.value.timezone) ? [...TIMEZONES, prefs.value.timezone] : [...TIMEZONES]))
const { te } = useI18n()
function zoneLabel(zone: string) {
  const key = 'assistant.settings.zones.' + zone.replace(/\//g, '_')
  return te(key) ? `${t(key)}（${zone}）` : zone
}
/** 这一项的错误提示；没有错误是空串（el-form-item 不显示）。 */
const fieldError = (field: PrefsField) => (errors.value[field] ? t('assistant.settings.errors.' + errors.value[field]) : '')
function apply(data: AssistantPrefs) {
  prefs.value = data
  range.value = data.authorization?.message_range ?? 'all'
  Object.assign(form, toForm(data))
  errors.value = {}
}
async function load() {
  loading.value = true; error.value = ''
  try { apply(await myAssistant.settings()) }
  catch (e) { error.value = errorMessage(e) }
  finally { loading.value = false }
}
async function save() {
  if (!prefs.value || saving.value) return
  errors.value = validate(form, prefs.value)
  if (Object.keys(errors.value).length) return
  const patch = toPatch(form, prefs.value)
  if (!Object.keys(patch).length) { ElMessage.info(t('assistant.settings.nothingChanged')); return }
  saving.value = true
  try { apply(await myAssistant.saveSettings(patch)); ElMessage.success(t('assistant.settings.saved')) }
  catch (e) { ElMessage.error(errorMessage(e)) }
  finally { saving.value = false }
}
const connected = computed(() => prefs.value?.authorization.status === 'connected')
const sameRange = computed(() => range.value === prefs.value?.authorization.message_range)
/** 改消息范围要重新授权：旧授权当场作废，先确认。授权没生效时可以按现在的范围重新授权，没有可作废的，不用确认。 */
async function changeRange() {
  if (!prefs.value || rangeSaving.value || (sameRange.value && connected.value)) return
  if (!sameRange.value) {
    try {
      await ElMessageBox.confirm(t('assistant.settings.rangeConfirm'), t('assistant.settings.messageRange'), { type: 'warning' })
    } catch { return }
  }
  rangeSaving.value = true
  try {
    const { authorization_url } = await myAssistant.changeMessageRange(range.value)
    rangeLink.value = authorization_url
    prefs.value = { ...prefs.value, authorization: { message_range: range.value, status: 'pending', enforced: null } }
    ElMessage.success(t('assistant.settings.rangeStarted'))
  } catch (e) { ElMessage.error(errorMessage(e)) }
  finally { rangeSaving.value = false }
}
/** 停用不可撤销：要所有者原样输入助理的名字才发请求；取消确认框不算失败。 */
async function deprovision() {
  try {
    await ElMessageBox.prompt(t('assistant.settings.deprovisionPrompt', { name: props.name }), t('assistant.settings.danger'), {
      type: 'warning',
      inputValidator: (input: string) => (input ?? '').trim() === props.name || t('assistant.settings.deprovisionMismatch'),
    })
    await myAssistant.deprovision()
    ElMessage.success(t('assistant.settings.deprovisionStarted'))
    emit('deprovisioned')
  } catch (e) { if (e !== 'cancel' && e !== 'close') ElMessage.error(errorMessage(e)) }
}
onMounted(load)
defineExpose({ form, save, load, range, zones, zoneLabel })
</script>
<template>
  <section class="assistant-section">
    <LoadState
      :loading="loading && !prefs"
      :error="error"
      @retry="load"
    />
    <el-form
      v-if="prefs"
      label-width="160px"
      class="assistant-settings"
      @submit.prevent
    >
      <h4 class="settings-section">
        {{ t('assistant.settings.sections.schedule') }}
      </h4>
      <el-form-item
        :label="t('assistant.settings.timezone')"
        :error="fieldError('timezone')"
        :show-message="false"
      >
        <el-select
          v-model="form.timezone"
          style="width: 300px"
          data-test="timezone"
        >
          <el-option
            v-for="zone in zones"
            :key="zone"
            :value="zone"
            :label="zoneLabel(zone)"
          />
        </el-select>
        <div class="hint">
          {{ t('assistant.settings.timezoneHint') }}
        </div>
        <!-- 错误原因自己渲染：el-form-item 的提示走过渡动画，这里要它立刻、稳定地出现。 -->
        <div
          v-if="fieldError('timezone')"
          class="field-error"
          role="alert"
          data-test="error-timezone"
        >
          {{ fieldError('timezone') }}
        </div>
      </el-form-item>
      <el-form-item :label="t('assistant.settings.alwaysOn')">
        <el-switch
          v-model="form.always_on"
          data-test="always-on"
        />
        <div class="hint">
          {{ t('assistant.settings.alwaysOnHint') }}
        </div>
      </el-form-item>
      <!-- 全天候时工作时段与工作日置灰但保留：改回按工作时段时直接生效，「下班」也按它找下一个上班时刻。 -->
      <el-form-item
        :label="t('assistant.settings.workStart')"
        :error="fieldError('work_start')"
        :show-message="false"
      >
        <el-input
          v-model="form.work_start"
          placeholder="09:30"
          style="width: 120px"
          :disabled="form.always_on"
        />
        <!-- 错误原因自己渲染：el-form-item 的提示走过渡动画，这里要它立刻、稳定地出现。 -->
        <div
          v-if="fieldError('work_start')"
          class="field-error"
          role="alert"
          data-test="error-work_start"
        >
          {{ fieldError('work_start') }}
        </div>
      </el-form-item>
      <el-form-item
        :label="t('assistant.settings.workEnd')"
        :error="fieldError('work_end')"
        :show-message="false"
      >
        <el-input
          v-model="form.work_end"
          placeholder="19:00"
          style="width: 120px"
          :disabled="form.always_on"
        />
        <!-- 错误原因自己渲染：el-form-item 的提示走过渡动画，这里要它立刻、稳定地出现。 -->
        <div
          v-if="fieldError('work_end')"
          class="field-error"
          role="alert"
          data-test="error-work_end"
        >
          {{ fieldError('work_end') }}
        </div>
      </el-form-item>
      <el-form-item
        :label="t('assistant.settings.workdays')"
        :error="fieldError('workdays')"
        :show-message="false"
      >
        <el-checkbox-group
          v-model="form.workdays"
          :disabled="form.always_on"
        >
          <el-checkbox
            v-for="day in WEEKDAYS"
            :key="day"
            :value="day"
          >
            {{ t('assistant.settings.weekdays.d' + day) }}
          </el-checkbox>
        </el-checkbox-group>
        <!-- 错误原因自己渲染：el-form-item 的提示走过渡动画，这里要它立刻、稳定地出现。 -->
        <div
          v-if="fieldError('workdays')"
          class="field-error"
          role="alert"
          data-test="error-workdays"
        >
          {{ fieldError('workdays') }}
        </div>
      </el-form-item>
      <h4 class="settings-section">
        {{ t('assistant.settings.sections.notify') }}
      </h4>
      <el-form-item
        :label="t('assistant.settings.digestTimes')"
        :error="fieldError('digest_times')"
        :show-message="false"
      >
        <el-input
          v-model="form.digest_times"
          placeholder="09:00, 13:30, 18:00"
          style="width: 260px"
          data-test="digest-times"
        />
        <div class="hint">
          {{ t('assistant.settings.digestTimesHint', { count: MAX_DIGEST_TIMES }) }}
        </div>
        <!-- 错误原因自己渲染：el-form-item 的提示走过渡动画，这里要它立刻、稳定地出现。 -->
        <div
          v-if="fieldError('digest_times')"
          class="field-error"
          role="alert"
          data-test="error-digest_times"
        >
          {{ fieldError('digest_times') }}
        </div>
      </el-form-item>
      <el-form-item
        :label="t('assistant.settings.quiet')"
        :error="fieldError('quiet_hours')"
        :show-message="false"
      >
        <el-switch
          v-model="form.quiet_enabled"
          data-test="quiet-enabled"
        />
        <!-- 关掉时时段置灰但保留：再打开直接生效。 -->
        <el-input
          v-model="form.quiet_start"
          placeholder="22:00"
          style="width: 100px"
          class="quiet-input"
          :disabled="!form.quiet_enabled"
          data-test="quiet-start"
        />
        <span class="quiet-dash">–</span>
        <el-input
          v-model="form.quiet_end"
          placeholder="08:00"
          style="width: 100px"
          :disabled="!form.quiet_enabled"
          data-test="quiet-end"
        />
        <div class="hint">
          {{ t('assistant.settings.quietHint') }}
        </div>
        <!-- 错误原因自己渲染：el-form-item 的提示走过渡动画，这里要它立刻、稳定地出现。 -->
        <div
          v-if="fieldError('quiet_hours')"
          class="field-error"
          role="alert"
          data-test="error-quiet_hours"
        >
          {{ fieldError('quiet_hours') }}
        </div>
      </el-form-item>
      <h4 class="settings-section">
        {{ t('assistant.settings.sections.chats') }}
      </h4>
      <el-form-item
        :label="t('assistant.settings.focusChats')"
        :error="fieldError('focus_chats')"
        :show-message="false"
      >
        <AssistantChatPicker
          v-model="form.focus_chats"
          groups-only
          :limit="prefs.limits.focus_chats"
          :disabled="prefs.locked"
          data-test="focus-chats"
        />
        <div class="hint">
          {{ t('assistant.settings.focusChatsHint', { count: prefs.limits.focus_chats }) }}
        </div>
        <!-- 错误原因自己渲染：el-form-item 的提示走过渡动画，这里要它立刻、稳定地出现。 -->
        <div
          v-if="fieldError('focus_chats')"
          class="field-error"
          role="alert"
          data-test="error-focus_chats"
        >
          {{ fieldError('focus_chats') }}
        </div>
      </el-form-item>
      <el-form-item
        :label="t('assistant.settings.chatScope')"
        :error="fieldError(form.chat_scope === 'all' ? 'ignored_chats' : 'managed_chats')"
        :show-message="false"
      >
        <el-radio-group
          v-model="form.chat_scope"
          :disabled="prefs.locked"
          data-test="chat-scope"
        >
          <el-radio value="all">
            {{ t('assistant.settings.chatScopeAll') }}
          </el-radio>
          <el-radio value="listed">
            {{ t('assistant.settings.chatScopeListed') }}
          </el-radio>
        </el-radio-group>
        <!-- 两份名单各自保留：切换范围不丢另一份。 -->
        <AssistantChatPicker
          v-if="form.chat_scope === 'all'"
          v-model="form.ignored_chats"
          :disabled="prefs.locked"
        />
        <AssistantChatPicker
          v-else
          v-model="form.managed_chats"
          :disabled="prefs.locked"
        />
        <div class="hint">
          {{ form.chat_scope === 'all'
            ? t('assistant.settings.ignoredChatsHint', { count: prefs.limits.ignored_chats })
            : t('assistant.settings.managedChatsHint', { count: prefs.limits.managed_chats }) }}
        </div>
        <div class="hint">
          {{ t('assistant.settings.chatScopeHint') }}
        </div>
        <!-- 错误原因自己渲染：el-form-item 的提示走过渡动画，这里要它立刻、稳定地出现。 -->
        <div
          v-if="fieldError(form.chat_scope === 'all' ? 'ignored_chats' : 'managed_chats')"
          class="field-error"
          role="alert"
          data-test="error-chat_scope"
        >
          {{ fieldError(form.chat_scope === 'all' ? 'ignored_chats' : 'managed_chats') }}
        </div>
      </el-form-item>
      <el-form-item
        :label="t('assistant.settings.messageRange')"
        data-test="message-range"
      >
        <el-radio-group
          v-model="range"
          :disabled="rangeSaving"
        >
          <el-radio
            v-for="item in RANGES"
            :key="item"
            :value="item"
          >
            {{ t('assistant.settings.ranges.' + item) }}
          </el-radio>
        </el-radio-group>
        <el-button
          v-if="!sameRange || !connected"
          type="primary"
          plain
          class="range-button"
          :loading="rangeSaving"
          data-test="change-range"
          @click="changeRange"
        >
          {{ t(sameRange ? 'assistant.settings.rangeReauthorize' : 'assistant.settings.rangeApply') }}
        </el-button>
        <div class="hint">
          {{ t('assistant.settings.rangeHint') }}
        </div>
        <div
          v-if="!connected"
          class="field-error"
          role="alert"
          data-test="range-not-connected"
        >
          {{ t('assistant.settings.rangeNotConnected') }}
        </div>
        <div
          v-if="prefs.authorization.enforced === false"
          class="field-error"
          role="alert"
          data-test="range-not-enforced"
        >
          {{ t('assistant.settings.rangeNotEnforced') }}
        </div>
        <div
          v-if="rangeLink"
          class="hint"
        >
          <a
            :href="rangeLink"
            target="_blank"
            rel="noopener noreferrer"
            data-test="range-link"
          >{{ t('assistant.settings.rangeLink') }}</a>
        </div>
      </el-form-item>
      <h4 class="settings-section">
        {{ t('assistant.settings.sections.usage') }}
      </h4>
      <el-form-item
        :label="t('assistant.settings.budget')"
        :error="fieldError('daily_turn_budget')"
        :show-message="false"
      >
        <el-checkbox v-model="form.follow_platform">
          {{ t('assistant.settings.budgetFollow', { value: prefs.platform_daily_turn_budget }) }}
        </el-checkbox>
        <!-- el-input-number 清空时发 undefined：保持原值不动。 -->
        <el-input-number
          :model-value="form.daily_turn_budget"
          :min="prefs.limits.budget_min"
          :max="prefs.platform_daily_turn_budget"
          :disabled="form.follow_platform"
          class="budget-input"
          @update:model-value="form.daily_turn_budget = $event ?? form.daily_turn_budget"
        />
        <div class="hint">
          {{ t('assistant.settings.budgetHint', { value: prefs.platform_daily_turn_budget }) }}
        </div>
        <!-- 管理员把平台默认调到了个人值以下：个人值留着，生效的是较小的那个。 -->
        <div
          v-if="prefs.daily_turn_budget !== null && prefs.daily_turn_budget > prefs.platform_daily_turn_budget"
          class="hint"
          data-test="budget-effective"
        >
          {{ t('assistant.settings.budgetEffective', { value: prefs.effective_daily_turn_budget }) }}
        </div>
        <!-- 错误原因自己渲染：el-form-item 的提示走过渡动画，这里要它立刻、稳定地出现。 -->
        <div
          v-if="fieldError('daily_turn_budget')"
          class="field-error"
          role="alert"
          data-test="error-daily_turn_budget"
        >
          {{ fieldError('daily_turn_budget') }}
        </div>
      </el-form-item>
      <el-form-item
        :label="t('assistant.settings.runtime')"
        data-test="settings-runtime"
      >
        {{ props.runtime ?? t('assistant.settings.runtimeNone') }}
      </el-form-item>
      <!-- 表单很长：保存按钮贴在底部，改完哪一项都不用滚回去找。 -->
      <div class="settings-footer">
        <el-button
          type="primary"
          :loading="saving"
          data-test="save-settings"
          @click="save"
        >
          {{ t('assistant.settings.save') }}
        </el-button>
      </div>
    </el-form>
    <AssistantAccessLog />
    <el-alert
      type="error"
      :closable="false"
      show-icon
      class="danger-zone"
      :title="t('assistant.settings.danger')"
    >
      <p>{{ t('assistant.settings.dangerHint') }}</p>
      <el-button
        type="danger"
        plain
        data-test="deprovision"
        @click="deprovision"
      >
        {{ t('assistant.settings.deprovision') }}
      </el-button>
    </el-alert>
  </section>
</template>
<style scoped>
.assistant-settings { max-width: 760px; }
.hint { flex-basis: 100%; color: var(--el-text-color-secondary); font-size: 12px; line-height: 1.6; }
.field-error { flex-basis: 100%; color: var(--el-color-danger); font-size: 12px; line-height: 1.6; }
.budget-input { margin-left: 16px; }
.quiet-input { margin-left: 16px; }
.range-button { margin-left: 16px; }
.quiet-dash { margin: 0 8px; color: var(--el-text-color-secondary); }
.danger-zone { margin-top: 24px; max-width: 760px; }
.settings-section { margin: 24px 0 16px; padding-bottom: 8px; border-bottom: 1px solid var(--el-border-color-lighter); font-size: 14px; font-weight: 600; color: var(--el-text-color-primary); }
.settings-section:first-child { margin-top: 0; }
.settings-footer { position: sticky; bottom: 0; z-index: 2; padding: 12px 0 12px 160px; background: var(--cm-surface, var(--el-bg-color)); border-top: 1px solid var(--el-border-color-lighter); }
@media (max-width: 767px) { .settings-footer { padding-left: 0; } }
</style>
