<script setup lang="ts">
import { computed, nextTick, reactive, ref, watch } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { useI18n } from 'vue-i18n'
import { runtimeSeats, type RuntimeNode, type SeatLogin, type SeatState } from '@/api/runtimeNodes'
import ProviderBadge from '@/components/ProviderBadge.vue'
import QuotaBar from '@/components/QuotaBar.vue'
import { errorMessage } from '@/utils/errors'
import { formatDateTime } from '@/utils/format'
import { quotaWindows as observedQuotaWindows } from '@/utils/runtimeTelemetry'
import { BACKENDS } from '@/utils/models'
import { seatFeedback, useSeatFeedback, waitingForAccount, type DisplaySeat } from '@/stores/seatFeedback'

/** 一台运行时上各 AI 的席位（登录的账号）：添加、登录、切换当前席位、移除。只给平台管理员与 AI 委员会。 */
const props = defineProps<{ node: RuntimeNode; visible: boolean }>()
const emit = defineEmits<{ 'update:visible': [boolean]; changed: [] }>()
const { t } = useI18n()

const PROVIDERS = BACKENDS
const feedback = useSeatFeedback()
const seats = reactive<Record<string, DisplaySeat[]>>({})
const labels = reactive<Record<string, string>>(Object.fromEntries(BACKENDS.map(p => [p, ''])))
const busy = ref('')
watch(() => [props.visible, props.node.capabilities] as const, () => {
  if (!props.visible) return
  for (const provider of PROVIDERS) updateSeats(provider, props.node.capabilities[provider]?.seats ?? [])
}, { immediate: true })

function updateSeats(provider: string, rows: SeatState[]) {
  seats[provider] = seatFeedback(props.node.id, provider, rows, feedback.notices, Date.now())
}

const installed = (provider: string) => props.node.capabilities[provider]?.installed === true
const supported = (provider: string) => props.node.capabilities[provider]?.seat_switch_v1 === true
const seatName = (seat: SeatState) => seat.label || t('runtimeSeats.defaultSeat')
const rowClass = ({ row }: { row: DisplaySeat }) => row.notice ? 'recent-seat' : ''

/** 每个席位显示它的账号此刻的额度（额度按账号记）。升级前的服务端不带 quota：当前席位用实例上的，其它席位用切走时存下的。 */
function quotaWindows(provider: string, seat: SeatState) {
  const backend = props.node.backends.find(b => b.model_provider === provider)
  if (!backend || seat.login === 'required') return []
  const source = seat.quota !== undefined ? seat.quota : (seat.active ? backend : backend.seat_quotas?.[seat.id])
  if (!source) return []
  return observedQuotaWindows(source, provider)
}
/** 已知用完、还没到预计恢复时间的席位：恢复时间；否则为空。 */
function exhaustedUntil(seat: SeatState) {
  const until = seat.quota?.exhausted_until
  return until && Date.parse(until) > Date.now() ? formatDateTime(until) : ''
}
const canProbe = (provider: string, seat: SeatState) =>
  props.node.capabilities[provider]?.seat_quota_probe_v1 === true && seat.login === 'ready'
async function refreshQuota(provider: string, seat: SeatState) {
  busy.value = `probe-${seat.id}`
  try {
    const result = await runtimeSeats.probeQuota(props.node.id, provider, seat.id)
    updateSeats(provider, result.seats)
    if (result.observed) ElMessage.success(t('runtimeSeats.quotaRefreshed'))
    else ElMessage.warning(t('runtimeSeats.quotaNoData'))
    emit('changed')
  } catch (error) {
    ElMessage.error(errorMessage(error))
  } finally {
    busy.value = ''
  }
}

async function run(key: string, action: () => Promise<{ seats: SeatState[] }>, provider: string, done: string) {
  busy.value = key
  try {
    updateSeats(provider, (await action()).seats)
    ElMessage.success(done)
    emit('changed')
    return true
  } catch (error) {
    ElMessage.error(errorMessage(error))
    return false
  } finally {
    busy.value = ''
  }
}

async function add(provider: string) {
  const label = labels[provider].trim()
  if (!label || busy.value) return
  let createdId = ''
  const ok = await run(`add-${provider}`, async () => {
    const result = await runtimeSeats.create(props.node.id, provider, label)
    createdId = result.seat_id
    feedback.remember(props.node.id, provider, { id: result.seat_id, label, account: '' }, false)
    return result
  }, provider, t('runtimeSeats.created', { name: label }))
  if (!ok) return
  labels[provider] = ''
  await nextTick()
  document.getElementById(`seat-${provider}-${createdId}`)?.scrollIntoView?.({ block: 'nearest' })
}

async function activate(provider: string, seat: SeatState) {
  try {
    await ElMessageBox.confirm(t('runtimeSeats.activateConfirm', { provider: t(`bots.backend.${provider}`), name: seatName(seat) }), t('runtimeSeats.activate'), { type: 'warning' })
  } catch { return }
  await run(`activate-${seat.id}`, () => runtimeSeats.activate(props.node.id, provider, seat.id), provider, t('runtimeSeats.activated'))
}

async function pause(provider: string, seat: SeatState) {
  try {
    await ElMessageBox.confirm(t('runtimeSeats.pauseConfirm', { provider: t(`bots.backend.${provider}`), name: seatName(seat) }), t('runtimeSeats.pause'), { type: 'warning' })
  } catch { return }
  busy.value = `pause-${seat.id}`
  try {
    const result = await runtimeSeats.pause(props.node.id, provider, seat.id)
    updateSeats(provider, result.seats)
    if (result.moving) ElMessage.success(t('runtimeSeats.pausedMoving'))
    else if (seat.active && result.auto_switch_mode !== 'on') ElMessage.warning(t('runtimeSeats.pausedNoSwitch'))
    else ElMessage.success(t('runtimeSeats.pausedDone'))
    emit('changed')
  } catch (error) {
    ElMessage.error(errorMessage(error))
  } finally {
    busy.value = ''
  }
}

async function resume(provider: string, seat: SeatState) {
  await run(`resume-${seat.id}`, () => runtimeSeats.resume(props.node.id, provider, seat.id), provider, t('runtimeSeats.resumed'))
}

async function remove(provider: string, seat: SeatState) {
  try {
    await ElMessageBox.confirm(t('runtimeSeats.removeConfirm', { name: seatName(seat) }), t('runtimeSeats.remove'), { type: 'warning' })
  } catch { return }
  await run(`remove-${seat.id}`, async () => {
    const result = await runtimeSeats.remove(props.node.id, provider, seat.id)
    feedback.forget(props.node.id, provider, seat.id)
    return result
  }, provider, t('runtimeSeats.removed'))
}

const login = reactive({ visible: false, provider: '', seat: null as SeatState | null, data: null as SeatLogin | null, code: '', method: 'oauth' as 'oauth' | 'token' | 'import_token' })
const loginMinutes = computed(() => Math.round((login.data?.expires_in ?? 0) / 60))
// OpenCode 没有浏览器授权：在 OpenCode 控制台生成 OpenCode Go 的 API Key 贴回来。
const loginHint = computed(() => {
  if (login.provider === 'opencode') return t('runtimeSeats.loginOpencodeHint')
  if (login.method === 'token') return t('runtimeSeats.loginTokenHint')
  return login.data?.needs_code ? t('runtimeSeats.loginClaudeHint') : t('runtimeSeats.loginCodexHint')
})
// Claude 的长期令牌（setup-token）：1 年有效，不用每月重登；节点声明支持才给这个入口。
const canUseToken = (provider: string) => provider === 'claude' && props.node.capabilities.claude?.claude_setup_token_v1 === true
/** 长期令牌登录的席位：到期日期；不是长期令牌时为空。 */
function tokenUntil(seat: SeatState) {
  if (seat.auth !== 'token') return ''
  return seat.token_expires_at ? t('runtimeSeats.tokenUntil', { date: formatDateTime(new Date(seat.token_expires_at * 1000).toISOString()) }) : t('runtimeSeats.tokenSeat')
}
/** 正在发起的登录：授权弹窗只有一个，等它打开前不能再登录别的席位。单独记，免得被别的操作清掉。 */
const signingIn = ref('')
async function startLogin(provider: string, seat: SeatState, method: 'oauth' | 'token' = 'oauth') {
  signingIn.value = `${method}-${seat.id}`
  try {
    Object.assign(login, { provider, seat, method, code: '', data: await runtimeSeats.startLogin(props.node.id, provider, seat.id, method), visible: true })
  } catch (error) {
    ElMessage.error(errorMessage(error))
  } finally {
    signingIn.value = ''
  }
}
const canImportToken = (provider: string) => provider === 'claude' && props.node.capabilities.claude?.claude_token_import_v1 === true
const importing = computed(() => login.method === 'import_token')
const pastedToken = computed(() => {
  const text = login.code.trim().replace(/^(?:export\s+)?CLAUDE_CODE_OAUTH_TOKEN\s*=\s*/, '')
  return text.match(/^(['"]?)(sk-ant-oat[0-9]{2}-[A-Za-z0-9_-]{40,})\1$/)?.[2]
})
const wrongField = computed(() => login.provider === 'claude' && !importing.value &&
  /^(?:sk-ant-|(?:export\s+)?CLAUDE_CODE_OAUTH_TOKEN)/.test(login.code.trim()))
function importToken(seat: SeatState, code = '') {
  Object.assign(login, { provider: 'claude', seat, method: 'import_token', code, data: null, visible: true })
}
const canSubmit = computed(() => importing.value ? !!pastedToken.value :
  !!login.data && !wrongField.value && (!login.data.needs_code || !!login.code.trim()))
async function finishLogin() {
  if (!canSubmit.value || !login.seat || busy.value) return
  const { provider, seat, data } = login
  const body = data
    ? { session_id: data.session_id, ...(data.needs_code ? { code: login.code.trim() } : {}) }
    : { method: 'import_token' as const, token: pastedToken.value! }
  const ok = await run('finish', async () => {
    const result = await runtimeSeats.completeLogin(props.node.id, provider, seat.id, body)
    const reported = result.seats.find(s => s.id === seat.id)
    feedback.remember(props.node.id, provider, { id: seat.id, label: seat.label, account: reported?.account ?? '' }, true)
    return result
  }, provider, t('runtimeSeats.loggedIn', { name: seatName(seat) }))
  if (ok) login.visible = false
}
</script>

<template>
  <el-dialog
    :model-value="visible"
    :title="t('runtimeSeats.title', { name: node.name })"
    width="1040px"
    @update:model-value="emit('update:visible', $event)"
  >
    <p class="muted">
      {{ t('runtimeSeats.hint') }}
    </p>
    <section
      v-for="provider in PROVIDERS"
      :key="provider"
      class="seat-provider"
      :data-test="`seats-${provider}`"
    >
      <h4><ProviderBadge :provider="provider" /></h4>
      <p
        v-if="!installed(provider)"
        class="muted"
      >
        {{ t('runtimeSeats.notInstalled') }}
      </p>
      <el-alert
        v-else-if="!supported(provider)"
        type="info"
        :closable="false"
        :title="t('runtimeSeats.upgrade')"
      />
      <template v-else>
        <el-table
          :data="seats[provider]"
          row-key="id"
          :row-class-name="rowClass"
        >
          <el-table-column
            :label="t('runtimeSeats.label')"
            min-width="145"
          >
            <template #default="{ row }: { row: DisplaySeat }">
              <span :id="`seat-${provider}-${row.id}`">{{ seatName(row) }}</span>
              <el-tag
                v-if="row.notice === 'created'"
                size="small"
                class="seat-current"
              >
                {{ t('runtimeSeats.justAdded') }}
              </el-tag>
              <el-tag
                v-if="row.active"
                size="small"
                type="success"
                class="seat-current"
              >
                {{ t('runtimeSeats.current') }}
              </el-tag>
              <el-tag
                v-if="row.paused"
                size="small"
                type="danger"
                class="seat-current"
                :data-test="`paused-${row.id}`"
              >
                {{ t('runtimeSeats.paused') }}
              </el-tag>
            </template>
          </el-table-column>
          <el-table-column
            :label="t('runtimeSeats.account')"
            min-width="180"
          >
            <template #default="{ row }: { row: SeatState }">
              {{ row.account || (waitingForAccount(provider, row) ? t('runtimeSeats.waitingAccount') : '—') }}
              <div
                v-if="tokenUntil(row)"
                class="muted seat-token"
                :data-test="`token-${row.id}`"
              >
                {{ tokenUntil(row) }}
              </div>
            </template>
          </el-table-column>
          <el-table-column
            :label="t('runtimeSeats.login')"
            width="110"
          >
            <template #default="{ row }: { row: DisplaySeat }">
              <span
                v-if="row.notice === 'authorized'"
                role="status"
              >{{ t('runtimeSeats.authorized') }}</span>
              <span v-else-if="row.notice === 'created'">{{ t('runtimeSeats.pendingLogin') }}</span>
              <span v-else>{{ t(`runtimeNodes.login.${row.login}`) }}</span>
            </template>
          </el-table-column>
          <el-table-column
            :label="t('runtimeSeats.quota')"
            min-width="200"
          >
            <template #default="{ row }: { row: SeatState }">
              <span
                v-if="row.login === 'ready' && !quotaWindows(provider, row).length && !exhaustedUntil(row)"
                class="muted"
              >{{ t('runtimeSeats.noQuota') }}</span>
              <QuotaBar
                v-for="w in quotaWindows(provider, row)"
                :key="w.label"
                inline
                :label="w.label"
                :pct="w.pct"
                :resets-at="w.resetsAt"
                :state="w.state"
                :observed-at="w.observedAt"
              />
              <div
                v-if="exhaustedUntil(row)"
                class="seat-exhausted"
                data-test="seat-exhausted"
              >
                {{ t('runtimeSeats.exhausted', { time: exhaustedUntil(row) }) }}
              </div>
            </template>
          </el-table-column>
          <el-table-column
            :label="t('common.actions')"
            min-width="325"
            class-name="seat-actions"
          >
            <template #default="{ row }: { row: DisplaySeat }">
              <el-button
                :text="row.notice !== 'created'"
                type="primary"
                :disabled="!!busy || !!signingIn"
                :loading="signingIn === `oauth-${row.id}`"
                :data-test="`login-${row.id}`"
                @click="startLogin(provider, row)"
              >
                {{ row.login === 'ready' || row.notice === 'authorized' ? t('runtimeSeats.signInAgain') : t('runtimeSeats.signIn') }}
              </el-button>
              <el-button
                v-if="canUseToken(provider)"
                text
                type="primary"
                :disabled="!!busy || !!signingIn"
                :loading="signingIn === `token-${row.id}`"
                :data-test="`login-token-${row.id}`"
                @click="startLogin(provider, row, 'token')"
              >
                {{ t('runtimeSeats.signInToken') }}
              </el-button>
              <el-button
                v-if="canImportToken(provider)"
                text
                type="primary"
                :disabled="!!busy || !!signingIn"
                :data-test="`import-token-${row.id}`"
                @click="importToken(row)"
              >
                {{ t('runtimeSeats.importToken') }}
              </el-button>
              <el-button
                text
                :disabled="row.active || row.login !== 'ready' || row.paused"
                :title="row.paused ? t('runtimeSeats.pausedActivate') : undefined"
                :loading="busy === `activate-${row.id}`"
                :data-test="`activate-${row.id}`"
                @click="activate(provider, row)"
              >
                {{ t('runtimeSeats.activate') }}
              </el-button>
              <el-button
                v-if="row.paused"
                text
                type="primary"
                :loading="busy === `resume-${row.id}`"
                :data-test="`resume-${row.id}`"
                @click="resume(provider, row)"
              >
                {{ t('runtimeSeats.resume') }}
              </el-button>
              <el-button
                v-else
                text
                type="warning"
                :loading="busy === `pause-${row.id}`"
                :data-test="`pause-${row.id}`"
                @click="pause(provider, row)"
              >
                {{ t('runtimeSeats.pause') }}
              </el-button>
              <el-button
                v-if="canProbe(provider, row)"
                text
                :loading="busy === `probe-${row.id}`"
                :data-test="`probe-${row.id}`"
                @click="refreshQuota(provider, row)"
              >
                {{ t('runtimeSeats.refreshQuota') }}
              </el-button>
              <el-button
                v-if="row.id !== 'default'"
                text
                type="danger"
                :disabled="row.active"
                :loading="busy === `remove-${row.id}`"
                :data-test="`remove-${row.id}`"
                @click="remove(provider, row)"
              >
                {{ t('runtimeSeats.remove') }}
              </el-button>
            </template>
          </el-table-column>
        </el-table>
        <div class="seat-add">
          <el-input
            v-model="labels[provider]"
            :disabled="busy === `add-${provider}`"
            :placeholder="t('runtimeSeats.labelPlaceholder')"
            maxlength="60"
            :data-test="`seat-label-${provider}`"
            @keyup.enter="add(provider)"
          />
          <el-button
            :disabled="!!busy || !labels[provider].trim()"
            :loading="busy === `add-${provider}`"
            :data-test="`seat-add-${provider}`"
            @click="add(provider)"
          >
            {{ t('runtimeSeats.add') }}
          </el-button>
        </div>
      </template>
    </section>

    <el-dialog
      v-model="login.visible"
      append-to-body
      :close-on-click-modal="false"
      :title="t('runtimeSeats.loginTitle', { name: login.seat ? seatName(login.seat) : '' })"
      width="560px"
      @close="login.code = ''"
    >
      <template v-if="importing">
        <p>{{ t('runtimeSeats.importHint') }}</p>
        <el-input
          v-model="login.code"
          type="password"
          autocomplete="new-password"
          placeholder="CLAUDE_CODE_OAUTH_TOKEN"
          data-test="seat-import-token"
          :disabled="!!busy"
          @keyup.enter="finishLogin"
        />
        <p
          v-if="login.code.trim() && !pastedToken"
          role="alert"
        >
          {{ t('runtimeSeats.invalidToken') }}
        </p>
      </template>
      <template v-else-if="login.data">
        <p>{{ loginHint }}</p>
        <p>
          <el-link
            type="primary"
            :href="login.data.authorization_url"
            target="_blank"
            rel="noopener noreferrer"
            data-test="seat-login-link"
          >
            {{ t('runtimeSeats.loginOpen') }}
          </el-link>
          <span class="muted"> · {{ t('runtimeSeats.expires', { n: loginMinutes }) }}</span>
        </p>
        <p
          v-if="login.data.user_code"
          data-test="seat-user-code"
        >
          {{ t('runtimeSeats.userCode') }}：<strong class="user-code">{{ login.data.user_code }}</strong>
        </p>
        <el-input
          v-if="login.data.needs_code"
          v-model="login.code"
          :placeholder="login.provider === 'opencode' ? t('runtimeSeats.apiKey') : t('runtimeSeats.code')"
          :type="login.provider === 'claude' ? 'password' : 'text'"
          autocomplete="off"
          data-test="seat-login-code"
          @keyup.enter="finishLogin"
        />
        <p
          v-if="wrongField"
          role="alert"
        >
          {{ t('runtimeSeats.codeOnly') }}
          <el-button
            v-if="canImportToken(login.provider) && login.seat"
            link
            type="primary"
            data-test="switch-to-import"
            @click="importToken(login.seat, login.code)"
          >
            {{ t('runtimeSeats.importToken') }}
          </el-button>
        </p>
      </template>
      <template #footer>
        <el-button @click="login.visible = false">
          {{ t('common.cancel') }}
        </el-button>
        <el-button
          type="primary"
          :loading="busy === 'finish'"
          :disabled="!canSubmit || !!busy"
          data-test="seat-login-finish"
          @click="finishLogin"
        >
          {{ importing ? t('runtimeSeats.verifyToken') : login.data?.needs_code ? t('runtimeSeats.finish') : t('runtimeSeats.codexDone') }}
        </el-button>
      </template>
    </el-dialog>
  </el-dialog>
</template>

<style scoped>
.seat-provider { margin-top: 16px; }
.seat-provider h4 { margin: 0 0 8px; }
.seat-provider :deep(.recent-seat) { --el-table-tr-bg-color: var(--el-color-primary-light-9); }
.seat-provider :deep(.seat-actions .cell) { display: flex; flex-wrap: wrap; gap: 4px; }
.seat-provider :deep(.seat-actions .el-button) { margin: 0; padding-inline: 8px; }
.seat-current { margin-left: 6px; }
.seat-exhausted { color: var(--el-color-danger); font-size: 12px; }
.seat-token { font-size: 12px; }
.seat-add { display: flex; gap: 8px; margin-top: 8px; max-width: 420px; }
.user-code { font-family: var(--el-font-family-mono, monospace); font-size: 18px; letter-spacing: 2px; }
</style>
