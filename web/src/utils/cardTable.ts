import type { CSSProperties } from 'vue'

/** 给 el-table 的 cell-style 用：把列名带到单元格上，手机卡片（styles/cards.css）用它当字段名。 */
export function cardLabel({ column }: { column: { label?: string } }): CSSProperties {
  return { '--cm-label': JSON.stringify(column.label ?? '') } as CSSProperties
}
