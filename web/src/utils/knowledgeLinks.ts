/** 知识库正文里的链接换成 NoteMarkdown 能在原地打开的双链。 */

const RELATIVE = /\[([^[\]\n|]+)\]\(([^)#\s]+?)\.md(?:#[^)\s]*)?\)/g
const NAMED = /〔页面 ([^〕\n|[\]]+)〕/g

/** 原文里的相对链接（`../systems/orders.md`），`path` 是当前页；站外地址不动。 */
export function relativeLinks(content: string, path: string): string {
  return content.replace(RELATIVE, (whole, label: string, target: string) => {
    if (target.includes('://') || target.startsWith('/')) return whole
    const parts = path.split('/').slice(0, -1)
    for (const part of target.split('/')) {
      if (part === '..') parts.pop()
      else if (part !== '.') parts.push(part)
    }
    // 目录页和旧日志不同步过来，指向它们的只留文字。
    if (/^(?:index|log)(?:-|$)/.test(parts.join('/'))) return label
    return `[[${parts.join('/')}|${label}]]`
  })
}

/** 给 AI 员工和成员看的内容里，链接已经写成「文字〔页面 systems/orders〕」。 */
export function namedLinks(content: string): string {
  return content.replace(NAMED, (_, path: string) => `〔[[${path}|${path}]]〕`)
}
