<script lang="ts">
/** 认出任务后，任务号和标题停留这么久再跳转，让人看清跳去哪。 */
export const TASK_JUMP_HOLD_MS = 650
</script>

<script setup lang="ts">
import { nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { Search } from '@element-plus/icons-vue'
import { useI18n } from 'vue-i18n'
import { useRouter } from 'vue-router'
import { ApiError } from '@/api/client'
import { workTasks } from '@/api/workTasks'
import { errorMessage } from '@/utils/errors'
import { parseTaskCode, taskJumpOpen } from '@/utils/taskJump'

const { t } = useI18n()
const router = useRouter()
const text = ref('')
const error = ref('')
const busy = ref(false)
const found = ref<{ code: string; title: string } | null>(null)
const input = ref<HTMLInputElement | null>(null)
// 每次打开、关闭、重新回车都换一个编号：关掉之后才回来的查询结果不再生效。
let attempt = 0
let timer: ReturnType<typeof setTimeout> | undefined

function reset(): void {
  attempt += 1
  clearTimeout(timer)
  busy.value = false
  found.value = null
  error.value = ''
}
function close(): void { taskJumpOpen.value = false }

function onKey(e: KeyboardEvent): void {
  if ((e.metaKey || e.ctrlKey) && !e.altKey && !e.shiftKey && e.key.toLowerCase() === 'k') {
    e.preventDefault()
    taskJumpOpen.value = !taskJumpOpen.value
  } else if (e.key === 'Escape' && taskJumpOpen.value) {
    e.preventDefault()
    close()
  }
}
onMounted(() => window.addEventListener('keydown', onKey))
onBeforeUnmount(() => { window.removeEventListener('keydown', onKey); close(); reset() })

watch(taskJumpOpen, async (open) => {
  reset()
  if (!open) return
  text.value = ''
  await nextTick()
  input.value?.focus()
})

async function go(e: KeyboardEvent): Promise<void> {
  if (e.isComposing || busy.value || !text.value.trim()) return
  const code = parseTaskCode(text.value)
  if (!code) { error.value = t('taskJump.invalid'); return }
  reset()
  const mine = attempt
  busy.value = true
  try {
    // 只为拿标题：经过只要 1 条。
    const task = await workTasks.get(code, undefined, 1)
    if (mine !== attempt) return
    found.value = { code: task.code, title: task.title }
    timer = setTimeout(() => {
      close()
      void router.push({ name: 'work-task', params: { code: task.code } })
    }, TASK_JUMP_HOLD_MS)
  } catch (err) {
    if (mine !== attempt) return
    busy.value = false
    error.value = err instanceof ApiError && err.status === 404 ? t('taskJump.notFound', { code }) : errorMessage(err)
  }
}
</script>

<template>
  <Teleport to="body">
    <div
      v-if="taskJumpOpen"
      class="task-jump-mask"
      data-test="task-jump-mask"
      @mousedown.self="close"
    >
      <div
        class="task-jump"
        role="dialog"
        aria-modal="true"
        :aria-label="t('taskJump.title')"
      >
        <div class="task-jump-row">
          <el-icon class="task-jump-icon">
            <Search />
          </el-icon>
          <Transition
            name="task-jump-morph"
            mode="out-in"
          >
            <div
              v-if="found"
              class="task-jump-found"
              data-test="task-jump-found"
            >
              <span class="task-jump-code">{{ found.code }}</span>
              <span class="task-jump-title">{{ found.title }}</span>
            </div>
            <input
              v-else
              ref="input"
              v-model="text"
              class="task-jump-input"
              data-test="task-jump-input"
              type="text"
              autocomplete="off"
              spellcheck="false"
              :readonly="busy"
              :placeholder="t('taskJump.placeholder')"
              :aria-label="t('taskJump.title')"
              :aria-invalid="!!error"
              @input="error = ''"
              @keydown.enter="go"
            >
          </Transition>
          <kbd>Esc</kbd>
        </div>
        <div
          class="task-jump-hint"
          :class="{ invalid: !!error }"
          data-test="task-jump-hint"
          role="status"
        >
          {{ error || (found ? t('taskJump.opening') : t('taskJump.hint')) }}
        </div>
      </div>
    </div>
  </Teleport>
</template>

<style scoped>
.task-jump-mask { position: fixed; inset: 0; z-index: 5000; display: flex; justify-content: center; align-items: flex-start; padding: 18vh 16px 0; background: rgba(0, 0, 0, 0.55); }
.task-jump { width: min(560px, 100%); border: 1px solid var(--cm-border); border-radius: 12px; background: var(--cm-surface); box-shadow: 0 20px 60px rgba(0, 0, 0, 0.35); overflow: hidden; }
.task-jump-row { display: flex; align-items: center; gap: 10px; padding: 0 16px; border-bottom: 1px solid var(--cm-border); }
.task-jump-icon { color: var(--cm-muted); font-size: 18px; }
.task-jump-input, .task-jump-found { flex: 1; min-width: 0; height: 56px; font-size: 17px; }
.task-jump-input { border: 0; outline: 0; background: transparent; color: inherit; font-family: inherit; }
.task-jump-input::placeholder { color: var(--cm-muted); }
.task-jump-found { display: flex; align-items: center; gap: 10px; }
.task-jump-code { flex-shrink: 0; color: var(--el-color-primary); font-weight: 600; font-variant-numeric: tabular-nums; }
.task-jump-title { min-width: 0; overflow: hidden; white-space: nowrap; text-overflow: ellipsis; }
/* 输入的内容向上淡出，任务号和标题从下方滑入。 */
.task-jump-morph-leave-active { transition: opacity .12s ease-in, transform .12s ease-in, filter .12s ease-in; }
.task-jump-morph-enter-active { transition: opacity .26s ease-out, transform .26s cubic-bezier(.2, .8, .2, 1); }
.task-jump-morph-leave-to { opacity: 0; transform: translateY(-8px); filter: blur(3px); }
.task-jump-morph-enter-from { opacity: 0; transform: translateY(10px); }
.task-jump-hint { padding: 10px 16px; color: var(--cm-muted); font-size: 12px; }
.task-jump-hint.invalid { color: var(--el-color-danger); }
kbd { padding: 2px 6px; border: 1px solid var(--cm-border); border-radius: 4px; color: var(--cm-muted); font: inherit; font-size: 11px; }
</style>
