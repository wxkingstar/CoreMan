<script setup lang="ts">
/** MCP 技能的账号池：平台统一保存账号授权，所有装了这个技能的员工共用，被限流时换账号。 */
import { computed, ref } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { useI18n } from 'vue-i18n'
import { skills, type McpPool, type McpPoolAccount, type McpPoolLogin, type Skill } from '@/api/skills'
import { errorMessage } from '@/utils/errors'
import { formatDateTime } from '@/utils/format'

const { t } = useI18n()
const visible = ref(false), loading = ref(false), busy = ref(false)
const skill = ref<Skill | null>(null), pool = ref<McpPool | null>(null)
const adding = ref(false), starting = ref(false), login = ref<McpPoolLogin | null>(null)
const callback = ref(''), label = ref('')
const fail = (e: unknown) => ElMessage.error(errorMessage(e))
const accounts = computed(() => pool.value?.accounts ?? [])

// 结果回来前可能已关掉、换了技能：只认当前打开的这一次。
let generation = 0
async function open(row: Skill) {
  const request = ++generation
  const stale = () => request !== generation || !visible.value
  skill.value = row; pool.value = null; reset(); visible.value = true; loading.value = true; busy.value = false; starting.value = false
  try { const data = await skills.mcpPool(row.id); if (!stale()) pool.value = data } catch (e) { if (stale()) return; fail(e); visible.value = false } finally { if (request === generation) loading.value = false }
}
/** 改账号池并换上返回的清单；返回弹窗里是不是还是这个技能、改成了没有。 */
async function change(run: () => Promise<McpPool>, done?: string): Promise<boolean> {
  const request = generation
  busy.value = true
  try {
    const data = await run()
    if (done) ElMessage.success(done)
    if (request !== generation) return false
    pool.value = data
    return true
  } catch (e) { fail(e); return false } finally { if (request === generation) busy.value = false }
}
function reset() { adding.value = false; login.value = null; callback.value = ''; label.value = '' }
async function toggle(value: boolean | string | number) {
  const id = skill.value?.id
  if (!id) return
  const on = Boolean(value)
  try { await ElMessageBox.confirm(t(on ? 'skillEditor.mcpPoolOnConfirm' : 'skillEditor.mcpPoolOffConfirm'), t('skillEditor.mcpPool'), { type: 'warning' }) } catch { return }
  await change(() => skills.mcpPoolSet(id, on), t('common.saved'))
}
async function startLogin() {
  if (!skill.value) return
  const request = generation
  adding.value = true; starting.value = true; login.value = null; callback.value = ''
  try { const data = await skills.mcpPoolLoginStart(skill.value.id); if (request === generation) login.value = data } catch (e) { if (request !== generation) return; fail(e); adding.value = false } finally { if (request === generation) starting.value = false }
}
async function completeLogin() {
  const id = skill.value?.id
  if (!id || !login.value || !callback.value.trim() || busy.value) return
  const body = { login_id: login.value.login_id, callback_url: callback.value.trim(), label: label.value.trim() }
  if (await change(() => skills.mcpPoolLoginComplete(id, body), t('skillEditor.mcpDone'))) reset()
}
async function setEnabled(row: McpPoolAccount, value: boolean | string | number) {
  const id = skill.value?.id
  if (id) await change(() => skills.mcpPoolAccount(id, row.id, { enabled: Boolean(value) }))
}
async function rename(row: McpPoolAccount) {
  const id = skill.value?.id
  if (!id) return
  let value: string
  try {
    ({ value } = await ElMessageBox.prompt(t('skillEditor.mcpPoolLabelHint'), t('skillEditor.mcpPoolLabel'), { inputValue: row.label, inputPattern: /\S/, inputErrorMessage: t('skillEditor.mcpPoolLabelHint') }))
  } catch { return }
  await change(() => skills.mcpPoolAccount(id, row.id, { label: value.trim() }))
}
async function remove(row: McpPoolAccount) {
  const id = skill.value?.id
  if (!id) return
  try { await ElMessageBox.confirm(t('skillEditor.mcpPoolRemoveConfirm', { name: row.label }), t('common.delete'), { type: 'warning' }) } catch { return }
  await change(() => skills.mcpPoolRemove(id, row.id))
}
function state(row: McpPoolAccount): { text: string; type: 'success' | 'warning' | 'danger' | 'info' } {
  if (row.status === 'invalid') return { text: t('skillEditor.mcpPoolInvalid'), type: 'danger' }
  if (!row.enabled) return { text: t('skillEditor.mcpPoolPaused'), type: 'info' }
  if (row.cooling_until) return { text: t('skillEditor.mcpPoolCooling', { time: formatDateTime(row.cooling_until) }), type: 'warning' }
  return { text: t('skillEditor.mcpPoolActive'), type: 'success' }
}
defineExpose({ open })
</script>
<template>
  <el-dialog
    v-model="visible"
    :close-on-click-modal="false"
    :title="t('skillEditor.mcpPoolTitle', { name: skill?.name ?? '' })"
    width="820px"
    destroy-on-close
  >
    <div v-loading="loading">
      <p class="hint">
        {{ t('skillEditor.mcpPoolIntro') }}
      </p>
      <template v-if="pool">
        <div class="switch-row">
          <el-switch
            :model-value="pool.enabled"
            :loading="busy && !adding"
            :disabled="busy || (!pool.poolable && !pool.enabled)"
            data-test="mcp-pool-switch"
            @change="toggle"
          />
          <span>{{ t('skillEditor.mcpPoolEnabled') }}</span>
        </div>
        <template v-if="pool.enabled">
          <el-table
            :data="accounts"
            :empty-text="t('skillEditor.mcpPoolEmpty')"
            data-test="mcp-pool-accounts"
          >
            <el-table-column
              :label="t('skillEditor.mcpPoolLabel')"
              min-width="160"
            >
              <template #default="{ row }">
                <div>{{ row.label }}</div>
                <div class="muted">
                  {{ t('skillEditor.mcpPoolAuthorizedBy', { name: row.authorized_by ?? '—', time: formatDateTime(row.authorized_at) }) }}
                </div>
              </template>
            </el-table-column>
            <el-table-column
              :label="t('common.status')"
              min-width="180"
            >
              <template #default="{ row }">
                <el-tag
                  size="small"
                  :type="state(row).type"
                >
                  {{ state(row).text }}
                </el-tag>
                <div
                  v-if="row.last_error"
                  class="muted"
                >
                  {{ t('skillEditor.mcpPoolLastError', { error: row.last_error }) }}
                </div>
              </template>
            </el-table-column>
            <el-table-column
              :label="t('skillEditor.mcpPoolUsage')"
              width="100"
              prop="usage_today"
            />
            <el-table-column
              :label="t('skillEditor.mcpPoolLimited')"
              width="148"
            >
              <template #default="{ row }">
                {{ row.limited_today ?? '—' }}
                <div
                  v-if="row.last_limited_at"
                  class="muted"
                >
                  {{ t('skillEditor.mcpPoolLastLimited', { time: formatDateTime(row.last_limited_at) }) }}
                </div>
              </template>
            </el-table-column>
            <el-table-column
              :label="t('common.actions')"
              width="190"
            >
              <template #default="{ row }">
                <el-switch
                  :model-value="row.enabled"
                  :disabled="busy"
                  size="small"
                  :aria-label="`${row.label} ${t('common.status')}`"
                  @change="setEnabled(row, $event)"
                />
                <el-button
                  link
                  type="primary"
                  :disabled="busy"
                  @click="rename(row)"
                >
                  {{ t('common.edit') }}
                </el-button>
                <el-button
                  link
                  type="danger"
                  :disabled="busy"
                  @click="remove(row)"
                >
                  {{ t('common.delete') }}
                </el-button>
              </template>
            </el-table-column>
          </el-table>
          <div class="muted">
            {{ t('skillEditor.mcpPoolCountHint') }}
          </div>
          <el-button
            v-if="!adding"
            class="add"
            type="primary"
            plain
            data-test="mcp-pool-add"
            @click="startLogin"
          >
            {{ t('skillEditor.mcpPoolAdd') }}
          </el-button>
          <section
            v-else
            class="login"
          >
            <p class="hint">
              {{ t('skillEditor.mcpPoolIdentityHint') }}
            </p>
            <div
              v-if="starting"
              v-loading="true"
              class="starting"
            >
              {{ t('skillEditor.mcpStarting') }}
            </div>
            <template v-else-if="login">
              <p>{{ t('skillEditor.mcpStep1') }}</p>
              <el-button
                type="primary"
                tag="a"
                :href="login.authorization_url"
                target="_blank"
                rel="noopener noreferrer"
                data-test="mcp-pool-open"
              >
                {{ t('skillEditor.mcpOpen') }}
              </el-button>
              <p class="step">
                {{ t('skillEditor.mcpStep2') }}
              </p>
              <el-input
                v-model="callback"
                type="textarea"
                :rows="3"
                placeholder="http://localhost:…/callback?code=…"
                data-test="mcp-pool-callback"
              />
              <el-input
                v-model="label"
                class="label-input"
                maxlength="100"
                :placeholder="t('skillEditor.mcpPoolLabelHint')"
                data-test="mcp-pool-label"
              />
              <div class="login-actions">
                <el-button @click="reset">
                  {{ t('common.cancel') }}
                </el-button>
                <el-button
                  type="primary"
                  :loading="busy"
                  :disabled="!callback.trim()"
                  data-test="mcp-pool-complete"
                  @click="completeLogin"
                >
                  {{ t('skillEditor.mcpComplete') }}
                </el-button>
              </div>
            </template>
          </section>
        </template>
      </template>
    </div>
  </el-dialog>
</template>
<style scoped>
.hint { color: var(--el-text-color-secondary); font-size: 13px; margin: 0 0 12px; }
.muted { color: var(--el-text-color-secondary); font-size: 12px; }
.switch-row { display: flex; align-items: center; gap: 8px; margin-bottom: 12px; }
.add { margin-top: 12px; }
.login { margin-top: 16px; padding-top: 12px; border-top: 1px solid var(--el-border-color-lighter); }
.starting { min-height: 80px; display: flex; align-items: center; justify-content: center; color: var(--el-text-color-secondary); }
.step { margin: 16px 0 8px; }
.label-input { margin-top: 8px; }
.login-actions { display: flex; justify-content: flex-end; gap: 8px; margin-top: 12px; }
</style>
