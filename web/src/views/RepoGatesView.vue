<script setup lang="ts">
import { errorMessage } from '@/utils/errors'
import LoadState from '@/components/LoadState.vue'
import UserPicker from '@/components/UserPicker.vue'
import { ElMessage, ElMessageBox, type FormInstance, type FormRules } from 'element-plus'
import { computed, onMounted, reactive, ref } from 'vue'
import { useI18n } from 'vue-i18n'
import { repoGates as api } from '@/api/admin'
import type { RepoGateKind, RepoGateOut, RepoRelease } from '@/api/types'
import { formatDateTime } from '@/utils/format'

const { t } = useI18n()

const rows = ref<RepoGateOut[]>([])
const loading = ref(false)
const listError = ref('')

function fail(e: unknown): void {
  // 422（仓库名认不出 / 放行人不存在）是后端写好的中文，直接透传。
  ElMessage.error(errorMessage(e))
}

/** 登记不分页，一次拉全量；增删改之后都重新拉。 */
async function load(): Promise<void> {
  loading.value = true
  try {
    listError.value = ''
    rows.value = await api.list()
  } catch (e) {
    listError.value = errorMessage(e)
    fail(e)
  } finally {
    loading.value = false
  }
}

onMounted(load)

const dialogVisible = ref(false)
/** 正在改的仓库；新登记时为空，仓库名可填。 */
const editingRepo = ref<string | null>(null)
const formRef = ref<FormInstance>()
/** 表单里一个环境的发布步骤；输入写成一行 `名称=值,名称=值`，`migrate` 是带表结构改动时才加上的。 */
interface ReleaseRow { env: string; workflow: string; inputs: string; migrate?: string }
interface GateForm { repo: string; kind: RepoGateKind; approvers: string[]; note: string; releases: ReleaseRow[]; verify: boolean; watchLive: boolean; byHand: boolean }
const blank = (): GateForm => ({ repo: '', kind: 'external', approvers: [], note: '', releases: [], verify: true, watchLive: false, byHand: false })
const form = reactive<GateForm>(blank())
/** 已登记的放行人交给选择器，已选项才显示得出名字。 */
const initialApprovers = ref<{ id: string; display_name: string; login_name: string | null }[]>([])

/** 一行 `名称=值,名称=值` 拆开；写法不对返回 null。 */
function toInputs(line: string): Record<string, string> | null {
  const pairs = line.split(',').filter((part) => part.trim()).map((part) => {
    const at = part.indexOf('=')
    return [at < 0 ? '' : part.slice(0, at).trim(), part.slice(at + 1).trim()] as const
  })
  return pairs.some(([key, value]) => !key || !value) ? null : Object.fromEntries(pairs)
}

/** 表单里的一行拆成接口要的样子；写法不对返回 null。 */
function toRelease(row: ReleaseRow): RepoRelease | null {
  const env = row.env.trim()
  const workflow = row.workflow.trim()
  const inputs = toInputs(row.inputs)
  const migrate = toInputs(row.migrate ?? '')
  if (!env || !/\.ya?ml$/.test(workflow) || !inputs || !migrate) return null
  return { env, workflow, inputs, ...(Object.keys(migrate).length ? { migrate_inputs: migrate } : {}) }
}

const toLine = (inputs?: Record<string, string>) => Object.entries(inputs ?? {}).map(([key, value]) => `${key}=${value}`).join(',')

function toRow(release: RepoRelease): ReleaseRow {
  return { env: release.env, workflow: release.workflow, inputs: toLine(release.inputs), migrate: toLine(release.migrate_inputs) }
}

/** 只有一个环境的仓库合并后默认先复测；登记里关掉的。 */
const skipsVerify = (row: RepoGateOut) => (row.releases ?? []).some((item) => item.verify === false)

const formRules = computed<FormRules>(() => ({
  repo: [{ required: true, message: t('repoGates.repoRequired'), trigger: 'blur' }],
  approvers: [{ type: 'array', required: true, min: 1, message: t('repoGates.approversRequired'), trigger: 'change' }],
  releases: [{
    validator: (_rule, rows: ReleaseRow[], done) => done(rows.every(toRelease) ? undefined : new Error(t('repoGates.releaseInvalid'))),
    trigger: 'blur',
  }],
}))

function openCreate(): void {
  editingRepo.value = null
  Object.assign(form, blank())
  initialApprovers.value = []
  dialogVisible.value = true
}

function openEdit(row: RepoGateOut): void {
  editingRepo.value = row.repo
  Object.assign(form, {
    repo: row.repo, kind: row.kind, approvers: row.approvers.map((u) => u.id), note: row.note,
    releases: (row.releases ?? []).map(toRow), verify: !skipsVerify(row), watchLive: !!row.watch_live, byHand: !!row.by_hand,
  })
  initialApprovers.value = row.approvers.map((u) => ({ id: u.id, display_name: u.name || u.id, login_name: null }))
  dialogVisible.value = true
}

const saving = ref(false)

async function submit(): Promise<void> {
  if (saving.value) return
  const valid = await formRef.value?.validate().catch(() => false)
  if (!valid) return
  saving.value = true
  // 默认那一条（*）不能登记发布步骤、手工生效，也不盯线上；这几栏这时不显示，之前填过的不提交。
  const isDefault = form.repo.trim() === '*'
  const byHand = !isDefault && form.byHand
  try {
    // 贴的是链接时去掉站点前缀再放进路径；大小写、.git、PR 链接由后端归一。
    await api.save(form.repo.trim().replace(/^https:\/\/github\.com\//, ''), {
      kind: form.kind, approvers: form.approvers, note: form.note,
      releases: isDefault || byHand ? [] : form.releases.map(toRelease).filter((item) => item !== null)
        .map((item) => (form.verify || form.releases.length > 1 ? item : { ...item, verify: false })),
      watch_live: !isDefault && form.watchLive,
      by_hand: byHand,
    })
    ElMessage.success(t('common.saved'))
    dialogVisible.value = false
    await load()
  } catch (e) {
    fail(e)
  } finally {
    saving.value = false
  }
}

async function remove(row: RepoGateOut): Promise<void> {
  try {
    await ElMessageBox.confirm(t('repoGates.deleteConfirm', { repo: row.repo }), t('common.delete'), {
      type: 'warning',
      confirmButtonText: t('common.confirm'),
      cancelButtonText: t('common.cancel'),
    })
  } catch {
    return
  }
  try {
    await api.remove(row.repo)
    ElMessage.success(t('common.deleted'))
    await load()
  } catch (e) {
    fail(e)
  }
}

// el-table-column 会先拿 `{ row: {} }` 空跑一次 default 插槽，动态键过这个守卫（同 AnnouncementsView）。
function kindLabel(kind: RepoGateKind | undefined): string {
  return kind ? t(`repoGates.kinds.${kind}`) : '—'
}

defineExpose({ form, load })
</script>

<template>
  <div class="repo-gates-view">
    <div class="page-header cm-page-header">
      <h2>{{ t('repoGates.title') }}</h2>
      <p class="cm-page-intro">
        {{ t('repoGates.intro') }}
      </p>
      <el-button
        type="primary"
        data-test="create-repo-gate"
        @click="openCreate"
      >
        {{ t('repoGates.create') }}
      </el-button>
    </div>

    <LoadState
      :error="listError"
      @retry="load"
    />
    <el-table
      v-loading="loading"
      :data="rows"
      row-key="repo"
    >
      <el-table-column
        :label="t('repoGates.repo')"
        min-width="220"
      >
        <template #default="{ row }: { row: RepoGateOut }">
          <span :data-test="'row-' + row.repo">{{ row.repo }}</span>
        </template>
      </el-table-column>
      <el-table-column
        :label="t('repoGates.kind')"
        width="150"
      >
        <template #default="{ row }: { row: RepoGateOut }">
          <el-tag disable-transitions>
            {{ kindLabel(row.kind) }}
          </el-tag>
        </template>
      </el-table-column>
      <el-table-column
        :label="t('repoGates.approvers')"
        min-width="260"
      >
        <template #default="{ row }: { row: RepoGateOut }">
          <el-tag
            v-for="(user, index) in row.approvers ?? []"
            :key="user.id"
            :type="user.active ? 'primary' : 'info'"
            class="chip"
            disable-transitions
          >
            {{ index + 1 }}. {{ user.name || user.id }}<template v-if="!user.active">
              （{{ t('repoGates.inactive') }}）
            </template>
          </el-tag>
        </template>
      </el-table-column>
      <el-table-column
        :label="t('repoGates.releases')"
        min-width="150"
      >
        <template #default="{ row }: { row: RepoGateOut }">
          {{ row.by_hand ? t('repoGates.byHand') : (row.releases ?? []).map((item) => item.env).join(' → ') || '—' }}
          <div
            v-for="item in (row.releases ?? []).filter((one) => one.migrate_inputs)"
            :key="item.env"
            class="hint"
          >
            {{ t('repoGates.releaseMigrateShown', { env: item.env, inputs: toLine(item.migrate_inputs) }) }}
          </div>
          <div
            v-if="skipsVerify(row)"
            class="hint"
          >
            {{ t('repoGates.verifyOffShown') }}
          </div>
          <div
            v-if="row.watch_live"
            class="hint"
            :data-test="'watch-live-' + row.repo"
          >
            {{ t('repoGates.watchLive') }}
          </div>
        </template>
      </el-table-column>
      <el-table-column
        :label="t('repoGates.note')"
        min-width="200"
        show-overflow-tooltip
      >
        <template #default="{ row }: { row: RepoGateOut }">
          {{ row.note }}
        </template>
      </el-table-column>
      <el-table-column
        :label="t('repoGates.updatedAt')"
        width="180"
      >
        <template #default="{ row }: { row: RepoGateOut }">
          {{ row.updated_at ? formatDateTime(row.updated_at) : '—' }}
        </template>
      </el-table-column>
      <el-table-column
        :label="t('common.actions')"
        width="140"
      >
        <template #default="{ row }: { row: RepoGateOut }">
          <el-button
            link
            type="primary"
            :data-test="'edit-' + row.repo"
            @click="openEdit(row)"
          >
            {{ t('common.edit') }}
          </el-button>
          <el-button
            link
            type="danger"
            :data-test="'delete-' + row.repo"
            @click="remove(row)"
          >
            {{ t('common.delete') }}
          </el-button>
        </template>
      </el-table-column>
    </el-table>

    <el-dialog
      v-model="dialogVisible"
      :close-on-click-modal="false"
      :title="editingRepo ? t('repoGates.edit') : t('repoGates.create')"
      width="820px"
    >
      <el-form
        ref="formRef"
        :model="form"
        :rules="formRules"
        label-width="120px"
        @submit.prevent
      >
        <el-form-item
          :label="t('repoGates.repo')"
          prop="repo"
          data-test="form-repo"
        >
          <el-input
            v-model="form.repo"
            :disabled="!!editingRepo"
            :placeholder="t('repoGates.repoPlaceholder')"
          />
        </el-form-item>
        <el-form-item
          :label="t('repoGates.kind')"
          prop="kind"
          data-test="form-kind"
        >
          <el-select
            v-model="form.kind"
            style="width: 100%"
          >
            <el-option
              value="external"
              :label="t('repoGates.kinds.external')"
            />
            <el-option
              value="internal"
              :label="t('repoGates.kinds.internal')"
            />
          </el-select>
        </el-form-item>
        <el-form-item
          :label="t('repoGates.approvers')"
          prop="approvers"
          data-test="form-approvers"
        >
          <UserPicker
            v-model="form.approvers"
            :initial="initialApprovers"
          />
          <div class="hint">
            {{ t('repoGates.approversHint') }}
          </div>
        </el-form-item>
        <el-form-item
          v-if="form.repo.trim() !== '*'"
          :label="t('repoGates.byHand')"
          prop="byHand"
          data-test="form-by-hand"
        >
          <el-switch v-model="form.byHand" />
          <div class="hint">
            {{ t('repoGates.byHandHint') }}
          </div>
        </el-form-item>
        <el-form-item
          v-if="form.repo.trim() !== '*' && !form.byHand"
          :label="t('repoGates.releases')"
          prop="releases"
          data-test="form-releases"
        >
          <div
            v-for="(item, index) in form.releases"
            :key="index"
            class="release"
          >
            <el-input
              v-model="item.env"
              :placeholder="t('repoGates.releaseEnv')"
              class="env"
            />
            <el-input
              v-model="item.workflow"
              :placeholder="t('repoGates.releaseWorkflow')"
            />
            <el-input
              v-model="item.inputs"
              :placeholder="t('repoGates.releaseInputs')"
            />
            <el-input
              v-model="item.migrate"
              :placeholder="t('repoGates.releaseMigrate')"
              :data-test="'release-migrate-' + index"
            />
            <el-button
              link
              type="danger"
              :data-test="'remove-release-' + index"
              @click="form.releases.splice(index, 1)"
            >
              {{ t('common.delete') }}
            </el-button>
          </div>
          <el-button
            v-if="form.releases.length < 5"
            link
            type="primary"
            data-test="add-release"
            @click="form.releases.push({ env: '', workflow: '', inputs: '', migrate: '' })"
          >
            {{ t('repoGates.releaseAdd') }}
          </el-button>
          <div class="hint">
            {{ t('repoGates.releasesHint') }}
          </div>
          <el-checkbox
            v-if="form.releases.length === 1"
            v-model="form.verify"
            data-test="release-verify"
          >
            {{ t('repoGates.verify') }}
          </el-checkbox>
        </el-form-item>
        <el-form-item
          v-if="form.repo.trim() !== '*'"
          :label="t('repoGates.watchLive')"
          prop="watchLive"
          data-test="form-watch-live"
        >
          <el-switch v-model="form.watchLive" />
          <div class="hint">
            {{ t('repoGates.watchLiveHint') }}
          </div>
        </el-form-item>
        <el-form-item
          :label="t('repoGates.note')"
          prop="note"
          data-test="form-note"
        >
          <el-input
            v-model="form.note"
            maxlength="200"
            show-word-limit
          />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="dialogVisible = false">
          {{ t('common.cancel') }}
        </el-button>
        <el-button
          type="primary"
          data-test="save-repo-gate"
          :loading="saving"
          @click="submit"
        >
          {{ t('common.save') }}
        </el-button>
      </template>
    </el-dialog>
  </div>
</template>

<style scoped>
.chip { margin: 2px 6px 2px 0; }
/* el-form-item__content 是 flex，width: 100% 让提示文案整行落到控件下面。 */
.hint { width: 100%; color: var(--el-text-color-secondary); font-size: 12px; }
.release { display: flex; gap: 8px; width: 100%; margin-bottom: 8px; }
.release .env { flex: 0 0 96px; }
</style>
