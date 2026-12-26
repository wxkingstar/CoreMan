import { Blob as NodeBlob } from 'node:buffer'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { ApiError, http } from '@/api/client'
import { myAssistant } from '@/api/myAssistant'
import { workTasks } from '@/api/workTasks'
import { i18n } from '@/i18n'

afterEach(() => { vi.restoreAllMocks(); vi.unstubAllGlobals() })

describe('import and export calls', () => {
  it('uploads the archive as a form with the preview flags and a long timeout', async () => {
    const post = vi.spyOn(http, 'post').mockResolvedValue({ data: { code: 0, data: { digest: 'd' } } } as never)
    const file = new File(['zip'], 'notes.zip', { type: 'application/zip' })
    await myAssistant.importArchive(file, { dryRun: true, overwrite: false })
    await myAssistant.importArchive(file, { dryRun: false, overwrite: true, expect: 'abc' })
    const [url, first, config] = post.mock.calls[0] as unknown as [string, FormData, { timeout: number }]
    expect(url).toBe('/api/me/assistant/import')
    expect(first.get('archive')).toBeInstanceOf(File)
    expect([first.get('dry_run'), first.get('overwrite'), first.get('expect')]).toEqual(['true', 'false', null])
    expect(config.timeout).toBe(180000)
    const second = post.mock.calls[1][1] as FormData
    expect([second.get('dry_run'), second.get('overwrite'), second.get('expect')]).toEqual(['false', 'true', 'abc'])
  })

  it('downloads the export as a blob and reports a failure with its status', async () => {
    const blob = new Blob(['zip'])
    const get = vi.spyOn(http, 'get').mockResolvedValueOnce({ data: blob } as never)
    expect(await myAssistant.exportArchive()).toBe(blob)
    expect(get.mock.calls[0]).toEqual(['/api/me/assistant/export', { responseType: 'blob', timeout: 180000 }])
    get.mockRejectedValueOnce({ response: { status: 409 }, message: 'Request failed with status code 409' })
    const failure = await myAssistant.exportArchive().catch((e: unknown) => e)
    expect(failure).toBeInstanceOf(ApiError)
    expect((failure as ApiError).status).toBe(409)
  })

  // 要二进制时，后端失败应答的 JSON 也被包成 Blob：说明在里面。
  it('says why the export failed in the words of the backend', async () => {
    vi.stubGlobal('Blob', NodeBlob)
    const message = '加密保存的个人内容已不可读取'
    const data = new NodeBlob([JSON.stringify({ code: 409, message })], { type: 'application/json' })
    vi.spyOn(http, 'get').mockRejectedValueOnce({ response: { status: 409, data }, message: 'Request failed with status code 409' })
    const failure = await myAssistant.exportArchive().catch((e: unknown) => e)
    expect(failure).toBeInstanceOf(ApiError)
    expect(failure).toMatchObject({ status: 409, code: 409, message })
  })

  it('explains a gateway error page instead of showing the status code in English', async () => {
    vi.stubGlobal('Blob', NodeBlob)
    const data = new NodeBlob(['<html>Bad Gateway</html>'], { type: 'text/html' })
    vi.spyOn(http, 'get').mockRejectedValueOnce({ response: { status: 502, data }, message: 'Request failed with status code 502' })
    await expect(myAssistant.exportArchive()).rejects.toMatchObject({ status: 502, message: i18n.global.t('requestError.server') })
  })

  it('says why the plain-text version of a task could not be read', async () => {
    const data = JSON.stringify({ code: 404, message: '任务不存在' })
    vi.spyOn(http, 'get').mockRejectedValueOnce({ response: { status: 404, data }, message: 'Request failed with status code 404' })
    await expect(workTasks.markdown('T-404')).rejects.toMatchObject({ status: 404, code: 404, message: '任务不存在' })
  })
})
