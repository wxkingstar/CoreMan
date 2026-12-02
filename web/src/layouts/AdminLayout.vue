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
  { key: 'myAssistant', path: '/my-assistant' },
  { key: 'myFeishu', path: '/my-feishu' },
  { key: 'myWecom', path: '/my-wecom' },
  { key: 'myCredentials', path: '/my-credentials' },
  { key: 'myApiTokens', path: '/my-api-tokens' },
  { key: 'relays', path: '/runtimes' },
  { key: 'autoSwitch', path: '/auto-switch', roles: ['ai_committee', 'platform_admin'] },
  { key: 'skills', path: '/skills' },
  { key: 'skillApprovals', path: '/skill-approvals', roles: ['ai_committee', 'platform_admin'] },
  { key: 'cron', path: '/cron' },
  { key: 'chatLogs', path: '/chat-logs' },
  { key: 'workTasks', path: '/work-tasks' },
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
import BrandLogo from '@/components/BrandLogo.vue'
import { computed, onMounted, ref, watch } from 'vue'
import { Menu as MenuIcon, Close, Grid, User, Collection, Timer, AlarmClock, ChatDotRound, ChatLineRound, DataLine, DocumentChecked, Bell, Monitor, Reading, Setting, Connection, Document, Key, Lock, OfficeBuilding, SwitchButton, Moon, Tickets, Service, Avatar, Operation, MagicStick, Switch } from '@element-plus/icons-vue'
import { useI18n } from 'vue-i18n'
import { useRoute, useRouter } from 'vue-router'
import { auth as authApi } from '@/api/admin'
import { getLocale, setLocale, type Locale } from '@/i18n'
import { DISPLAY_ZONES, displayZone, setDisplayZone } from '@/utils/displayZone'
import { useAuthStore } from '@/stores/auth'
const { t } = useI18n()
const auth = useAuthStore(), router = useRouter(), route = useRoute()
const locale = ref<Locale>(getLocale())
const dark = ref(document.documentElement.classList.contains('dark'))
const mobileOpen = ref(false)
const deployment = ref<'standard' | 'quickstart'>('standard')
onMounted(async () => {
  try {
    deployment.value = (await authApi.providers()).deployment ?? 'standard'
  } catch { /* 取不到就当标准部署，不显示快速体验版提示 */ }
})
const icons: Record<string, typeof Grid> = { myAssistant: Service, assistants: Avatar, knowledge: Reading, bots: User, skills: Collection, cron: Timer, selfReminders: AlarmClock, myWecom: ChatLineRound, myCredentials: Lock, myApiTokens: Key, chatLogs: ChatDotRound, workTasks: Tickets, batches: Operation, statistics: DataLine, skillApprovals: DocumentChecked, announcements: Bell, releaseNotes: MagicStick, relays: Connection, autoSwitch: Switch, runtime: Monitor, users: User, apps: Connection, audit: Document, systems: OfficeBuilding, credentials: Key, settings: Setting }
const groups = [
  { key: 'collaboration', keys: ['bots', 'workTasks', 'batches', 'skills', 'cron', 'chatLogs'] },
  { key: 'personal', keys: ['myAssistant', 'myFeishu', 'myWecom', 'myCredentials', 'myApiTokens', 'selfReminders'] },
  { key: 'governance', keys: ['statistics', 'releaseNotes', 'skillApprovals', 'announcements', 'audit'] },
  { key: 'platform', keys: ['relays', 'autoSwitch', 'runtime', 'assistants', 'knowledge', 'users', 'apps', 'systems', 'credentials', 'settings'] },
]
const organizationKeys = ['users', 'apps', 'systems', 'credentials']
function visible(item: MenuItem): boolean { return !item.roles || !!auth.user && item.roles.includes(auth.user.role as Role) }
const visibleGroups = computed(() => groups.map(group => ({ ...group, items: group.keys.map(key => MENU.find(item => item.key === key)!).filter(visible) })).filter(group => group.items.length))
const activePath = computed(() => route.path.startsWith('/bots/') ? '/bots' : route.path.startsWith('/my-credentials/') ? '/my-credentials' : route.path.startsWith('/work-tasks/') ? '/work-tasks' : route.path === '/api-tasks-guide' ? '/my-api-tokens' : route.path)
const title = computed(() => t('menu.' + (MENU.find(item => item.path === activePath.value)?.key ?? 'home')))
watch(() => route.path, () => { mobileOpen.value = false })
function toggleDark() { dark.value = !dark.value; document.documentElement.classList.toggle('dark', dark.value); try { localStorage.setItem('coreman.dark', dark.value ? '1' : '0') } catch { /* unavailable storage */ } }
// 带 logout 标记：只剩统一登录时登录页会自动跳 SSO，退出后不能被静默登录回去。
async function logout() { await auth.logout(); await router.push({ name: 'login', query: { logout: '1' } }) }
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
      <router-link
        class="brand"
        to="/"
      >
        <BrandLogo :size="36" /><span>CoreMan<small>{{ t('app.subtitle') }}</small></span>
      </router-link>
      <el-menu
        router
        :default-active="activePath"
        :default-openeds="['organization']"
      >
        <el-menu-item index="/">
          <el-icon><Grid /></el-icon><span>{{ t('menu.home') }}</span>
        </el-menu-item>
        <el-menu-item-group
          v-for="group in visibleGroups"
          :key="group.key"
          :title="t('workspace.' + group.key)"
        >
          <template
            v-for="item in group.items"
            :key="item.key"
          >
            <el-sub-menu
              v-if="item.key === 'users'"
              index="organization"
            >
              <template #title>
                <el-icon><OfficeBuilding /></el-icon><span>{{ t('workspace.organization') }}</span>
              </template>
              <el-menu-item
                v-for="child in group.items.filter(row => organizationKeys.includes(row.key))"
                :key="child.key"
                :index="child.path"
              >
                {{ t('menu.' + child.key) }}
              </el-menu-item>
            </el-sub-menu>
            <el-menu-item
              v-else-if="!organizationKeys.includes(item.key)"
              :index="item.path"
            >
              <el-icon>
                <svg
                  v-if="item.key === 'myFeishu'"
                  viewBox="0 0 24 24"
                  fill="none"
                  aria-hidden="true"
                  class="feishu-menu-icon"
                >
                  <path
                    fill="currentColor"
                    d="M2 5.2c3.5.5 6.6 2.1 9.3 4.6L20.8 3l-5.7 10.3c-1.3 2.3-3.8 3.2-6.1 1.9L2 5.2Z"
                  />
                  <path
                    fill="currentColor"
                    opacity=".7"
                    d="m3.3 12.2 5.8 4.4c2.1 1.6 4.9 1.2 6.5-.7l4.4-5.1-3.1 7.8c-.5 1.3-1.9 2.1-3.3 1.9-4.4-.6-7.7-3.5-10.3-8.3Z"
                  />
                </svg>
                <component
                  :is="icons[item.key]"
                  v-else
                />
              </el-icon><span>{{ t('menu.' + item.key) }}</span>
            </el-menu-item>
          </template>
        </el-menu-item-group>
      </el-menu>
      <div class="aside-footer">
        {{ t('workspace.scope') }}<br><strong>{{ auth.user?.display_name }}</strong>
      </div>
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
        <router-view :key="route.path" />
      </el-main>
    </el-container>
    <el-drawer
      v-model="mobileOpen"
      direction="ltr"
      size="280px"
      :title="t('app.title')"
      class="mobile-navigation"
    >
      <nav :aria-label="t('workspace.navigation')">
        <router-link
          class="mobile-link"
          to="/"
        >
          {{ t('menu.home') }}
        </router-link>
        <section
          v-for="group in visibleGroups"
          :key="group.key"
        >
          <h3>{{ t('workspace.' + group.key) }}</h3><router-link
            v-for="item in group.items"
            :key="item.key"
            :to="item.path"
            class="mobile-link"
            :aria-current="activePath === item.path ? 'page' : undefined"
          >
            {{ t('menu.' + item.key) }}
          </router-link>
        </section>
      </nav>
      <template #footer>
        <el-button
          :icon="Close"
          @click="mobileOpen = false"
        >
          {{ t('workspace.closeNavigation') }}
        </el-button>
      </template>
    </el-drawer>
  </el-container>
</template>
<style scoped>
.layout { min-height: 100vh; }
.aside { position: sticky; top: 0; height: 100vh; overflow-y: auto; border-right: 1px solid var(--cm-border); background: var(--cm-surface); padding: 24px 12px 12px; flex-shrink: 0; }
.brand { display: flex; align-items: center; gap: 12px; padding: 0 12px 20px; color: var(--cm-text); font-size: 21px; font-weight: 700; text-decoration: none; }
.brand small { display: block; font-size: 11px; font-weight: 400; color: var(--cm-muted); letter-spacing: 1px; }
.el-menu { border: 0; background: transparent; }
:deep(.el-menu-item), :deep(.el-sub-menu__title) { position: relative; height: 38px; line-height: 38px; border-radius: 7px; padding-left: 12px !important; margin-bottom: 2px; font-size: 14px; }
:deep(.el-menu-item .el-icon), :deep(.el-sub-menu__title .el-icon) { color: var(--cm-muted); }
:deep(.el-menu-item.is-active) { background: var(--cm-brand-soft); font-weight: 600; }
:deep(.el-menu-item.is-active .el-icon) { color: var(--el-color-primary); }
:deep(.el-menu-item.is-active)::before { content: ''; position: absolute; left: 0; top: 9px; bottom: 9px; width: 3px; border-radius: 0 3px 3px 0; background: var(--el-color-primary); }
:deep(.el-menu-item-group) { margin-top: 12px; padding-top: 12px; border-top: 1px solid var(--cm-border); }
:deep(.el-menu-item-group__title) { padding: 2px 12px 6px; font-size: 12px; font-weight: 600; letter-spacing: .5px; line-height: 18px; color: var(--cm-text); opacity: .62; }
:deep(.el-sub-menu .el-menu-item) { min-width: 0; height: 34px; line-height: 34px; padding-left: 42px !important; font-size: 13px; }
.aside-footer { border-top: 1px solid var(--cm-border); padding: 16px 12px 4px; margin-top: 24px; color: var(--cm-muted); font-size: 12px; }
.main-shell { min-width: 0; display: flex; flex-direction: column; }
.header { display: flex; align-items: center; justify-content: space-between; gap: 12px; height: 72px; padding: 0 28px; border-bottom: 1px solid var(--cm-border); background: var(--cm-surface); }
.controls, .breadcrumb { display: flex; gap: 12px; align-items: center; min-width: 0; }
.controls .el-button { margin: 0; } .user-name { color: var(--cm-muted); font-size: 13px; }
.breadcrumb { font-weight: 600; }
.mobile-toggle { display: none; }
.mobile-link { display: block; padding: 10px 12px; border-radius: 7px; color: var(--cm-text); }
.mobile-link[aria-current=page] { background: var(--cm-brand-soft); color: var(--el-color-primary); }
.mobile-navigation h3 { margin: 24px 12px 8px; font-size: 12px; color: var(--cm-muted); }
.skip-link { position: fixed; top: -100px; left: 16px; z-index: 3000; padding: 10px 18px; background: var(--cm-surface); }.skip-link:focus { top: 10px; }
@media(max-width:1023px) { .desktop-nav { display: none; } .mobile-toggle { display: inline-flex; } .header { padding: 0 20px; } }
@media(max-width:600px) { .header { padding: 0 12px; height: 64px; } .controls { gap: 6px; } .user-name, .breadcrumb > span { display: none; } }
</style>
