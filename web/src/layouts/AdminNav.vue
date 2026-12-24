<script setup lang="ts">
// 侧边导航：电脑端固定在左侧，手机 / 窄屏在抽屉里用同一份，样式保持一致。
import BrandLogo from '@/components/BrandLogo.vue'
import { CircleCheck, Close, Grid, User, Collection, Timer, AlarmClock, ChatDotRound, ChatLineRound, DataLine, DocumentChecked, Bell, Monitor, Reading, Setting, Connection, Document, Key, Lock, OfficeBuilding, Tickets, Service, Avatar, Operation, MagicStick, Switch, Opportunity } from '@element-plus/icons-vue'
import { useI18n } from 'vue-i18n'
import { useAuthStore } from '@/stores/auth'
import type { MenuItem } from './AdminLayout.vue'

defineProps<{ groups: { key: string, items: MenuItem[] }[], activePath: string, needsMe: number, closable?: boolean }>()
defineEmits<{ close: [] }>()
const { t } = useI18n()
const auth = useAuthStore()
const icons: Record<string, typeof Grid> = { myAssistant: Service, assistants: Avatar, knowledge: Reading, bots: User, skills: Collection, cron: Timer, selfReminders: AlarmClock, myAdvice: Opportunity, myWecom: ChatLineRound, myCredentials: Lock, myApiTokens: Key, chatLogs: ChatDotRound, workTasks: Tickets, repoGates: CircleCheck, batches: Operation, statistics: DataLine, skillApprovals: DocumentChecked, announcements: Bell, releaseNotes: MagicStick, relays: Connection, autoSwitch: Switch, modelProviders: Connection, runtime: Monitor, users: User, apps: Connection, audit: Document, systems: OfficeBuilding, credentials: Key, settings: Setting }
const organizationKeys = ['users', 'apps', 'systems', 'credentials']
</script>
<template>
  <div class="brand-row">
    <router-link
      class="brand"
      to="/"
    >
      <BrandLogo :size="36" /><span>CoreMan<small>{{ t('app.subtitle') }}</small></span>
    </router-link>
    <el-button
      v-if="closable"
      class="nav-close"
      text
      :icon="Close"
      :aria-label="t('workspace.closeNavigation')"
      @click="$emit('close')"
    />
  </div>
  <el-menu
    router
    :default-active="activePath"
    :default-openeds="['organization']"
  >
    <el-menu-item index="/">
      <el-icon><Grid /></el-icon><span>{{ t('menu.home') }}</span>
    </el-menu-item>
    <el-menu-item-group
      v-for="group in groups"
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
          <el-badge
            v-if="item.key === 'workTasks' && needsMe"
            :value="needsMe"
            class="menu-badge"
            data-test="menu-needs-me"
          />
        </el-menu-item>
      </template>
    </el-menu-item-group>
  </el-menu>
  <div class="aside-footer">
    {{ t('workspace.scope') }}<br><strong>{{ auth.user?.display_name }}</strong>
  </div>
</template>
<style scoped>
.brand-row { display: flex; align-items: flex-start; justify-content: space-between; gap: 8px; }
.brand { display: flex; align-items: center; gap: 12px; padding: 0 12px 20px; color: var(--cm-text); font-size: 21px; font-weight: 700; text-decoration: none; }
.brand small { display: block; font-size: 11px; font-weight: 400; color: var(--cm-muted); letter-spacing: 1px; }
.nav-close { margin-top: 4px; font-size: 18px; }
.el-menu { border: 0; background: transparent; }
:deep(.el-menu-item), :deep(.el-sub-menu__title) { position: relative; height: 38px; line-height: 38px; border-radius: 7px; padding-left: 12px !important; margin-bottom: 2px; font-size: 14px; }
:deep(.el-menu-item .el-icon), :deep(.el-sub-menu__title .el-icon) { color: var(--cm-muted); }
:deep(.el-menu-item.is-active) { background: var(--cm-brand-soft); font-weight: 600; }
:deep(.el-menu-item.is-active .el-icon) { color: var(--el-color-primary); }
:deep(.el-menu-item.is-active)::before { content: ''; position: absolute; left: 0; top: 9px; bottom: 9px; width: 3px; border-radius: 0 3px 3px 0; background: var(--el-color-primary); }
:deep(.el-menu-item-group) { margin-top: 12px; padding-top: 12px; border-top: 1px solid var(--cm-border); }
:deep(.el-menu-item-group__title) { padding: 2px 12px 6px; font-size: 12px; font-weight: 600; letter-spacing: .5px; line-height: 18px; color: var(--cm-text); opacity: .62; }
:deep(.el-sub-menu .el-menu-item) { min-width: 0; height: 34px; line-height: 34px; padding-left: 42px !important; font-size: 13px; }
/* 「任务」上待我处理的数字：靠右，在菜单项里上下居中。 */
.menu-badge { display: flex; margin-left: auto; }
.aside-footer { border-top: 1px solid var(--cm-border); padding: 16px 12px 4px; margin-top: 24px; color: var(--cm-muted); font-size: 12px; }
</style>
