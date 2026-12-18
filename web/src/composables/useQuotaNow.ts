import { onMounted, onUnmounted, ref } from 'vue'

// 同一页的额度条共用一个时钟，倒计时按分钟显示。
const now = ref(Date.now())
let timer: ReturnType<typeof setInterval>
let subscribers = 0

export function useQuotaNow() {
  onMounted(() => {
    if (++subscribers === 1) {
      now.value = Date.now()
      timer = setInterval(() => { now.value = Date.now() }, 30000)
    }
  })
  onUnmounted(() => {
    if (--subscribers === 0) clearInterval(timer)
  })
  return now
}
