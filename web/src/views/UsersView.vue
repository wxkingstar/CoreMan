<script setup lang="ts">
import { errorMessage } from '@/utils/errors'
import LoadState from '@/components/LoadState.vue'
import { ElMessage } from 'element-plus'
import { computed, onMounted, reactive, ref } from 'vue'
import { useI18n } from 'vue-i18n'
import { departments, teams as teamsApi, users as usersApi } from '@/api/admin'
import type { DeptNode, Platform, Role, TeamOut, UserOut, UserPatch } from '@/api/types'
import DeptTree from '@/components/DeptTree.vue'
import { usePaged } from '@/composables/usePaged'
import { useCompactLayout } from '@/composables/useCompactLayout'
import { useAuthStore } from '@/stores/auth'
import { formatDateTime } from '@/utils/format'
import TeamsPanel from '@/views/TeamsPanel.vue'

const { t } = useI18n()
// 手机宽度下操作列不固定：固定列会盖住其余列。
const compact = useCompactLayout()
const auth = useAuthStore()
const me = computed(() => auth.user)
const tab = ref<'users' | 'teams'>('users')
const teamList = ref<TeamOut[]>([])
/** 接了哪些平台这里不知道：两边都取，有部门的才列出来。 */
const PLATFORMS: Platform[] = ['wecom', 'feishu']
const trees = ref<{ platform: Platform; nodes: DeptNode[] }[]>([])
const treeVisible = ref(false)

type UserFilters = { keyword: string; team_id: string | null; role: string | null; status: string | null; unassigned: boolean }
const paged = usePaged<UserOut, UserFilters>(
  (q) => usersApi.list(q),
  { keyword: '', team_id: null, role: null, status: null, unassigned: false },
)

const ALL_ROLES: Role[] = ['platform_admin', 'ai_committee', 'team_lead', 'member']

const ROLE_OPTIONS: Record<Role, Role[]> = {
  platform_admin: ['platform_admin', 'ai_committee', 'team_lead', 'member'],
  ai_committee: ['ai_committee', 'team_lead', 'member'],
  team_lead: ['team_lead', 'member'],
  member: [],
}

function canEdit(u: UserOut): boolean {
  const m = me.value
  if (!m || u.source === 'bootstrap') return false
  if (m.role === 'platform_admin') return true
  if (m.role === 'ai_committee') return u.role !== 'platform_admin'
  if (m.role === 'team_lead') return !!m.team_id && u.team_id === m.team_id && (u.role === 'member' || u.role === 'team_lead')
  return false
}

// 停用/启用只有 ai_committee 与 platform_admin 能做（后端 can_edit_user 同样拒绝 team_lead）
const canEditStatus = computed(() => me.value?.role === 'platform_admin' || me.value?.role === 'ai_committee')

/**
 * 邮箱、部门、Bot 可用、最近登录只对上面这两个管理角色下发；其它角色按实际下发的字段决定显示哪些列，
 * 没下发的列整列隐藏，而不是显示一列空值。
 */
const columns = computed(() => {
  const has = (key: keyof UserOut) => canEditStatus.value || paged.items.value.some((u) => u[key] !== undefined)
  return { email: has('email'), departments: has('departments'), botAccessible: has('bot_accessible'), lastLogin: has('last_login_at') }
})

function roleOptions(): Role[] {
  const r = me.value?.role as Role | undefined
  return r ? (ROLE_OPTIONS[r] ?? []) : []
}

function teamOptionsFor(): TeamOut[] {
  if (me.value?.role === 'team_lead') return teamList.value.filter((tm) => tm.id === me.value?.team_id)
  return teamList.value
}

/** 返回成没成：失败时编辑抽屉要留着已经填的内容，不能关。 */
async function patch(u: UserOut, body: UserPatch): Promise<boolean> {
  try {
    const updated = await usersApi.patch(u.id, body)
    // 回显按操作者角色裁剪：没下发的字段保持原值，不能当成空值写回。
    for (const [key, value] of Object.entries(updated)) {
      if (value !== undefined) (u as unknown as Record<string, unknown>)[key] = value
    }
    ElMessage.success(t('common.saved'))
    return true
  } catch (e) {
    ElMessage.error(errorMessage(e))
    await paged.load()
    return false
  }
}

const editing = reactive<{ visible: boolean; user: UserOut | null; form: UserPatch }>({
  visible: false,
  user: null,
  form: {},
})
const editDrawerTitle = computed(() => t('users.edit') + (editing.user ? `：${editing.user.display_name}` : ''))

function openEdit(u: UserOut) {
  editing.user = u
  // 非管理角色拿不到职位/技能原值：输入框留空，保存时只提交实际改过的字段。
  editing.form = { position: u.position ?? null, skills: u.skills ?? null, locale: u.locale, status: u.status }
  editing.visible = true
}

/** 只提交与原值不同的字段：未变化的字段会被后端记进 manual_fields，从此不再被同步刷新。 */
const savingEdit = ref(false)

async function saveEdit() {
  const u = editing.user
  if (!u || savingEdit.value) return
  const body: UserPatch = {}
  // 原值没下发（undefined）按空处理：留空不提交，免得把看不到的值清掉。
  if ((editing.form.position ?? null) !== (u.position ?? null)) body.position = editing.form.position ?? null
  if ((editing.form.skills ?? null) !== (u.skills ?? null)) body.skills = editing.form.skills ?? null
  if (editing.form.locale !== u.locale) body.locale = editing.form.locale
  if (canEditStatus.value && editing.form.status !== u.status) body.status = editing.form.status
  if (Object.keys(body).length === 0) {
    ElMessage.success(t('common.saved'))
    editing.visible = false
    return
  }
  savingEdit.value = true
  try {
    if (await patch(u, body)) editing.visible = false
    // 失败时列表已经重新取过：抽屉改指向新取回的这一行，再点保存改到的才是列表里现在这一行。
    else editing.user = paged.items.value.find((x) => x.id === u.id) ?? u
  } finally {
    savingEdit.value = false
  }
}

async function showTree() {
  try {
    const found = await Promise.all(PLATFORMS.map(async (platform) => ({ platform, nodes: await departments.tree(platform) })))
    trees.value = found.filter((one) => one.nodes.length)
    treeVisible.value = true
  } catch (e) {
    ElMessage.error(errorMessage(e))
  }
}

/** 团队只是筛选与改派的下拉数据：加载失败只提示，不能挡住用户列表。 */
async function reloadTeams() {
  try {
    teamList.value = await teamsApi.list()
  } catch (e) {
    ElMessage.error(errorMessage(e))
  }
}

function search() {
  paged.page.value = 1
  paged.load()
}

function resetFilters() {
  paged.reset()
  paged.load()
}

function onFilterChange(key: 'team_id' | 'role' | 'status', v: string | undefined) {
  paged.filters[key] = v ? v : null
}

function onPageChange(p: number) {
  paged.page.value = p
  paged.load()
}

function onSizeChange(size: number) {
  paged.perPage.value = size
  paged.page.value = 1
  paged.load()
}

onMounted(async () => {
  // 团队请求失败时降级：已提示错误，用户列表照常加载。
  await reloadTeams()
  await paged.load()
})
</script>

<template>
  <div class="users-view">
    <div class="page-header cm-page-header">
      <h2>{{ t('users.title') }}</h2>
      <p class="cm-page-intro">
        {{ t('workspace.intro.users') }}
      </p>
      <el-button
        data-test="dept-tree"
        @click="showTree"
      >
        {{ t('users.deptTree') }}
      </el-button>
    </div>

    <el-tabs v-model="tab">
      <el-tab-pane
        :label="t('users.tabUsers')"
        name="users"
      >
        <el-form
          :inline="true"
          @submit.prevent
        >
          <el-form-item :label="t('users.keyword')">
            <el-input
              v-model="paged.filters.keyword"
              :placeholder="t('users.keyword')"
              clearable
              style="width: 160px"
              @keyup.enter="search"
            />
          </el-form-item>
          <el-form-item :label="t('users.team')">
            <el-select
              :model-value="paged.filters.team_id"
              clearable
              :placeholder="t('users.team')"
              style="width: 140px"
              @change="(v: string | undefined) => onFilterChange('team_id', v)"
            >
              <el-option
                v-for="tm in teamList"
                :key="tm.id"
                :label="tm.name_zh"
                :value="tm.id"
              />
            </el-select>
          </el-form-item>
          <el-form-item :label="t('users.role')">
            <el-select
              :model-value="paged.filters.role"
              clearable
              :placeholder="t('users.role')"
              style="width: 140px"
              @change="(v: string | undefined) => onFilterChange('role', v)"
            >
              <el-option
                v-for="r in ALL_ROLES"
                :key="r"
                :label="t('users.roles.' + r)"
                :value="r"
              />
            </el-select>
          </el-form-item>
          <el-form-item :label="t('users.status')">
            <el-select
              :model-value="paged.filters.status"
              clearable
              :placeholder="t('users.status')"
              style="width: 120px"
              @change="(v: string | undefined) => onFilterChange('status', v)"
            >
              <el-option
                :label="t('users.statuses.active')"
                value="active"
              />
              <el-option
                :label="t('users.statuses.disabled')"
                value="disabled"
              />
            </el-select>
          </el-form-item>
          <el-form-item :label="t('users.unassigned')">
            <el-switch v-model="paged.filters.unassigned" />
          </el-form-item>
          <el-form-item>
            <el-button
              type="primary"
              @click="search"
            >
              {{ t('common.search') }}
            </el-button>
            <el-button @click="resetFilters">
              {{ t('common.reset') }}
            </el-button>
          </el-form-item>
        </el-form>

        <LoadState
          :error="paged.error.value"
          @retry="paged.load"
        />
        <el-table
          v-loading="paged.loading.value"
          :data="paged.items.value"
        >
          <el-table-column
            min-width="140"
            :label="t('users.name')"
          >
            <template #default="{ row }: { row: UserOut }">
              <div class="name-cell">
                <el-avatar
                  :size="24"
                  :src="row.avatar_url ?? undefined"
                >
                  {{ row.display_name.charAt(0) }}
                </el-avatar>
                <div>
                  <div>
                    {{ row.display_name }}
                    <el-tag
                      size="small"
                      type="info"
                    >
                      {{ row.source ? t('users.sources.' + row.source) : '' }}
                    </el-tag>
                  </div>
                  <div class="muted">
                    {{ row.login_name }}
                  </div>
                </div>
              </div>
            </template>
          </el-table-column>
          <el-table-column
            v-if="columns.email"
            min-width="140"
            prop="email"
            :label="t('users.email')"
          />
          <el-table-column
            v-if="columns.departments"
            min-width="140"
            :label="t('users.departments')"
          >
            <template #default="{ row }: { row: UserOut }">
              <span>{{ row.departments?.[0] ?? '-' }}</span>
              <el-tooltip
                v-if="row.departments && row.departments.length > 1"
                :content="row.departments.slice(1).join('; ')"
              >
                <span class="dept-more">+{{ row.departments.length - 1 }}</span>
              </el-tooltip>
            </template>
          </el-table-column>
          <el-table-column
            min-width="140"
            :label="t('users.team')"
          >
            <template #default="{ row }: { row: UserOut }">
              <el-select
                v-if="canEdit(row)"
                :data-test="'team-select-' + row.id"
                :model-value="row.team_id"
                clearable
                :placeholder="t('users.noTeam')"
                style="width: 130px"
                @change="(v: string | undefined) => patch(row, { team_id: v || null })"
              >
                <el-option
                  v-for="tm in teamOptionsFor()"
                  :key="tm.id"
                  :label="tm.name_zh"
                  :value="tm.id"
                />
              </el-select>
              <span v-else>{{ row.team_name ?? t('users.noTeam') }}</span>
            </template>
          </el-table-column>
          <el-table-column
            min-width="140"
            :label="t('users.role')"
          >
            <template #default="{ row }: { row: UserOut }">
              <el-select
                v-if="canEdit(row)"
                :data-test="'role-select-' + row.id"
                :model-value="row.role"
                :disabled="row.id === me?.id"
                style="width: 130px"
                @change="(v: Role) => patch(row, { role: v })"
              >
                <el-option
                  v-for="r in roleOptions()"
                  :key="r"
                  :label="t('users.roles.' + r)"
                  :value="r"
                />
              </el-select>
              <span v-else>{{ row.role ? t('users.roles.' + row.role) : '' }}</span>
            </template>
          </el-table-column>
          <el-table-column
            v-if="columns.botAccessible"
            min-width="140"
            :label="t('users.botAccessible')"
          >
            <template #default="{ row }: { row: UserOut }">
              <el-switch
                :model-value="row.bot_accessible ?? false"
                :disabled="!canEdit(row)"
                @change="(v: boolean) => patch(row, { bot_accessible: v })"
              />
            </template>
          </el-table-column>
          <el-table-column
            min-width="140"
            :label="t('users.status')"
          >
            <template #default="{ row }: { row: UserOut }">
              <el-tag :type="row.status === 'active' ? 'success' : 'info'">
                {{ row.status ? t('users.statuses.' + row.status) : '' }}
              </el-tag>
            </template>
          </el-table-column>
          <el-table-column
            v-if="columns.lastLogin"
            min-width="140"
            :label="t('users.lastLogin')"
          >
            <template #default="{ row }: { row: UserOut }">
              {{ formatDateTime(row.last_login_at ?? null) }}
            </template>
          </el-table-column>
          <el-table-column
            min-width="140"
            :label="t('common.actions')"
            :fixed="compact ? false : 'right'"
          >
            <template #default="{ row }: { row: UserOut }">
              <el-button
                v-if="canEdit(row)"
                size="small"
                :data-test="'edit-' + row.id"
                @click="openEdit(row)"
              >
                {{ t('users.edit') }}
              </el-button>
            </template>
          </el-table-column>
        </el-table>

        <el-pagination
          :total="paged.total.value"
          :current-page="paged.page.value"
          :page-size="paged.perPage.value"
          :page-sizes="[20, 50, 100, 200]"
          layout="total, prev, pager, next, sizes"
          @current-change="onPageChange"
          @size-change="onSizeChange"
        />
      </el-tab-pane>

      <el-tab-pane
        :label="t('users.tabTeams')"
        name="teams"
      >
        <TeamsPanel
          :teams="teamList"
          @changed="reloadTeams"
        />
      </el-tab-pane>
    </el-tabs>

    <el-drawer
      v-model="editing.visible"
      size="560px"
      :close-on-click-modal="false"
      :title="editDrawerTitle"
    >
      <el-form label-width="80px">
        <el-form-item
          :label="t('users.position')"
          data-test="edit-position"
        >
          <el-input
            :model-value="editing.form.position ?? ''"
            @update:model-value="editing.form.position = ($event as string) || null"
          />
        </el-form-item>
        <el-form-item :label="t('users.skills')">
          <el-input
            type="textarea"
            :rows="4"
            :model-value="editing.form.skills ?? ''"
            @update:model-value="editing.form.skills = ($event as string) || null"
          />
        </el-form-item>
        <el-form-item :label="t('users.locale')">
          <el-select v-model="editing.form.locale">
            <el-option
              label="中文"
              value="zh"
            />
            <el-option
              label="日本語"
              value="ja"
            />
            <el-option
              label="English"
              value="en"
            />
          </el-select>
        </el-form-item>
        <el-form-item
          v-if="canEditStatus"
          :label="t('users.status')"
          data-test="edit-status"
        >
          <el-select
            v-model="editing.form.status"
            :disabled="editing.user?.id === me?.id"
          >
            <el-option
              :label="t('users.statuses.active')"
              value="active"
            />
            <el-option
              :label="t('users.statuses.disabled')"
              value="disabled"
            />
          </el-select>
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="editing.visible = false">
          {{ t('common.cancel') }}
        </el-button>
        <el-button
          type="primary"
          data-test="save-edit"
          :loading="savingEdit"
          @click="saveEdit"
        >
          {{ t('common.save') }}
        </el-button>
      </template>
    </el-drawer>

    <el-drawer
      v-model="treeVisible"
      data-test="dept-tree-drawer"
      size="560px"
      :title="t('users.deptTree')"
    >
      <DeptTree
        v-if="!trees.length"
        :nodes="[]"
      />
      <section
        v-for="one in trees"
        :key="one.platform"
      >
        <h4>{{ t(`platforms.${one.platform}`) }}</h4>
        <DeptTree :nodes="one.nodes" />
      </section>
    </el-drawer>
  </div>
</template>

<style scoped>
.name-cell { display: flex; align-items: center; gap: 8px; }
.muted { color: var(--el-text-color-secondary); font-size: 12px; }
.dept-more { margin-left: 4px; color: var(--el-text-color-secondary); cursor: default; }
</style>
