import { bots } from '@/api/admin'
import type { BotOut } from '@/api/types'

/** 当前用户能看到的全部 AI 员工。接口每页最多 200 个，逐页取完：只取第一页的话，最早建的那些选不到。 */
export async function allBots(): Promise<BotOut[]> {
  const all: BotOut[] = []
  for (let page = 1; ; page++) {
    const data = await bots.list({ scope: 'all', page, per_page: 200 })
    all.push(...data.items)
    if (all.length >= data.total || !data.items.length) return all
  }
}
