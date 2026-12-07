<script setup lang="ts">
import { nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { Search } from '@element-plus/icons-vue'
import { useI18n } from 'vue-i18n'
import { useRouter } from 'vue-router'
import { parseTaskCode, taskJumpOpen } from '@/utils/taskJump'

const { t } = useI18n()
const router = useRouter()
const text = ref('')
const invalid = ref(false)
const input = ref<HTMLInputElement | null>(null)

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
onBeforeUnmount(() => { window.removeEventListener('keydown', onKey); close() })

watch(taskJumpOpen, async (open) => {
  if (!open) return
  text.value = ''
  invalid.value = false
  await nextTick()
  input.value?.focus()
})

function go(e: KeyboardEvent): void {
  if (e.isComposing || !text.value.trim()) return
  const code = parseTaskCode(text.value)
  if (!code) { invalid.value = true; return }
  close()
  void router.push({ name: 'work-task', params: { code } })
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
          <input
            ref="input"
            v-model="text"
            class="task-jump-input"
            data-test="task-jump-input"
            type="text"
            autocomplete="off"
            spellcheck="false"
            :placeholder="t('taskJump.placeholder')"
            :aria-label="t('taskJump.title')"
            :aria-invalid="invalid"
            @input="invalid = false"
            @keydown.enter="go"
          >
          <kbd>Esc</kbd>
        </div>
        <div
          class="task-jump-hint"
          :class="{ invalid }"
          data-test="task-jump-hint"
          role="status"
        >
          {{ invalid ? t('taskJump.invalid') : t('taskJump.hint') }}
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
.task-jump-input { flex: 1; min-width: 0; height: 56px; border: 0; outline: 0; background: transparent; color: inherit; font: inherit; font-size: 17px; }
.task-jump-input::placeholder { color: var(--cm-muted); }
.task-jump-hint { padding: 10px 16px; color: var(--cm-muted); font-size: 12px; }
.task-jump-hint.invalid { color: var(--el-color-danger); }
kbd { padding: 2px 6px; border: 1px solid var(--cm-border); border-radius: 4px; color: var(--cm-muted); font: inherit; font-size: 11px; }
</style>
