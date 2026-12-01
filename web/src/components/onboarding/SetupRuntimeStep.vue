<script setup lang="ts">
import { computed, reactive, ref } from 'vue'
import { useI18n } from 'vue-i18n'
import { ElMessage } from 'element-plus'
import type { OnboardingNode, OnboardingProvider } from '@/api/onboarding'
import { runtimeNodes } from '@/api/runtimeNodes'
import { errorMessage } from '@/utils/errors'

/** 引导第 2 步：生成安装命令，把运行时装在自己电脑上，并列出每个 CLI 的状态。now 由页面轮询时刷新。 */
const props = defineProps<{ done: boolean; nodes: OnboardingNode[]; now: number }>()
const { t } = useI18n()

const FIVE_MINUTES = 5 * 60 * 1000
// Antigravity 的命令是 agy；运行时只读令牌文件，不读钥匙串，登录时要带这个变量。
const LOGIN_COMMANDS: Record<string, string> = {
  claude: 'claude',
  codex: 'codex login',
  opencode: 'opencode auth login',
  antigravity: 'AGY_CLI_FORCE_FILE_TOKEN_STORAGE=true agy',
}
const isMac = /Mac/i.test(navigator.platform)
const link = reactive({ name: t(isMac ? 'onboarding.runtime.defaultMac' : 'onboarding.runtime.defaultPc'), workspace_root: '~/CoreMan' })
const creating = ref(false)
const installCommand = ref('')
const createdAt = ref<number | null>(null)
const noHeartbeat = computed(() => !props.nodes.length && createdAt.value !== null && props.now - createdAt.value > FIVE_MINUTES)

function cliState(p: OnboardingProvider): 'missing' | 'login' | 'ready' {
  if (!p.installed) return 'missing'
  return p.login === 'ready' ? 'ready' : 'login'
}

async function createLink() {
  const name = link.name.trim()
  const root = link.workspace_root.trim()
  if (!name || !root) {
    ElMessage.error(t('login.required', { field: t(name ? 'onboarding.runtime.root' : 'onboarding.runtime.name') }))
    return
  }
  creating.value = true
  try {
    // 与「运行时管理」生成安装链接的默认选项一致；可见范围用所有人，扫码认领的创建者之后也能编辑员工。
    const created = await runtimeNodes.createLink({
      name, workspace_root: root, team_id: null, visibility: 'all',
      options: { control_proxy: '', environment: 'auto', proxy: '', claude_path: '', codex_path: '', git_hosts: ['github.com'], max_concurrent: 10 },
    })
    // 引导默认带 --replace：这台电脑装过 Runtime 时直接停止并备份旧的再重装，不再让人回终端改命令。
    installCommand.value = withReplace(created.command ?? '')
    createdAt.value = Date.now()
  } catch (e) {
    ElMessage.error(errorMessage(e))
  } finally {
    creating.value = false
  }
}

function withReplace(command: string): string {
  return command.replace(/\| sh$/, '| sh -s -- --replace')
}

async function copyCommand() {
  try {
    await navigator.clipboard.writeText(installCommand.value)
    ElMessage.success(t('common.copied'))
  } catch {
    ElMessage.info(t('runtimeNodes.copyManually'))
  }
}
</script>

<template>
  <el-card
    class="step"
    shadow="never"
  >
    <template #header>
      <span class="step-title">2. {{ t('onboarding.runtime.title') }}</span>
      <el-tag
        :type="done ? 'success' : 'info'"
        size="small"
      >
        {{ done ? t('onboarding.done') : t('onboarding.pending') }}
      </el-tag>
    </template>
    <template v-if="!done">
      <p>{{ t('onboarding.runtime.intro') }}</p>
      <el-form
        label-position="top"
        class="inline-form"
        @submit.prevent
      >
        <el-form-item :label="t('onboarding.runtime.name')">
          <el-input v-model="link.name" />
        </el-form-item>
        <el-form-item :label="t('onboarding.runtime.root')">
          <el-input v-model="link.workspace_root" />
        </el-form-item>
      </el-form>
      <el-button
        type="primary"
        :loading="creating"
        data-test="create-install-link"
        @click="createLink"
      >
        {{ t('onboarding.runtime.create') }}
      </el-button>
      <div
        v-if="installCommand"
        class="command"
      >
        <p>{{ t('onboarding.runtime.command') }}</p>
        <el-input
          :model-value="installCommand"
          type="textarea"
          :rows="2"
          readonly
          data-test="install-command"
        />
        <el-button
          size="small"
          @click="copyCommand"
        >
          {{ t('onboarding.runtime.copy') }}
        </el-button>
        <p
          class="hint"
          data-test="replace-note"
        >
          {{ t('onboarding.runtime.replaceNote') }}
        </p>
      </div>
      <p class="hint">
        {{ isMac ? t('onboarding.runtime.prereqMac') : t('onboarding.runtime.prereqLinux') }}
      </p>
      <p class="hint">
        {{ t('onboarding.runtime.boundary') }}
      </p>
      <p
        v-if="installCommand && !nodes.length"
        class="muted"
      >
        {{ t('onboarding.runtime.waiting') }}
      </p>
      <el-alert
        v-if="noHeartbeat"
        type="warning"
        :closable="false"
        :title="t('onboarding.runtime.noHeartbeat')"
      />
    </template>
    <ul
      v-if="nodes.length"
      class="nodes"
    >
      <li
        v-for="node in nodes"
        :key="node.id"
      >
        <strong>{{ node.name }}</strong>
        <el-tag
          v-if="!node.online"
          type="info"
          size="small"
        >
          {{ t('onboarding.runtime.offline') }}
        </el-tag>
        <ul>
          <li
            v-for="(provider, cli) in node.providers"
            :key="cli"
          >
            <code>{{ cli }}</code>
            <el-tag
              v-if="cliState(provider) === 'ready'"
              type="success"
              size="small"
            >
              {{ t('onboarding.runtime.cliReady') }}
            </el-tag>
            <el-tag
              v-else-if="cliState(provider) === 'login'"
              type="warning"
              size="small"
            >
              {{ t('onboarding.runtime.cliLogin') }}
            </el-tag>
            <el-tag
              v-else
              type="info"
              size="small"
            >
              {{ t('onboarding.runtime.cliMissing') }}
            </el-tag>
            <span
              v-if="cliState(provider) === 'login'"
              class="hint"
            >
              {{ t('onboarding.runtime.loginHint', { command: LOGIN_COMMANDS[cli] ?? cli }) }}
            </span>
          </li>
        </ul>
      </li>
    </ul>
  </el-card>
</template>
