import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { healthReport } from '@/api/healthReport'
import BotHealthReport from '@/components/BotHealthReport.vue'
import { i18n } from '@/i18n'

let wrapper: VueWrapper | undefined
afterEach(() => { wrapper?.unmount(); wrapper = undefined; vi.unstubAllGlobals() })

const frame = (kind: string, data: unknown) => `event: ${kind}\ndata: ${JSON.stringify(data)}\n\n`

/** 一段一段给的应答；读取方提前停下时 cancelled 变成 true，pulled 是一共被读走几段。 */
function streamed(chunks: string[]) {
  const seen = { pulled: 0, cancelled: false }
  const encoder = new TextEncoder()
  const stream = new ReadableStream<Uint8Array>({
    pull(controller) {
      if (seen.pulled < chunks.length) controller.enqueue(encoder.encode(chunks[seen.pulled++]))
      else controller.close()
    },
    cancel() { seen.cancelled = true },
  }, { highWaterMark: 0 })
  return { response: new Response(stream, { status: 200 }), seen }
}

/** 打开弹框点一次「检查运行环境」，返回弹框里显示的全部文字。 */
async function shownAfterRun(response: Response): Promise<string> {
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue(response))
  wrapper = mount(BotHealthReport, { props: { botId: 'b1' }, global: { plugins: [ElementPlus, i18n], stubs: { teleport: true } } })
  await wrapper.get('button').trigger('click')
  await flushPromises()
  await wrapper.findAll('button').find(button => button.text() === '检查运行环境')!.trigger('click')
  await vi.waitFor(() => { if (!wrapper!.find('.el-alert--warning').exists()) throw new Error('no failure shown yet') })
  return wrapper.text()
}

describe('a health report that fails', () => {
  it('shows why the backend refused to start it', async () => {
    const refused = new Response(JSON.stringify({ code: 409, message: '机器人尚未分配实例' }), { status: 409 })
    const text = await shownAfterRun(refused)
    expect(wrapper!.get('.el-alert--warning').text()).toBe('机器人尚未分配实例')
    expect(text).not.toContain('环境报告已生成')
  })

  // 网关的报错页不是 JSON：没有后端的说明，也不能把解析错误抛给用户。
  it('falls back to the status code when the refusal is not JSON', async () => {
    await shownAfterRun(new Response('<html>Bad Gateway</html>', { status: 502 }))
    expect(wrapper!.get('.el-alert--warning').text()).toContain('502')
  })

  it('shows the reason reported halfway and keeps what already arrived', async () => {
    const { response, seen } = streamed([
      frame('text', { text: '工作目录正常' }),
      frame('error', { message: '已有运行环境检查正在进行，请稍后重试。' }),
      frame('text', { text: '之后的内容' }) + frame('done', {}),
    ])
    const text = await shownAfterRun(response)
    expect(wrapper!.get('.el-alert--warning').text()).toBe('已有运行环境检查正在进行，请稍后重试。')
    expect(text).toContain('工作目录正常')
    expect(text).not.toContain('之后的内容')
    expect(text).not.toContain('环境报告已生成')
    expect(seen).toEqual({ pulled: 2, cancelled: true })
  })
})

describe('health report stream', () => {
  const read = (response: Response, kinds: string[] = []) => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(response))
    return healthReport('b1', new AbortController().signal, event => { kinds.push(event.kind) })
  }

  it('fails when the response has no body at all', async () => {
    await expect(read(new Response(null, { status: 200 }))).rejects.toThrow()
  })

  // 一直没有分隔符的内容会无限攒在内存里：超过 256 KB 就停，不等对方发完。
  it('stops reading once a single message grows past 256 KB', async () => {
    const { response, seen } = streamed(['data: ', ...Array.from({ length: 40 }, () => 'x'.repeat(32 * 1024))])
    await expect(read(response)).rejects.toThrow()
    expect(seen.cancelled).toBe(true)
    expect(seen.pulled).toBeLessThanOrEqual(10)
  })

  // 上限管的是没读完的那一条，不是整份报告：分很多条发来的长报告要能看完。
  it('reads a long report made of many small messages to the end', async () => {
    const kinds: string[] = []
    const { response } = streamed([...Array.from({ length: 12 }, () => frame('text', { text: 'x'.repeat(32 * 1024) })), frame('done', {})])
    await read(response, kinds)
    expect(kinds).toEqual([...Array.from({ length: 12 }, () => 'text'), 'done'])
  })
})
