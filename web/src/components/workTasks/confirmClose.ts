import { ElMessageBox } from 'element-plus'

/** 关一件事之前：下面还有在执行的子任务，会被一并叫停、取消，先让人确认。 */
export async function confirmClose(
  running: { code: string; title: string }[],
  t: (key: string, named: Record<string, unknown>) => string,
): Promise<boolean> {
  if (!running.length) return true
  const codes = running.slice(0, 5).map(c => `${c.code} ${c.title}`).join('；')
  try {
    await ElMessageBox.confirm(t('workTasks.runningChildrenWarn', { n: running.length, codes }), { type: 'warning' })
    return true
  } catch {
    return false
  }
}
