import { ref } from 'vue'

/** 全局跳转框是否打开：顶部搜索框和快捷键共用这一个开关。 */
export const taskJumpOpen = ref(false)

const CODE = /(?<![A-Za-z0-9_-])T-?(\d+)(?!\d)/i

/** 从输入里认出任务号：`T-1599`、`t1599`、纯数字 `1599`，或带任务号的完整链接。认不出返回 null。 */
export function parseTaskCode(input: string): string | null {
  const text = input.trim()
  if (/^#?\d+$/.test(text)) return `T-${text.replace('#', '')}`
  const found = CODE.exec(text)
  return found ? `T-${found[1]}` : null
}
