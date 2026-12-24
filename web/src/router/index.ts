import { ElMessage, ElMessageBox } from 'element-plus'
import { createRouter, createWebHistory } from 'vue-router'
import { setUnauthorizedHandler } from '@/api/client'
import { onboarding } from '@/api/onboarding'
import { i18n } from '@/i18n'
import { installPageMemory, pageScrollBehavior } from '@/composables/usePageMemory'
import { useAuthStore } from '@/stores/auth'
import { markOnboardingChecked, onboardingCheckedFor } from './onboardingCheck'

declare module 'vue-router' {
  interface RouteMeta {
    public?: boolean
    roles?: string[]
  }
}

export { resetOnboardingCheck } from './onboardingCheck'

export const router = createRouter({
  history: createWebHistory(),
  // 任务列表与任务页：返回时回到原处（见 usePageMemory）；其余页面不变。
  scrollBehavior: pageScrollBehavior(['work-tasks', 'work-task']),
  routes: [
    { path: '/login', name: 'login', component: () => import('@/views/LoginView.vue'), meta: { public: true } },
    // 单个任务是独立页面，不套管理台布局：飞书里点开快；带 ?format=md 时只给纯文本。
    { path: '/work-tasks/:code', name: 'work-task', component: () => import('@/views/WorkTaskDetailView.vue') },
    {
      path: '/',
      component: () => import('@/layouts/AdminLayout.vue'),
      children: [
        { path: ':pathMatch(.*)*', name: 'not-found', component: () => import('@/views/NotFoundView.vue') },
        { path: '', name: 'home', component: () => import('@/views/HomeView.vue') },
        { path: 'setup', name: 'setup', component: () => import('@/views/SetupView.vue'), meta: { roles: ['platform_admin'] } },
        { path: 'self-reminders', name: 'self-reminders', component: () => import('@/views/SelfRemindersView.vue') },
        { path: 'my-advice', name: 'my-advice', component: () => import('@/views/MyAdviceView.vue') },
        { path: 'my-assistant', name: 'my-assistant', component: () => import('@/views/MyAssistantView.vue') },
        { path: 'my-feishu', name: 'my-feishu', component: () => import('@/views/MyFeishuView.vue') },
        { path: 'my-wecom', name: 'my-wecom', component: () => import('@/views/MyWecomView.vue') },
        { path: 'my-credentials', name: 'my-credentials', component: () => import('@/views/MyCredentialsView.vue') },
        { path: 'my-credentials/requests/:id', name: 'credential-request', component: () => import('@/views/CredentialRequestView.vue') },
        { path: 'my-api-tokens', name: 'my-api-tokens', component: () => import('@/views/MyApiTokensView.vue') },
        { path: 'api-tasks-guide', name: 'api-tasks-guide', component: () => import('@/views/ApiTasksGuideView.vue') },
        { path: 'statistics', name: 'statistics', component: () => import('@/views/StatisticsView.vue') },
        { path: 'batches', name: 'batches', component: () => import('@/views/SystemBatchesView.vue') },
        { path: 'systems', name: 'systems', component: () => import('@/views/SystemsView.vue'), meta: { roles: ['ai_committee', 'platform_admin'] } },
        { path: 'credentials', name: 'credentials', component: () => import('@/views/CredentialsView.vue'), meta: { roles: ['ai_committee', 'platform_admin'] } },
        { path: 'users', name: 'users', component: () => import('@/views/UsersView.vue') },
        { path: 'bots', name: 'bots', component: () => import('@/views/BotsView.vue') },
        { path: 'bots/:id', name: 'bot-detail', component: () => import('@/views/BotDetailView.vue') },
        { path: 'relays', redirect: '/runtimes' },
        { path: 'runtimes', name: 'relays', component: () => import('@/views/RuntimeNodesView.vue') },
        {
          path: 'auto-switch',
          name: 'auto-switch',
          component: () => import('@/views/AutoSwitchEventsView.vue'),
          meta: { roles: ['ai_committee', 'platform_admin'] },
        },
        {
          path: 'model-providers',
          name: 'model-providers',
          component: () => import('@/views/ModelProvidersView.vue'),
          meta: { roles: ['ai_committee', 'platform_admin'] },
        },
        { path: 'skills', name: 'skills', component: () => import('@/views/SkillsView.vue') },
        { path: 'skill-approvals', name: 'skill-approvals', component: () => import('@/views/SkillApprovalsView.vue'), meta: { roles: ['ai_committee', 'platform_admin'] } },
        { path: 'cron', name: 'cron', component: () => import('@/views/CronView.vue') },
        { path: 'chat-logs', name: 'chat-logs', component: () => import('@/views/ChatLogsView.vue') },
        { path: 'work-tasks', name: 'work-tasks', component: () => import('@/views/WorkTasksView.vue') },
        {
          path: 'repo-gates',
          name: 'repo-gates',
          component: () => import('@/views/RepoGatesView.vue'),
          meta: { roles: ['ai_committee', 'platform_admin'] },
        },
        { path: 'release-notes', name: 'release-notes', component: () => import('@/views/ReleaseNotesView.vue') },
        {
          path: 'announcements',
          name: 'announcements',
          component: () => import('@/views/AnnouncementsView.vue'),
          meta: { roles: ['ai_committee', 'platform_admin'] },
        },
        {
          path: 'runtime',
          name: 'runtime',
          component: () => import('@/views/RuntimeView.vue'),
          meta: { roles: ['team_lead', 'ai_committee', 'platform_admin'] },
        },
        {
          path: 'assistants',
          name: 'assistants',
          component: () => import('@/views/AssistantsView.vue'),
          meta: { roles: ['ai_committee', 'platform_admin'] },
        },
        {
          path: 'apps',
          name: 'apps',
          component: () => import('@/views/PlatformAppsView.vue'),
          meta: { roles: ['platform_admin'] },
        },
        {
          path: 'audit',
          name: 'audit',
          component: () => import('@/views/AuditLogsView.vue'),
          meta: { roles: ['ai_committee', 'platform_admin'] },
        },
        {
          path: 'knowledge',
          name: 'knowledge',
          component: () => import('@/views/KnowledgeView.vue'),
          meta: { roles: ['ai_committee', 'platform_admin'] },
        },
        {
          path: 'settings',
          name: 'settings',
          component: () => import('@/views/SettingsView.vue'),
          meta: { roles: ['ai_committee', 'platform_admin'] },
        },
      ],
    },
  ],
})

installPageMemory(router)

setUnauthorizedHandler(() => {
  const auth = useAuthStore()
  // 初始 fetchMe 尚未完成时（auth.loaded === false），这里收到的 401 是 beforeEach 守卫探测登录态
  // 触发的，此时对应的导航还没提交（currentRoute 可能仍是 START_LOCATION），若在此处抢先 push 登录页，
  // 会用错误的 redirect 冲掉守卫本该完成的导航（例如丢失 /login?error=... 上的 error 参数，或深链接
  // 的目标路径）。守卫自身已经会在 fetchMe 结束后根据登录态跳转登录页并带上正确的 redirect，
  // 所以这种情况下必须保持 no-op。
  if (!auth.loaded) return
  const cur = router.currentRoute.value
  if (cur.name !== 'login') {
    auth.user = null
    router.push({ name: 'login', query: { redirect: cur.fullPath } })
  }
})

// 发布后旧页面里的懒加载分片已被新哈希替换，import 会 404，导航被静默拒绝，表现为菜单点了没反应。
// 遇到这种错误就整页跳到目标地址，顺便拿到新版本；同一目标 10 秒内只重载一次，避免分片真缺失时循环刷新。
const CHUNK_ERROR = /dynamically imported module|Importing a module script failed|Unable to preload CSS/
const CHUNK_RELOAD_KEY = 'coreman.chunkReload'
router.onError((error, to) => {
  if (!CHUNK_ERROR.test(String(error?.message ?? error))) return
  try {
    const last = JSON.parse(sessionStorage.getItem(CHUNK_RELOAD_KEY) ?? 'null') as { path: string, at: number } | null
    if (last && last.path === to.fullPath && Date.now() - last.at < 10_000) return
    sessionStorage.setItem(CHUNK_RELOAD_KEY, JSON.stringify({ path: to.fullPath, at: Date.now() }))
  } catch { /* unavailable storage */ }
  window.location.assign(to.fullPath)
})

router.beforeEach(async (to) => {
  const auth = useAuthStore()
  if (!auth.loaded) {
    try {
      await auth.fetchMe()
    } catch (e) {
      // 后端出错或网络不通不等于未登录（fetchMe 只把 401 当未登录）：不跳登录页，停在原地说明，
      // 点「重新加载」整页重试。loaded 复位：登录态仍未知，下一次导航要重新探测，不能按未登录处理。
      console.error('fetchMe failed, login state unknown', e)
      auth.loaded = false
      const t = i18n.global.t
      void ElMessageBox.alert(t('common.serviceUnavailableHint'), t('common.serviceUnavailable'), {
        type: 'error', confirmButtonText: t('workspace.retry'), showClose: false,
      }).then(() => window.location.reload())
      return false
    }
  }
  if (!to.meta.public && !auth.user) return { name: 'login', query: { redirect: to.fullPath } }
  if (to.name === 'login' && auth.user) return { name: 'home' }
  if (to.meta.roles && auth.user && !to.meta.roles.includes(auth.user.role)) {
    ElMessage.warning(i18n.global.t('common.noPermissionPage'))
    return { name: 'home' }
  }
  if (to.name === 'home' && auth.user?.role === 'platform_admin' && !onboardingCheckedFor(auth.user.id)) {
    markOnboardingChecked(auth.user.id)
    try {
      const status = await onboarding.status()
      if (!status.completed_at) return { name: 'setup' }
    } catch (e) {
      console.error(e)
    }
  }
  return true
})
