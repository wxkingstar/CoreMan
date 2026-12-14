<script setup lang="ts">
import { errorMessage } from '@/utils/errors'
import LoadState from '@/components/LoadState.vue'
import UserPicker from '@/components/UserPicker.vue'
import { ElMessage, ElMessageBox, type FormInstance, type FormRules } from 'element-plus'
import { computed, onMounted, reactive, ref } from 'vue'
import { useI18n } from 'vue-i18n'
import { repoGates as api } from '@/api/admin'
import type { RepoGateIn, RepoGateKind, RepoGateOut } from '@/api/types'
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
const form = reactive<RepoGateIn & { repo: string }>({ repo: '', kind: 'external', approvers: [], note: '' })
/** 已登记的放行人交给选择器，已选项才显示得出名字。 */
const initialApprovers = ref<{ id: string; display_name: string; login_name: string | null }[]>([])

const formRules = computed<FormRules>(() => ({
  repo: [{ required: true, message: t('repoGates.repoRequired'), trigger: 'blur' }],
  approvers: [{ type: 'array', required: true, min: 1, message: t('repoGates.approversRequired'), trigger: 'change' }],
}))

function openCreate(): void {
  editingRepo.value = null
  Object.assign(form, { repo: '', kind: 'external', approvers: [], note: '' })
  initialApprovers.value = []
  dialogVisible.value = true
}

function openEdit(row: RepoGateOut): void {
  editingRepo.value = row.repo
  Object.assign(form, { repo: row.repo, kind: row.kind, approvers: row.approvers.map((u) => u.id), note: row.note })
  initialApprovers.value = row.approvers.map((u) => ({ id: u.id, display_name: u.name || u.id, login_name: null }))
  dialogVisible.value = true
}

const saving = ref(false)

async function submit(): Promise<void> {
  if (saving.value) return
  const valid = await formRef.value?.validate().catch(() => false)
  if (!valid) return
  saving.value = true
  try {
    // 贴的是链接时去掉站点前缀再放进路径；大小写、.git、PR 链接由后端归一。
    await api.save(form.repo.trim().replace(/^https:\/\/github\.com\//, ''), { kind: form.kind, approvers: form.approvers, note: form.note })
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
      width="640px"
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
</style>
