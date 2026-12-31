import { ref, type Ref } from 'vue'
import type { Page } from '@/api/types'
import { errorMessage } from '@/utils/errors'

/** 一个页签里的一张分页表。几张表同在一页，所以页码不写进地址栏。 */
export function usePagedList<T>(fetcher: (query: Record<string, string | number>) => Promise<Page<T>>, filters: Record<string, string>) {
  const items: Ref<T[]> = ref([])
  const total = ref(0), page = ref(1), perPage = ref(20), loading = ref(false), error = ref('')
  let generation = 0
  async function load() {
    const request = ++generation
    loading.value = true
    error.value = ''
    try {
      const chosen = Object.fromEntries(Object.entries(filters).filter(([, value]) => value !== ''))
      const res = await fetcher({ page: page.value, per_page: perPage.value, ...chosen })
      if (request !== generation) return
      items.value = res.items
      total.value = res.total
    } catch (e) {
      if (request !== generation) return
      error.value = errorMessage(e)
      // 总数留着：清零的话分页条会以为只剩一页，自动跳回第 1 页，把失败原因冲掉。
      items.value = []
    } finally {
      if (request === generation) loading.value = false
    }
  }
  function first() { page.value = 1; return load() }
  function turn(to: number) { page.value = to; return load() }
  function resize(size: number) { perPage.value = size; return first() }
  return { items, total, page, perPage, loading, error, load, first, turn, resize }
}
