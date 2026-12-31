<script setup lang="ts">
import LoadState from '@/components/LoadState.vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { computed, onMounted, ref } from 'vue'
import { useI18n } from 'vue-i18n'
import { knowledge, type EditionSize, type KnowledgeCompare, type KnowledgePlatform } from '@/api/knowledge'
import { errorMessage } from '@/utils/errors'
import { formatDateTime } from '@/utils/format'

/** 平台自己编译：先开影子版并行对照，看过再换成正本；换了之后 30 天内可以退回。 */
const props = defineProps<{ platform: KnowledgePlatform }>()
const emit = defineEmits<{ (event: 'changed'): void; (event: 'open', path: string): void }>()
const { t } = useI18n()
const data = ref<KnowledgeCompare | null>(null)
const error = ref(''), saving = ref(false)
const onPlatform = computed(() => props.platform.source === 'platform')
const rows = computed(() => {
  const found = data.value
  if (!found) return []
  return (['pages', 'current', 'unconfirmed', 'chars'] as (keyof EditionSize)[]).map(key => ({ key, live: found.live[key], shadow: found.shadow[key] }))
})

async function load() {
  error.value = ''
  try { data.value = await knowledge.compare() } catch (e) { error.value = errorMessage(e) }
}
async function run(work: () => Promise<unknown>) {
  saving.value = true
  try {
    await work()
    ElMessage.success(t('knowledge.settings.saved'))
    emit('changed')
    await load()
  } catch (e) { ElMessage.error(errorMessage(e)) } finally { saving.value = false }
}
async function change() {
  const to = onPlatform.value ? 'workspace' : 'platform'
  try {
    await ElMessageBox.confirm(t(`knowledge.platform.confirm.${to}`), t(`knowledge.platform.switch.${to}`), {
      type: 'warning', confirmButtonText: t(`knowledge.platform.switch.${to}`), cancelButtonText: t('common.cancel'),
    })
  } catch { return }
  await run(() => knowledge.switchSource(to))
}
onMounted(() => { void load() })
</script>

<template>
  <div data-test="knowledge-platform">
    <p class="hint">
      {{ t('knowledge.platform.hint') }}
    </p>
    <p data-test="platform-source">
      {{ t(`knowledge.platform.sources.${platform.source}`) }}<template v-if="platform.switched_at">
        · {{ t('knowledge.platform.switchedAt', { time: formatDateTime(platform.switched_at) }) }}
      </template>
    </p>
    <el-form-item
      v-if="!onPlatform"
      :label="t('knowledge.platform.shadow')"
    >
      <el-switch
        :model-value="platform.shadow"
        :loading="saving"
        data-test="shadow"
        @change="run(() => knowledge.save({ shadow: !platform.shadow }))"
      />
    </el-form-item>
    <LoadState
      :error="error"
      @retry="load"
    />
    <template v-if="data">
      <template v-if="!onPlatform && data.shadow.pages">
        <el-table
          :data="rows"
          data-test="compare"
        >
          <el-table-column width="180">
            <template #default="{ row }">
              {{ t(`knowledge.platform.sizes.${row.key}`) }}
            </template>
          </el-table-column>
          <el-table-column
            :label="t('knowledge.platform.live')"
            prop="live"
          />
          <el-table-column
            :label="t('knowledge.platform.shadowCopy')"
            prop="shadow"
          />
        </el-table>
        <p
          v-for="side in (['only_live', 'only_shadow'] as const)"
          v-show="data[side].length"
          :key="side"
          class="hint"
        >
          {{ t(`knowledge.platform.${side}`) }}{{ data[side].join('、') }}
        </p>
      </template>
      <p>{{ t('knowledge.platform.waiting', { n: data.waiting }) }}</p>
      <ul v-if="data.runs.length">
        <li
          v-for="row in data.runs"
          :key="row.at"
        >
          {{ formatDateTime(row.at) }}
          <template v-if="row.error">
            · {{ t('knowledge.platform.failed', { detail: row.error }) }}
          </template>
          <template
            v-for="(result, index) in row.results"
            v-else
            :key="index"
          >
            · {{ t('knowledge.platform.result', { n: result.placed, count: result.skipped, value: result.failed }) }}
          </template>
        </li>
      </ul>
    </template>
    <el-button
      v-if="onPlatform || data?.shadow.pages"
      :type="onPlatform ? 'default' : 'primary'"
      :loading="saving"
      data-test="switch-source"
      @click="change"
    >
      {{ t(`knowledge.platform.switch.${onPlatform ? 'workspace' : 'platform'}`) }}
    </el-button>
  </div>
</template>

<style scoped>
.hint { margin: 4px 0; color: var(--el-text-color-secondary); font-size: 12px; line-height: 1.6; }
.el-table { margin: 8px 0; }
.el-button { margin-top: 12px; }
</style>
