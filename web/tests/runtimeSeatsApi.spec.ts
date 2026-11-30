import { beforeEach, describe, expect, it, vi } from 'vitest'

import { http } from '@/api/client'
import { runtimeSeats } from '@/api/runtimeNodes'

describe('runtime seats API', () => {
  beforeEach(() => vi.restoreAllMocks())

  // Claude 席位读额度是一次真实请求，节点最长等 90 秒、平台 130 秒，默认的 15 秒会先超时。
  it('waits long enough for a seat quota probe', async () => {
    const post = vi.spyOn(http, 'post').mockResolvedValue({ data: { code: 0, data: { observed: true, seats: [] } } })
    await runtimeSeats.probeQuota('n1', 'claude', 'aaaaaaaaaaaa')
    expect(post).toHaveBeenCalledTimes(1)
    expect(post.mock.calls[0][0]).toMatch(/\/aaaaaaaaaaaa\/quota-probe$/)
    expect(post.mock.calls[0][2]).toEqual({ timeout: 150000 })
  })
})
