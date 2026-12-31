<script lang="ts">
import type { Role } from '@/api/types'

export interface MenuItem {
  key: string
  path: string
  /** 不填 = 所有登录用户可见；填了就只对这些角色显示（后端路由另有一套同样的守卫）。 */
  roles?: readonly Role[]
}

// 已开放的菜单项。`<script setup>` 里不能 export，所以放在这个普通 script 块中，
// 给 AdminLayout.spec 与后续任务复用同一份角色可见性定义。
export const MENU: readonly MenuItem[] = [
  { key: 'statistics', path: '/statistics' },
  { key: 'bots', path: '/bots' },
  { key: 'selfReminders', path: '/self-reminders' },
  { key: 'myAdvice', path: '/my-advice' },
  { key: 'myAssistant', path: '/my-assistant' },
  { key: 'myFeishu', path: '/my-feishu' },
  { key: 'myWecom', path: '/my-wecom' },
  { key: 'myCredentials', path: '/my-credentials' },
  { key: 'myApiTokens', path: '/my-api-tokens' },
  { key: 'relays', path: '/runtimes' },
  { key: 'autoSwitch', path: '/auto-switch', roles: ['ai_committee', 'platform_admin'] },
  { key: 'modelProviders', path: '/model-providers', roles: ['ai_committee', 'platform_admin'] },
  { key: 'skills', path: '/skills' },
  { key: 'skillApprovals', path: '/skill-approvals', roles: ['ai_committee', 'platform_admin'] },
  { key: 'cron', path: '/cron' },
  { key: 'chatLogs', path: '/chat-logs' },
  { key: 'workTasks', path: '/work-tasks' },
  { key: 'repoGates', path: '/repo-gates', roles: ['ai_committee', 'platform_admin'] },
  { key: 'batches', path: '/batches' },
  { key: 'announcements', path: '/announcements', roles: ['ai_committee', 'platform_admin'] },
  { key: 'releaseNotes', path: '/release-notes' },
  { key: 'runtime', path: '/runtime', roles: ['team_lead', 'ai_committee', 'platform_admin'] },
  { key: 'assistants', path: '/assistants', roles: ['ai_committee', 'platform_admin'] },
  { key: 'knowledge', path: '/knowledge', roles: ['ai_committee', 'platform_admin'] },
  { key: 'users', path: '/users' },
  { key: 'apps', path: '/apps', roles: ['platform_admin'] },
  { key: 'audit', path: '/audit', roles: ['ai_committee', 'platform_admin'] },
  { key: 'systems', path: '/systems', roles: ['ai_committee', 'platform_admin'] },
  { key: 'credentials', path: '/credentials', roles: ['ai_committee', 'platform_admin'] },
  { key: 'settings', path: '/settings', roles: ['ai_committee', 'platform_admin'] },
]
</script>


<script setup lang="ts">
import AdminNav from './AdminNav.vue'
import { computed, onMounted, ref, watch } from 'vue'
import { Menu as MenuIcon, SwitchButton, Moon, Search } from '@element-plus/icons-vue'
import { ElMessage } from 'element-plus'
import { useI18n } from 'vue-i18n'
import { useRoute, useRouter } from 'vue-router'
import { auth as authApi } from '@/api/admin'
import { knowledgeBrowse } from '@/api/knowledge'
import { workTasks } from '@/api/workTasks'
import { getLocale, setLocale, type Locale } from '@/i18n'
import { errorMessage } from '@/utils/errors'
import { DISPLAY_ZONES, displayZone, setDisplayZone } from '@/utils/displayZone'
import { taskJumpOpen } from '@/utils/taskJump'
import { useAuthStore } from '@/stores/auth'
const { t } = useI18n()
const auth = useAuthStore(), router = useRouter(), route = useRoute()
const locale = ref<Locale>(getLocale())
const dark = ref(document.documentElement.classList.contains('dark'))
const mobileOpen = ref(false)
const shortcut = /Mac|iPhone|iPad/.test(navigator.platform) ? '⌘K' : 'Ctrl K'
const deployment = ref<'standard' | 'quickstart'>('standard')
const publicHttp = ref(false)
onMounted(async () => {
  try {
    const info = await authApi.providers()
    deployment.value = info.deployment ?? 'standard'
    publicHttp.value = info.public_http ?? false
  } catch { /* 取不到就当标准部署，不显示部署相关的提示 */ }
})
// 侧栏「任务」上的数字，和任务列表页「待我处理」是同一个数：列表接口每次都带它，这里只取一行。
// 进后台取一次，之后每换一个页面取一次；取不到就不显示，也不提示。
const needsMe = ref(0)
async function loadNeedsMe() {
  try { needsMe.value = (await workTasks.list({ limit: 1 })).needs_me } catch { needsMe.value = 0 }
}
onMounted(loadNeedsMe)
// 知识库平时只给管理员；管理员打开「全体成员可浏览」后其他人也看得到。
const knowledgeOpen = ref(false)
onMounted(async () => {
  if (KNOWLEDGE.roles?.includes(auth.user?.role as Role)) return
  try { knowledgeOpen.value = (await knowledgeBrowse.overview()).open } catch { /* 取不到就不显示 */ }
})
const groups = [
  { key: 'collaboration', keys: ['bots', 'workTasks', 'repoGates', 'batches', 'skills', 'cron', 'chatLogs'] },
  { key: 'personal', keys: ['myAssistant', 'myFeishu', 'myWecom', 'myCredentials', 'myApiTokens', 'selfReminders', 'myAdvice'] },
  { key: 'governance', keys: ['statistics', 'releaseNotes', 'skillApprovals', 'announcements', 'audit'] },
  { key: 'platform', keys: ['relays', 'autoSwitch', 'modelProviders', 'runtime', 'assistants', 'knowledge', 'users', 'apps', 'systems', 'credentials', 'settings'] },
]
const KNOWLEDGE = MENU.find(item => item.key === 'knowledge')!
function visible(item: MenuItem): boolean { return !item.roles || item === KNOWLEDGE && knowledgeOpen.value || !!auth.user && item.roles.includes(auth.user.role as Role) }
const visibleGroups = computed(() => groups.map(group => ({ ...group, items: group.keys.map(key => MENU.find(item => item.key === key)!).filter(visible) })).filter(group => group.items.length))
const activePath = computed(() => route.path.startsWith('/bots/') ? '/bots' : route.path.startsWith('/my-credentials/') ? '/my-credentials' : route.path.startsWith('/work-tasks/') ? '/work-tasks' : route.path === '/api-tasks-guide' ? '/my-api-tokens' : route.path)
const title = computed(() => t('menu.' + (MENU.find(item => item.path === activePath.value)?.key ?? 'home')))
watch(() => route.path, () => { mobileOpen.value = false; void loadNeedsMe() })
function toggleDark() { dark.value = !dark.value; document.documentElement.classList.toggle('dark', dark.value); try { localStorage.setItem('coreman.dark', dark.value ? '1' : '0') } catch { /* unavailable storage */ } }
// 带 logout 标记：只剩统一登录时登录页会自动跳 SSO，退出后不能被静默登录回去。
async function logout() {
  try {
    await auth.logout()
  } catch (e) {
    ElMessage.error(t('layout.logoutFailed', { why: errorMessage(e) }))
    return
  }
  await router.push({ name: 'login', query: { logout: '1' } })
}
</script>
<template>
  <el-container class="layout">
    <a
      class="skip-link"
      href="#main-content"
    >{{ t('workspace.skip') }}</a>
    <el-aside
      width="220px"
      class="aside desktop-nav"
    >
      <AdminNav
        :groups="visibleGroups"
        :active-path="activePath"
        :needs-me="needsMe"
      />
    </el-aside>
    <el-container class="main-shell">
      <el-header class="header">
        <div class="breadcrumb">
          <el-button
            class="mobile-toggle"
            :icon="MenuIcon"
            :aria-label="t('workspace.navigation')"
            @click="mobileOpen = true"
          /><span>{{ title }}</span>
        </div>
        <button
          type="button"
          class="task-search"
          data-test="task-search"
          :aria-label="t('taskJump.title')"
          @click="taskJumpOpen = true"
        >
          <el-icon><Search /></el-icon>
          <span class="task-search-text">{{ t('taskJump.open') }}</span>
          <kbd>{{ shortcut }}</kbd>
        </button>
        <div class="controls">
          <el-select
            v-model="locale"
            :aria-label="t('workspace.language')"
            style="width: 105px"
            @change="setLocale"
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
          <el-select
            :model-value="displayZone"
            :aria-label="t('layout.timezone')"
            data-test="display-zone"
            style="width: 120px"
            @change="setDisplayZone"
          >
            <el-option
              v-for="zone in DISPLAY_ZONES"
              :key="zone"
              :label="t(`layout.zones.${zone}`)"
              :value="zone"
            />
          </el-select>
          <el-button
            :icon="Moon"
            :aria-label="t('workspace.theme')"
            :aria-pressed="dark"
            @click="toggleDark"
          />
          <span class="user-name">{{ auth.user?.display_name }}</span>
          <el-button
            :icon="SwitchButton"
            :aria-label="t('layout.logout')"
            @click="logout"
          />
        </div>
      </el-header>
      <el-main
        id="main-content"
        tabindex="-1"
      >
        <el-alert
          v-if="deployment === 'quickstart'"
          data-test="quickstart-notice"
          type="warning"
          :closable="false"
          :title="t('onboarding.quickstartNotice')"
        />
        <el-alert
          v-if="publicHttp && auth.user?.role === 'platform_admin'"
          data-test="public-http-notice"
          type="warning"
          :closable="false"
          :title="t('onboarding.publicHttpNotice')"
        />
        <router-view :key="route.path" />
      </el-main>
    </el-container>
    <el-drawer
      v-model="mobileOpen"
      direction="ltr"
      size="280px"
      :with-header="false"
      class="mobile-navigation"
    >
      <nav :aria-label="t('workspace.navigation')">
        <AdminNav
          :groups="visibleGroups"
          :active-path="activePath"
          :needs-me="needsMe"
          closable
          @close="mobileOpen = false"
        />
      </nav>
    </el-drawer>
  </el-container>
</template>
<style scoped>
.layout { min-height: 100vh; }
.aside { position: sticky; top: 0; height: 100vh; overflow-y: auto; border-right: 1px solid var(--cm-border); background: var(--cm-surface); padding: 24px 12px 12px; flex-shrink: 0; }
.main-shell { min-width: 0; display: flex; flex-direction: column; }
.header { display: flex; align-items: center; justify-content: space-between; gap: 12px; height: 72px; padding: 0 28px; border-bottom: 1px solid var(--cm-border); background: var(--cm-surface); }
.controls, .breadcrumb { display: flex; gap: 12px; align-items: center; min-width: 0; }
.controls .el-button { margin: 0; } .user-name { color: var(--cm-muted); font-size: 13px; }
.breadcrumb { font-weight: 600; }
.breadcrumb { flex-shrink: 0; }
.task-search { display: flex; align-items: center; gap: 8px; flex: 0 1 320px; min-width: 0; height: var(--cm-control-height); margin: 0 0 0 auto; padding: 0 10px; border: 1px solid var(--cm-border); border-radius: 8px; background: var(--el-fill-color-light); color: var(--cm-muted); font: inherit; font-size: 13px; cursor: pointer; }
.task-search:hover, .task-search:focus-visible { border-color: var(--el-color-primary); }
.task-search-text { flex: 1; min-width: 0; overflow: hidden; text-align: left; white-space: nowrap; text-overflow: ellipsis; }
.task-search kbd { padding: 1px 6px; border: 1px solid var(--cm-border); border-radius: 4px; background: var(--cm-surface); font: inherit; font-size: 11px; white-space: nowrap; }
.mobile-toggle { display: none; }
.skip-link { position: fixed; top: -100px; left: 16px; z-index: 3000; padding: 10px 18px; background: var(--cm-surface); }.skip-link:focus { top: 10px; }
@media(max-width:1023px) { .desktop-nav { display: none; } .mobile-toggle { display: inline-flex; } .header { padding: 0 20px; } }
@media(max-width:600px) { .header { padding: 0 12px; height: 64px; } .controls { gap: 6px; } .user-name, .breadcrumb > span, .task-search-text, .task-search kbd { display: none; } .task-search { flex: 0 0 auto; margin: 0 0 0 auto; } }
</style>
<style>
/* 抽屉挂在 body 下，宽度、留白跟电脑端侧栏一致（窄屏下通用抽屉会撑到 640px，导航不跟着变）。 */
.el-drawer.mobile-navigation { width: min(85vw, 280px) !important; }
.mobile-navigation .el-drawer__body { padding: 24px 12px 12px; }
</style>
