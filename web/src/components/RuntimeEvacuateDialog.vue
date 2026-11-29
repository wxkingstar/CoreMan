<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { ElMessage } from 'element-plus'
import { useI18n } from 'vue-i18n'
import { runtimeNodes, type EvacuateItem, type EvacuateReport, type RuntimeNode } from '@/api/runtimeNodes'
import { errorMessage } from '@/utils/errors'
import { BACKENDS } from '@/utils/models'

/** 迁出一台运行时上的全部 AI 员工：先看每位员工会换到哪（预览，不改任何东西），确认后才排切换作业。只给平台管理员与 AI 委员会。 */
const props = defineProps<{ node: RuntimeNode; visible: boolean }>()
const emit = defineEmits<{ 'update:visible': [boolean]; changed: [] }>()
const { t } = useI18n()

/** 只迁这种 AI 上的员工；空串是全部。 */
const provider = ref('')
/** 允许把员工换到另一种 AI 上（模型会变）；默认不允许。 */
const crossBackend = ref(false)
const scope = () => ({ provider: provider.value || null, cross_backend: crossBackend.value })
const providers = computed(() => BACKENDS.filter(p => props.node.backends.some(b => b.model_provider === p)))
const report = ref<EvacuateReport | null>(null)
const loading = ref(false)
const running = ref(false)
const failed = ref('')
let seq = 0

const planned = computed(() => report.value?.items.filter(i => i.status === 'planned').length ?? 0)
const lossy = computed(() => report.value?.items.filter(i => i.status === 'planned' && i.target?.lossy).length ?? 0)
/** 执行之后同一张表显示的是结果，按钮不再出现。 */
const done = computed(() => !!report.value && !report.value.dry_run)
const queued = computed(() => report.value?.counts.queued ?? 0)

async function preview() {
  const current = ++seq
  loading.value = true
  failed.value = ''
  try {
    const result = await runtimeNodes.evacuate(props.node.id, scope(), true)
    if (current === seq) report.value = result
  } catch (error) {
    if (current === seq) { report.value = null; failed.value = errorMessage(error) }
  } finally {
    if (current === seq) loading.value = false
  }
}
watch(() => [props.visible, props.node.id] as const, () => {
  if (!props.visible) return
  provider.value = ''
  crossBackend.value = false
  void preview()
}, { immediate: true })

async function execute() {
  if (!planned.value || running.value) return
  running.value = true
  try {
    report.value = await runtimeNodes.evacuate(props.node.id, scope(), false)
    if (queued.value) ElMessage.success(t('autoSwitch.evacuate.queued', { n: queued.value }))
    else ElMessage.warning(t('autoSwitch.evacuate.noneQueued'))
    emit('changed')
  } catch (error) {
    ElMessage.error(errorMessage(error))
  } finally {
    running.value = false
  }
}

const STATUS_TYPES = { planned: 'primary', queued: 'success', no_candidate: 'warning', skipped: 'info', denied: 'danger', failed: 'danger' } as const
// el-table-column 会先拿 `{ row: {} }` 空跑一次 default 插槽：列上的翻译过守卫。
function statusLabel(status: EvacuateItem['status'] | undefined): string {
  return status ? t(`autoSwitch.evacuate.status.${status}`) : '—'
}
function statusType(status: EvacuateItem['status'] | undefined) {
  return status ? STATUS_TYPES[status] : 'info'
}
function tierLabel(tier: number | undefined): string {
  return tier ? t(`autoSwitch.tiers.${tier}`) : ''
}
</script>

<template>
  <el-dialog
    :model-value="visible"
    :title="t('autoSwitch.evacuate.title', { name: node.name })"
    width="960px"
    :close-on-click-modal="false"
    :close-on-press-escape="!running"
    :show-close="!running"
    @update:model-value="emit('update:visible', $event)"
  >
    <p class="muted">
      {{ t('autoSwitch.evacuate.hint') }}
    </p>
    <div class="evacuate-scope">
      <span>{{ t('autoSwitch.evacuate.scope') }}</span>
      <el-select
        v-model="provider"
        :disabled="loading || running || done"
        style="width: 220px"
        data-test="evacuate-provider"
        @change="preview"
      >
        <el-option
          value=""
          :label="t('autoSwitch.evacuate.allProviders')"
        />
        <el-option
          v-for="p in providers"
          :key="p"
          :value="p"
          :label="t(`bots.backend.${p}`)"
        />
      </el-select>
      <el-checkbox
        v-model="crossBackend"
        :disabled="loading || running || done"
        :title="t('autoSwitch.evacuate.crossBackendHint')"
        data-test="evacuate-cross-backend"
        @change="preview"
      >
        {{ t('autoSwitch.evacuate.crossBackend') }}
      </el-checkbox>
    </div>
    <el-alert
      v-if="failed"
      :title="failed"
      type="error"
      :closable="false"
      data-test="evacuate-error"
    />
    <template v-if="report">
      <el-alert
        v-if="done"
        :title="t('autoSwitch.evacuate.doneHint')"
        type="success"
        :closable="false"
        data-test="evacuate-done"
      >
        <router-link :to="{ path: '/auto-switch', query: { trigger: 'manual_evacuate' } }">
          {{ t('autoSwitch.evacuate.viewLog') }}
        </router-link>
      </el-alert>
      <el-alert
        v-else-if="lossy"
        :title="t('autoSwitch.evacuate.lossyWarning', { n: lossy })"
        type="warning"
        :closable="false"
        show-icon
        data-test="evacuate-lossy"
      />
      <el-alert
        v-if="!done && report.cross_only"
        :title="t('autoSwitch.evacuate.crossOnly', { n: report.cross_only })"
        type="info"
        :closable="false"
        data-test="evacuate-cross-only"
      />
      <el-alert
        v-if="report.draining === false"
        :title="t('autoSwitch.evacuate.notDraining')"
        type="warning"
        :closable="false"
        data-test="evacuate-not-draining"
      />
      <el-alert
        v-if="report.left_behind.sessions || report.left_behind.background_runs"
        :title="t('autoSwitch.evacuate.leftBehind', { sessions: report.left_behind.sessions, runs: report.left_behind.background_runs })"
        type="warning"
        :closable="false"
        data-test="evacuate-left-behind"
      />
      <el-table
        v-loading="loading"
        :data="report.items"
        row-key="bot_id"
        max-height="420"
        :empty-text="t('autoSwitch.evacuate.empty')"
        data-test="evacuate-items"
      >
        <el-table-column
          :label="t('autoSwitch.bot')"
          min-width="130"
        >
          <template #default="{ row }: { row: EvacuateItem }">
            {{ row.bot_name }}
          </template>
        </el-table-column>
        <el-table-column
          prop="from_runtime"
          :label="t('autoSwitch.evacuate.from')"
          min-width="150"
        />
        <el-table-column
          :label="t('autoSwitch.outcome')"
          width="150"
        >
          <template #default="{ row }: { row: EvacuateItem }">
            <el-tag
              :type="statusType(row.status)"
              size="small"
            >
              {{ statusLabel(row.status) }}
            </el-tag>
          </template>
        </el-table-column>
        <el-table-column
          :label="t('autoSwitch.to')"
          min-width="260"
        >
          <template #default="{ row }: { row: EvacuateItem }">
            <template v-if="row.target">
              <div>{{ row.target.runtime }}<span v-if="row.target.account"> · {{ row.target.account }}</span></div>
              <el-tag
                size="small"
                type="info"
              >
                {{ tierLabel(row.target.tier) }}
              </el-tag>
              <el-tag
                v-if="row.target.lossy"
                size="small"
                type="warning"
              >
                {{ t('autoSwitch.lossy') }}
              </el-tag>
            </template>
            <span
              v-else
              class="muted"
            >{{ row.reason || '—' }}</span>
          </template>
        </el-table-column>
      </el-table>
      <p
        v-if="report.assistants"
        class="muted"
        data-test="evacuate-assistants"
      >
        {{ t('autoSwitch.evacuate.assistants', { n: report.assistants }) }}
      </p>
    </template>
    <template #footer>
      <el-button
        data-test="evacuate-close"
        :disabled="running"
        @click="emit('update:visible', false)"
      >
        {{ done ? t('common.close') : t('common.cancel') }}
      </el-button>
      <el-button
        v-if="!done"
        type="primary"
        :loading="running"
        :disabled="loading || !planned"
        data-test="evacuate-confirm"
        @click="execute"
      >
        {{ t('autoSwitch.evacuate.confirm', { n: planned }) }}
      </el-button>
    </template>
  </el-dialog>
</template>

<style scoped>
.muted { color: var(--el-text-color-secondary); font-size: 12px; }
.evacuate-scope { display: flex; align-items: center; gap: 10px; margin: 10px 0; }
.el-alert { margin-bottom: 10px; }
</style>
