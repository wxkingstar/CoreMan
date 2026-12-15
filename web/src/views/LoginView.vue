<script setup lang="ts">
import BrandLogo from '@/components/BrandLogo.vue'
import LoginCompanions from '@/components/LoginCompanions.vue'
import LoginScan, { type ScanPlatform } from '@/components/LoginScan.vue'
import { Key, Moon } from '@element-plus/icons-vue'
import type { FormInstance, FormRules } from 'element-plus'
import { ElMessage } from 'element-plus'
import { computed, onMounted, reactive, ref } from 'vue'
import { useI18n } from 'vue-i18n'
import { useRoute, useRouter } from 'vue-router'
import { auth as authApi } from '@/api/admin'
import type { Providers } from '@/api/types'
import { getLocale, setLocale, type Locale } from '@/i18n'
import { useAuthStore } from '@/stores/auth'

const ERROR_KEYS = [
  'invalid_state', 'code_replayed', 'wecom_error', 'feishu_error', 'feishu_not_configured', 'not_member',
  'user_not_found', 'user_disabled', 'rate_limited', 'wecom_not_configured', 'oidc_error', 'oidc_not_configured',
] as const

const { t } = useI18n()
const auth = useAuthStore()
const router = useRouter()
const route = useRoute()
const formRef = ref<FormInstance>()
const dark = ref(document.documentElement.classList.contains('dark'))
function toggleDark() { dark.value = !dark.value; document.documentElement.classList.toggle('dark', dark.value); try { localStorage.setItem('coreman.dark', dark.value ? '1' : '0') } catch { /* storage unavailable */ } }
const passwordFocused = ref(false)
const loading = ref(false)
const form = reactive({ username: '', password: '' })
const locale = ref<Locale>(getLocale())
const providers = ref<Providers | null>(null)
const providersFailed = ref(false)
// 配了扫码登录就以扫码为主，账号密码是次要入口；两个都配时可切换，记住上次选的。
const PLATFORM_KEY = 'coreman.loginPlatform'
const scanPlatforms = computed(() => (['feishu', 'wecom'] as const).filter((p) => providers.value?.[p]))
const scanPlatform = ref<ScanPlatform | null>(null)
const usePassword = ref(false)
// 账号密码（引导管理员）在设置里关掉、或部署时没配时不显示表单。
const passwordOn = computed(() => providers.value?.password !== false)
// 只剩统一登录一种方式：不用挑，整块换成一张居中的 SSO 卡片。
const ssoOnly = computed(() => !!providers.value?.oidc && !scanPlatforms.value.length && !passwordOn.value)
const platformOptions = computed(() => scanPlatforms.value.map((p) => ({ value: p, label: t('login.platforms.' + p) })))

const errorKey = computed(() => {
  const key = route.query.error
  return typeof key === 'string' && (ERROR_KEYS as readonly string[]).includes(key) ? key : null
})
const errorMessage = computed(() => (errorKey.value ? t('login.errors.' + errorKey.value) : ''))

const rules = computed<FormRules>(() => ({
  username: [{ required: true, message: t('login.required', { field: t('login.username') }), trigger: 'blur' }],
  password: [{ required: true, message: t('login.required', { field: t('login.password') }), trigger: 'blur' }],
}))

function pickPlatform(p: ScanPlatform) {
  scanPlatform.value = p
  try { localStorage.setItem(PLATFORM_KEY, p) } catch { /* storage unavailable */ }
}

function wecomRedirect(): string {
  const r = route.query.redirect
  return typeof r === 'string' && r.startsWith('/') ? r : '/'
}

function goWecom(mode: 'qr' | 'oauth') {
  window.location.assign(`/api/auth/wecom/start?mode=${mode}&redirect=${encodeURIComponent(wecomRedirect())}`)
}

function goFeishu() {
  window.location.assign(`/api/auth/feishu/start?redirect=${encodeURIComponent(wecomRedirect())}`)
}

function goOidc() {
  window.location.assign(`/api/auth/oidc/start?redirect=${encodeURIComponent(wecomRedirect())}`)
}

// 只剩统一登录一种方式时，打开登录页直接跳过去，不再停在只有一个按钮的卡片上（飞书等客户端的内置浏览器
// 每个新窗口都是空 cookie，点一次链接就要过一次登录页）。刚跳过又回来（15 秒内，如 cookie 没存上）、
// 带着错误回来、或刚点了退出时不跳，停在卡片上，免得来回跳转或退出后又被静默登录回去。
const OIDC_REDIRECT_KEY = 'coreman.oidcRedirectAt'
const OIDC_LOOP_WINDOW_MS = 15_000

function shouldAutoOidc(): boolean {
  if (errorKey.value || route.query.logout) return false
  try {
    const at = Number(sessionStorage.getItem(OIDC_REDIRECT_KEY))
    if (at > 0 && Date.now() - at < OIDC_LOOP_WINDOW_MS) return false
    sessionStorage.setItem(OIDC_REDIRECT_KEY, String(Date.now()))
  } catch { /* 存不了就不防循环，照常跳 */ }
  return true
}

onMounted(async () => {
  let loaded: Providers = { wecom: false, feishu: false, password: true }
  try {
    loaded = await authApi.providers()
  } catch {
    // 取不到按都没配处理（只剩账号密码），并在卡片上说明是没读到。
    providersFailed.value = true
  }
  // 在企微或飞书客户端里打开（常见于点聊天里的会话链接）时直接走对应的免扫码登录。
  // 跳转期间不渲染登录卡片：内嵌二维码会另领 state，和这次跳转抢同一个绑定 cookie。
  if (!errorKey.value) {
    if (/wxwork/i.test(navigator.userAgent) && loaded.wecom) return goWecom('oauth')
    if (/Lark|Feishu/i.test(navigator.userAgent) && loaded.feishu) return goFeishu()
  }
  if (loaded.oidc && !loaded.feishu && !loaded.wecom && loaded.password === false && shouldAutoOidc()) return goOidc()
  providers.value = loaded
  let saved: string | null = null
  try { saved = localStorage.getItem(PLATFORM_KEY) } catch { /* storage unavailable */ }
  scanPlatform.value = scanPlatforms.value.find((p) => p === saved) ?? scanPlatforms.value[0] ?? null
})

async function submit() {
  if (loading.value) return // 回车提交不经过按钮的 loading 态，需要自己防重入
  const valid = await formRef.value?.validate().catch(() => false)
  if (!valid) return
  loading.value = true
  try {
    await auth.loginBootstrap(form.username, form.password)
    const redirect = typeof route.query.redirect === 'string' ? route.query.redirect : '/'
    // 会话查看页由后端直接渲染，不在前端路由里，只能整页跳过去。
    if (redirect.startsWith('/api/')) window.location.assign(redirect)
    else await router.push(redirect)
  } catch (e) {
    ElMessage.error(e instanceof Error && e.message ? e.message : t('login.failed'))
  } finally {
    loading.value = false
  }
}

function changeLocale(l: Locale) {
  setLocale(l)
}
</script>

<template>
  <div class="login-page">
    <section class="login-story">
      <div class="story-brand">
        <BrandLogo :size="46" /><span>CoreMan</span>
      </div>
      <div class="story-copy">
        <h1>{{ t('login.artTitle') }}</h1><p>{{ t('login.artSubtitle') }}</p>
      </div>
      <LoginCompanions :covering="passwordFocused" />
      <div class="story-footer">
        <span>{{ t('login.artFooter') }}</span><span class="story-spark">✳</span>
      </div>
    </section>
    <section class="login-entry">
      <div class="login-tools">
        <el-button
          :icon="Moon"
          :aria-label="t('workspace.theme')"
          :aria-pressed="dark"
          @click="toggleDark"
        /><el-select
          v-model="locale"
          :aria-label="t('workspace.language')"
          style="width: 110px"
          @change="changeLocale"
        >
          <el-option
            label="中文"
            value="zh"
          /><el-option
            label="日本語"
            value="ja"
          /><el-option
            label="English"
            value="en"
          />
        </el-select>
      </div>
      <el-card
        v-if="providers"
        class="login-card cm-controls-large"
      >
        <el-alert
          v-if="errorKey"
          type="error"
          :title="errorMessage"
          :closable="false"
          class="login-alert"
        />
        <el-alert
          v-if="providersFailed"
          data-test="providers-failed"
          type="warning"
          :title="t('login.providersFailed')"
          :closable="false"
          class="login-alert"
        />
        <div
          v-if="ssoOnly"
          class="sso-only"
          data-test="sso-only"
        >
          <div class="sso-badge">
            <BrandLogo :size="40" />
          </div>
          <h2 class="sso-title">
            {{ t('login.title') }}
          </h2>
          <p class="sso-hint">
            {{ t('login.entryHint') }}
          </p>
          <el-button
            type="primary"
            size="large"
            class="sso-button"
            data-test="oidc-login"
            @click="goOidc"
          >
            <el-icon class="sso-button-icon">
              <Key />
            </el-icon>{{ t('login.useOidc', { name: providers.oidc }) }}
          </el-button>
          <p class="sso-note">
            {{ t('login.ssoNote', { name: providers.oidc }) }}
          </p>
        </div>
        <template v-else>
          <el-button
            v-if="providers.oidc"
            type="primary"
            plain
            class="oidc-login"
            data-test="oidc-login"
            @click="goOidc"
          >
            {{ t('login.useOidc', { name: providers.oidc }) }}
          </el-button>
          <el-segmented
            v-if="platformOptions.length > 1 && !usePassword"
            :model-value="scanPlatform ?? undefined"
            :options="platformOptions"
            block
            class="platform-switch"
            data-test="platform-switch"
            @change="pickPlatform"
          />
          <LoginScan
            v-if="scanPlatform && !usePassword"
            :key="scanPlatform"
            :platform="scanPlatform"
            :redirect="wecomRedirect()"
            :allow-password="passwordOn"
            @account="scanPlatform === 'feishu' ? goFeishu() : goWecom('qr')"
            @password="usePassword = true"
          />
          <template v-else>
            <div class="login-header">
              <BrandLogo :size="42" /><h2 class="login-title">
                {{ t('login.title') }}
              </h2><p>{{ t('login.entryHint') }}</p>
            </div>
            <el-alert
              v-if="providers?.first_run_hint"
              data-test="first-run-hint"
              type="info"
              :closable="false"
              show-icon
              class="login-alert"
            >
              <template #title>
                <i18n-t
                  keypath="onboarding.firstRunHint"
                  tag="span"
                >
                  <template #command>
                    <code>{{ providers?.deployment === 'quickstart' ? 'docker compose run --rm setup-info' : 'deploy/coreman setup-info' }}</code>
                  </template>
                </i18n-t>
              </template>
            </el-alert>
            <el-form
              v-if="passwordOn"
              ref="formRef"
              :model="form"
              :rules="rules"
              label-position="top"
              @submit.prevent
            >
              <el-form-item
                :label="t('login.username')"
                prop="username"
              >
                <el-input
                  v-model="form.username"
                  data-test="username"
                  autocomplete="username"
                />
              </el-form-item>
              <el-form-item
                :label="t('login.password')"
                prop="password"
              >
                <el-input
                  v-model="form.password"
                  data-test="password"
                  type="password"
                  show-password
                  autocomplete="current-password"
                  @focus="passwordFocused = true"
                  @blur="passwordFocused = false"
                  @keyup.enter="submit"
                />
              </el-form-item>
              <el-button
                type="primary"
                native-type="button"
                :loading="loading"
                data-test="submit"
                style="width: 100%"
                @click="submit"
              >
                {{ t('login.submit') }}
              </el-button>
            </el-form>
            <div
              v-if="scanPlatform"
              class="back-to-scan"
            >
              <el-button
                link
                type="primary"
                data-test="back-to-scan"
                @click="usePassword = false"
              >
                {{ t('login.backToScan', { platform: t('login.platforms.' + scanPlatform) }) }}
              </el-button>
            </div>
          </template>
        </template>
      </el-card>
      <p class="entry-footer">
        {{ t('login.entryFooter') }}
      </p>
    </section>
  </div>
</template>

<style scoped>
.login-page { min-height: 100svh; display: grid; grid-template-columns: minmax(0, 1.3fr) minmax(400px, 1fr); background: var(--cm-surface); }
.login-story { position: relative; overflow: hidden; background: #E6EDE3; color: #21483F; padding: 42px 48px 24px; display: flex; flex-direction: column; min-height: 100svh; }
.story-brand { display: flex; align-items: center; gap: 13px; font-size: 27px; font-weight: 720; letter-spacing: -1px; }.story-copy { margin: 58px 0 0; z-index: 1; }.story-copy h1 { font-size: clamp(34px, 3.8vw, 62px); line-height: 1.17; letter-spacing: -2px; white-space: pre-line; font-weight: 650; margin: 0 0 20px; }.story-copy p { color: #506C60; font-size: 15px; max-width: 34em; }
.companion-scene { margin-top: auto; margin-bottom: auto; }.story-footer { display: flex; justify-content: space-between; align-items: center; font-size: 12px; color: #506C60; }.story-spark { font-size: 30px; }
.login-entry { position: relative; display: flex; flex-direction: column; align-items: center; justify-content: center; padding: 100px 48px 64px; min-width: 0; }.login-tools { position: absolute; top: 32px; right: 36px; display: flex; gap: 10px; }.login-tools .el-button { margin: 0; }
.login-card { width: 380px; max-width: 100%; border: 0; background: transparent; overflow: visible; }.login-card :deep(.el-card__body) { padding: 0; }.login-header { display: flex; flex-direction: column; align-items: flex-start; gap: 12px; margin-bottom: 34px; }.login-title { font-size: 29px; font-weight: 650; margin: 12px 0 0; letter-spacing: -1px; }.login-header p { color: var(--cm-muted); font-size: 14px; margin: 0; }.login-header .coreman-logo { display: none; }
.login-card :deep(.el-form-item) { margin-bottom: 24px; }.login-card :deep(.el-form-item__label) { padding-bottom: 9px; }.login-alert { margin-bottom: 20px; }.platform-switch { margin-bottom: 26px; }.back-to-scan { text-align: center; margin-top: 22px; }.entry-footer { position: absolute; bottom: 25px; font-size: 12px; color: var(--cm-muted); margin: 0; }
:global(html.dark) .login-story { background: #243F38; color: #E0EED9; }:global(html.dark) .story-copy p, :global(html.dark) .story-footer { color: #B3CBB8; }
@media(min-width:1600px) { .login-story { padding: 48px 70px 30px; }.story-copy { margin-top: 80px; } }
@media(max-width:1023px) { .login-page { grid-template-columns: minmax(0,1fr) minmax(360px,1fr); }.login-story { padding: 32px 24px 24px; }.story-copy { margin-top: 70px; }.story-copy h1 { font-size: 38px; }.login-entry { padding: 100px 30px 64px; } }
@media(max-width:767px) { .login-page { grid-template-columns: 1fr; }.login-story { min-height: auto; padding: 24px 24px 0; }.story-brand { font-size: 22px; }.story-brand :deep(img) { width: 36px; height: 36px; }.story-copy { margin: 26px 0 0; }.story-copy h1 { font-size: 33px; white-space: pre-line; letter-spacing: -1px; max-width: 12em; }.story-copy p { font-size: 13px; margin-bottom: 0; }.companion-scene { max-width: 430px; margin-top: -6px; }.story-footer { display: none; }.login-entry { padding: 88px 24px 64px; }.login-tools { top: 22px; right: 24px; }.login-header { margin-bottom: 28px; }.login-title { font-size: 26px; margin-top: 0; } }
.oidc-login { width: 100%; margin-bottom: 16px; }
.sso-only { display: flex; flex-direction: column; align-items: center; text-align: center; padding: 40px 32px 32px; border: 1px solid var(--cm-border, var(--el-border-color-lighter)); border-radius: 20px; background: linear-gradient(180deg, color-mix(in srgb, var(--el-color-primary) 7%, transparent), transparent 62%), var(--cm-surface); box-shadow: 0 18px 48px -28px rgba(33, 72, 63, .35); }
.sso-badge { width: 76px; height: 76px; border-radius: 22px; display: grid; place-items: center; background: var(--cm-surface); box-shadow: 0 0 0 8px color-mix(in srgb, var(--el-color-primary) 9%, transparent), 0 8px 22px -10px rgba(33, 72, 63, .45); margin-bottom: 26px; }
.sso-title { font-size: 27px; font-weight: 650; letter-spacing: -1px; margin: 0 0 10px; }.sso-hint { color: var(--cm-muted); font-size: 14px; margin: 0 0 30px; }
.sso-button { width: 100%; height: 48px; font-size: 15px; font-weight: 600; border-radius: 12px; }.sso-button-icon { margin-right: 8px; font-size: 17px; }
.sso-note { color: var(--cm-muted); font-size: 12px; line-height: 1.6; margin: 18px 0 0; }
@media(max-width:767px) { .sso-only { padding: 32px 22px 26px; } }
</style>
