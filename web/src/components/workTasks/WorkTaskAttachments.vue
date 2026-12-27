<!--
  任务附件：群里发给这件事的文件、在这里上传的，做这件事的 AI 员工随时能取。
  每个文件一张小卡片，一行能放几张；左侧色块写扩展名（悬停看类型名），图片直接显示缩略图（点开全屏预览）。整块都能拖文件进来上传，一次可多个。
  上传的人和能管这件事的人可以删（后端给 can_delete）。
  图片、PDF、文本、音视频带一个预览图标，点图标或文件名在页面上全屏预览；其他类型点了直接下载。
-->
<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { useI18n } from 'vue-i18n'
import { ElMessage, ElMessageBox } from 'element-plus'
import { Delete, Loading, UploadFilled, View } from '@element-plus/icons-vue'
import { http } from '@/api/client'
import { workTasks, type WorkTaskAttachment } from '@/api/workTasks'
import { formatBytes, formatClock } from '@/utils/format'
import LoadState from '@/components/LoadState.vue'
import WorkTaskAttachmentPreview, { type PreviewKind } from './WorkTaskAttachmentPreview.vue'

const props = defineProps<{ code: string }>()
const { t } = useI18n()
const items = ref<WorkTaskAttachment[]>([])
const loadError = ref('')
const queue = ref<{ key: number; name: string; size: number }[]>([])
const dragging = ref(false)
const removing = ref<number | null>(null)
const picker = ref<HTMLInputElement | null>(null)
let depth = 0
let seq = 0

type Kind = 'image' | 'pdf' | 'doc' | 'sheet' | 'slide' | 'archive' | 'video' | 'audio' | 'code' | 'text' | 'other'
const EXT: Record<string, Kind> = {
  png: 'image', jpg: 'image', jpeg: 'image', gif: 'image', webp: 'image', bmp: 'image', svg: 'image', heic: 'image', ico: 'image',
  pdf: 'pdf',
  doc: 'doc', docx: 'doc', rtf: 'doc', odt: 'doc', pages: 'doc',
  xls: 'sheet', xlsx: 'sheet', xlsm: 'sheet', csv: 'sheet', tsv: 'sheet', ods: 'sheet', numbers: 'sheet',
  ppt: 'slide', pptx: 'slide', key: 'slide', odp: 'slide',
  zip: 'archive', rar: 'archive', '7z': 'archive', tar: 'archive', gz: 'archive', tgz: 'archive', bz2: 'archive', xz: 'archive',
  mp4: 'video', mov: 'video', avi: 'video', mkv: 'video', webm: 'video',
  mp3: 'audio', wav: 'audio', m4a: 'audio', aac: 'audio', flac: 'audio', ogg: 'audio', opus: 'audio',
  json: 'code', yaml: 'code', yml: 'code', xml: 'code', html: 'code', sql: 'code', py: 'code', js: 'code', ts: 'code',
  go: 'code', java: 'code', sh: 'code', css: 'code', vue: 'code',
  txt: 'text', md: 'text', log: 'text',
}

function ext(name: string): string {
  const dot = name.lastIndexOf('.')
  return dot > 0 && dot < name.length - 1 ? name.slice(dot + 1).toLowerCase() : ''
}

/** 先看扩展名，没有或不认识再看 content_type。 */
function kind(name: string, mime = ''): Kind {
  const byExt = EXT[ext(name)]
  if (byExt) return byExt
  const m = mime.toLowerCase()
  if (m.startsWith('image/')) return 'image'
  if (m.startsWith('video/')) return 'video'
  if (m.startsWith('audio/')) return 'audio'
  if (m === 'application/pdf') return 'pdf'
  if (m.startsWith('text/')) return 'text'
  return 'other'
}

/** 色块里的字：扩展名（最多 4 个字母），没有扩展名就写类型。 */
function badge(name: string, mime = ''): string {
  const e = ext(name)
  if (e && e.length <= 4) return e.toUpperCase()
  return kind(name, mime) === 'other' ? 'FILE' : t(`workTasks.attachments.kinds.${kind(name, mime)}`)
}

/** 浏览器能直接显示的才预览；表格里只有 CSV/TSV 是纯文本。 */
function previewKind(name: string, k: Kind): PreviewKind | null {
  if (k === 'image' || k === 'pdf' || k === 'video' || k === 'audio') return k
  if (k === 'text' || k === 'code') return 'text'
  if (k === 'sheet' && ['csv', 'tsv'].includes(ext(name))) return 'text'
  return null
}

const MIME: Record<string, string> = {
  jpg: 'image/jpeg', svg: 'image/svg+xml', ico: 'image/x-icon', mov: 'video/quicktime', mkv: 'video/x-matroska',
  mp3: 'audio/mpeg', m4a: 'audio/mp4', opus: 'audio/ogg',
}

/** 下载接口统一回 octet-stream，按类型补回真实类型（SVG、PDF 靠它才能显示）。 */
function mimeOf(name: string, mime: string, k: PreviewKind): string {
  if (k === 'pdf') return 'application/pdf'
  if (k === 'text') return 'text/plain'
  const m = mime.toLowerCase()
  if (m.startsWith(`${k}/`)) return m
  const e = ext(name)
  return MIME[e] ?? `${k}/${e}`
}

const files = computed(() => items.value.map((item) => {
  const k = kind(item.filename, item.content_type)
  return { ...item, kind: k, preview: previewKind(item.filename, k) }
}))
/**
 * 图片缩略图：接口要带登录态，取回字节包成对象链接再给 <img>。
 * 先取服务端缩好的小图；取不到（如本地存储、对象存储不支持处理）再退回原图，
 * 原图太大的不取（免得一进页面就下几十兆）。都取不到或浏览器不认的格式照旧显示色块。
 */
const THUMB_LIMIT = 10 * 1024 * 1024
const THUMB_SOURCE_LIMIT = 20 * 1024 * 1024
const thumbs = ref<Record<number, string>>({})
const thumbFailed = ref<Record<number, true>>({})
const fetching = new Set<number>()
let alive = true

async function fetchThumb(item: WorkTaskAttachment): Promise<Blob> {
  const get = async (url: string) => (await http.get<Blob>(url, { responseType: 'blob', timeout: 0 })).data
  try {
    return new Blob([await get(workTasks.attachmentThumbUrl(props.code, item.id))], { type: 'image/webp' })
  } catch (err) {
    if (item.size > THUMB_LIMIT) throw err
    return new Blob([await get(workTasks.attachmentUrl(props.code, item.id))], { type: mimeOf(item.filename, item.content_type, 'image') })
  }
}

async function loadThumb(item: WorkTaskAttachment & { preview: PreviewKind | null }): Promise<void> {
  if (item.preview !== 'image' || item.size > THUMB_SOURCE_LIMIT) return
  if (thumbs.value[item.id] || thumbFailed.value[item.id] || fetching.has(item.id)) return
  fetching.add(item.id)
  try {
    const url = URL.createObjectURL(await fetchThumb(item))
    if (alive && items.value.some((x) => x.id === item.id)) thumbs.value = { ...thumbs.value, [item.id]: url }
    else URL.revokeObjectURL(url)
  } catch {
    thumbFailed.value = { ...thumbFailed.value, [item.id]: true }
  } finally {
    fetching.delete(item.id)
  }
}
/**
 * 缩略图滚到附近才取，同时最多取两张（退回原图时一张可能有几兆）。
 * 不然一进页面十几张图一起下，慢网络下会把任务详情和刷新请求都堵住。
 */
const THUMB_PARALLEL = 2
type ThumbItem = WorkTaskAttachment & { preview: PreviewKind | null }
const waiting: ThumbItem[] = []
let active = 0
function queueThumb(item: ThumbItem): void {
  if (item.preview !== 'image' || item.size > THUMB_SOURCE_LIMIT) return
  if (waiting.some((w) => w.id === item.id)) return
  waiting.push(item)
  pump()
}
function pump(): void {
  while (alive && active < THUMB_PARALLEL && waiting.length) {
    const next = waiting.shift()!
    active += 1
    void loadThumb(next).finally(() => {
      active -= 1
      pump()
    })
  }
}
const observer = typeof IntersectionObserver === 'undefined'
  ? null
  : new IntersectionObserver((entries) => {
    for (const entry of entries) {
      if (!entry.isIntersecting) continue
      observer?.unobserve(entry.target)
      const item = files.value.find((f) => f.id === Number((entry.target as HTMLElement).dataset.attachmentId))
      if (item) queueThumb(item)
    }
  }, { rootMargin: '200px' })
function watchThumb(el: unknown, item: ThumbItem): void {
  if (!(el instanceof HTMLElement) || item.preview !== 'image' || thumbs.value[item.id]) return
  if (!observer) {
    queueThumb(item)
    return
  }
  el.dataset.attachmentId = String(item.id)
  observer.observe(el)
}
function thumbBroken(id: number): void {
  dropThumb(id)
  thumbFailed.value = { ...thumbFailed.value, [id]: true }
}
function dropThumb(id: number): void {
  const url = thumbs.value[id]
  if (!url) return
  URL.revokeObjectURL(url)
  const rest = { ...thumbs.value }
  delete rest[id]
  thumbs.value = rest
}

const previewing = ref<{ url: string; filename: string; kind: PreviewKind; mime: string } | null>(null)

/** 能预览的点了在页面上打开；按着 Cmd/Ctrl/Shift 点照旧走浏览器（新标签下载）。 */
function open(event: MouseEvent, item: WorkTaskAttachment & { preview: PreviewKind | null }): void {
  if (!item.preview || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return
  event.preventDefault()
  show(item)
}
function show(item: WorkTaskAttachment & { preview: PreviewKind | null }): void {
  if (!item.preview) return
  previewing.value = {
    url: workTasks.attachmentUrl(props.code, item.id),
    filename: item.filename,
    kind: item.preview,
    mime: mimeOf(item.filename, item.content_type, item.preview),
  }
}

async function load(): Promise<void> {
  try {
    items.value = await workTasks.attachments(props.code)
    loadError.value = ''
  } catch (err) {
    // 取不到不等于没有附件：写明原因，已经列出的留着。
    loadError.value = err instanceof Error && err.message ? err.message : t('common.loadFailed')
  }
}

async function upload(list: File[]): Promise<void> {
  if (!list.length) return
  const entries = list.map((file) => ({ key: ++seq, name: file.name, size: file.size, file }))
  queue.value.push(...entries.map(({ key, name, size }) => ({ key, name, size })))
  let ok = 0
  for (const entry of entries) {
    try {
      await workTasks.uploadAttachment(props.code, entry.file)
      ok += 1
    } catch (err) {
      const why = err instanceof Error && err.message ? err.message : t('workTasks.attachments.failed')
      ElMessage.error(t('workTasks.attachments.fileFailed', { name: entry.name, why }))
    } finally {
      queue.value = queue.value.filter((q) => q.key !== entry.key)
    }
  }
  if (ok) {
    ElMessage.success(ok > 1 ? t('workTasks.attachments.uploadedMany', { n: ok }) : t('workTasks.attachments.uploaded'))
    await load()
  }
}

async function remove(item: WorkTaskAttachment): Promise<void> {
  try {
    await ElMessageBox.confirm(
      t('workTasks.attachments.deleteConfirm', { name: item.filename }),
      t('workTasks.attachments.deleteTitle'),
      { type: 'warning', confirmButtonText: t('workTasks.attachments.delete'), cancelButtonText: t('common.cancel') },
    )
  } catch {
    return
  }
  removing.value = item.id
  try {
    await workTasks.deleteAttachment(props.code, item.id)
    items.value = items.value.filter((x) => x.id !== item.id)
    dropThumb(item.id)
    ElMessage.success(t('workTasks.attachments.deleted'))
  } catch (err) {
    ElMessage.error(err instanceof Error && err.message ? err.message : t('workTasks.attachments.deleteFailed'))
  } finally {
    removing.value = null
  }
}

function picked(event: Event): void {
  const input = event.target as HTMLInputElement
  const list = Array.from(input.files ?? [])
  input.value = ''
  void upload(list)
}

const carriesFiles = (event: DragEvent) => Array.from(event.dataTransfer?.types ?? []).includes('Files')

function dragEnter(event: DragEvent): void {
  if (!carriesFiles(event)) return
  depth += 1
  dragging.value = true
}
function dragOver(event: DragEvent): void {
  if (!carriesFiles(event)) return
  if (event.dataTransfer) event.dataTransfer.dropEffect = 'copy'
}
function dragLeave(event: DragEvent): void {
  if (!carriesFiles(event)) return
  depth = Math.max(0, depth - 1)
  if (!depth) dragging.value = false
}
function dropped(event: DragEvent): void {
  depth = 0
  dragging.value = false
  void upload(Array.from(event.dataTransfer?.files ?? []))
}

onMounted(load)
onBeforeUnmount(() => {
  alive = false
  observer?.disconnect()
  Object.values(thumbs.value).forEach((url) => URL.revokeObjectURL(url))
})
</script>

<template>
  <div
    class="block attachments"
    :class="{ dragging }"
    data-test="work-task-attachments"
    @dragenter.prevent="dragEnter"
    @dragover.prevent="dragOver"
    @dragleave.prevent="dragLeave"
    @drop.prevent="dropped"
  >
    <h4 class="label">
      {{ t('workTasks.attachments.title') }}
      <span
        v-if="items.length"
        class="count"
      >{{ items.length }}</span>
      <input
        ref="picker"
        type="file"
        multiple
        hidden
        data-test="attachment-picker"
        @change="picked"
      >
    </h4>
    <p class="sub">
      {{ t('workTasks.attachments.hint') }}
    </p>
    <LoadState
      :error="loadError"
      @retry="load"
    />

    <ul
      v-if="files.length || queue.length"
      class="files"
    >
      <li
        v-for="item in files"
        :key="item.id"
        :ref="(el) => watchThumb(el, item)"
        class="file"
        data-test="attachment-item"
      >
        <button
          v-if="thumbs[item.id]"
          type="button"
          class="thumb"
          :title="t('workTasks.attachments.preview')"
          data-test="attachment-thumb"
          @click="show(item)"
        >
          <img
            :src="thumbs[item.id]"
            :alt="item.filename"
            @error="thumbBroken(item.id)"
          >
        </button>
        <span
          v-else
          class="badge"
          :class="`k-${item.kind}`"
          :title="t(`workTasks.attachments.kinds.${item.kind}`)"
          data-test="attachment-badge"
        >{{ badge(item.filename, item.content_type) }}</span>
        <span class="body">
          <a
            class="name"
            :href="workTasks.attachmentUrl(code, item.id)"
            :title="item.filename"
            rel="noopener noreferrer"
            data-test="attachment-name"
            @click="open($event, item)"
          >{{ item.filename }}</a>
          <span class="meta">
            <span>{{ formatBytes(item.size) }}</span>
            <span
              class="from"
              :title="item.from"
            >{{ item.from }}</span>
            <span v-if="item.added_at">{{ formatClock(item.added_at) }}</span>
          </span>
        </span>
        <el-button
          v-if="item.preview"
          class="action"
          text
          circle
          size="small"
          :icon="View"
          :aria-label="t('workTasks.attachments.preview')"
          :title="t('workTasks.attachments.preview')"
          data-test="attachment-preview-button"
          @click="show(item)"
        />
        <el-button
          v-if="item.can_delete"
          class="action remove"
          text
          circle
          size="small"
          :icon="Delete"
          :loading="removing === item.id"
          :aria-label="t('workTasks.attachments.delete')"
          :title="t('workTasks.attachments.delete')"
          data-test="attachment-delete"
          @click="remove(item)"
        />
      </li>
      <li
        v-for="q in queue"
        :key="`q${q.key}`"
        class="file pending"
        data-test="attachment-uploading"
      >
        <span
          class="badge"
          :class="`k-${kind(q.name)}`"
        >{{ badge(q.name) }}</span>
        <span class="body">
          <span class="name">{{ q.name }}</span>
          <span class="meta">
            <span class="uploading"><el-icon class="is-loading"><Loading /></el-icon>{{ t('workTasks.attachments.uploading') }}</span>
            <span>{{ formatBytes(q.size) }}</span>
          </span>
        </span>
      </li>
    </ul>

    <button
      type="button"
      class="drop"
      :class="{ compact: files.length || queue.length }"
      data-test="attachment-drop"
      @click="picker?.click()"
    >
      <el-icon class="drop-icon">
        <UploadFilled />
      </el-icon>
      <span>
        <strong>{{ dragging ? t('workTasks.attachments.dropNow') : t('workTasks.attachments.drop') }}</strong>
        <span class="limit">{{ t('workTasks.attachments.limit') }}</span>
      </span>
    </button>

    <WorkTaskAttachmentPreview
      v-if="previewing"
      v-bind="previewing"
      @close="previewing = null"
    />
  </div>
</template>

<style scoped>
.label {
  display: flex; align-items: center; gap: 8px; margin: 0 0 6px;
  font-size: 13px; line-height: 1.5; font-weight: 600; color: var(--el-text-color-secondary);
}
.count {
  min-width: 18px; padding: 0 6px; border-radius: 9px; text-align: center;
  font-size: 12px; font-weight: 500; background: var(--el-fill-color); color: var(--el-text-color-regular);
}
.block p { margin: 0; }
.sub { color: var(--el-text-color-secondary); font-size: 13px; }

.attachments { position: relative; border-radius: 8px; transition: background-color .15s; }
.attachments.dragging { background: var(--el-color-primary-light-9); }

.files {
  margin: 10px 0 0; padding: 0; list-style: none;
  display: grid; gap: 8px; grid-template-columns: repeat(auto-fill, minmax(240px, 1fr));
}
.file {
  display: flex; gap: 8px; align-items: center; min-width: 0; padding: 6px 6px 6px 8px;
  border: 1px solid var(--el-border-color-lighter); border-radius: 8px; background: var(--el-bg-color);
}
.file:hover { border-color: var(--el-border-color); }
.action { flex: none; margin: 0 !important; color: var(--el-text-color-secondary); }
.action:hover, .action:focus-visible { color: var(--el-color-primary); }
.remove:hover, .remove:focus-visible { color: var(--el-color-danger); }
.file.pending { opacity: .75; }
.body { display: grid; gap: 2px; min-width: 0; flex: 1; }
.name {
  font-size: 13px; color: var(--el-text-color-primary);
  overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
}
a.name { color: var(--el-color-primary); text-decoration: none; }
a.name:hover { text-decoration: underline; }
.meta {
  display: flex; gap: 0 8px; font-size: 12px; color: var(--el-text-color-secondary);
  overflow: hidden; white-space: nowrap;
}
.meta > span { flex: none; }
.meta > span.from { flex: 0 1 auto; min-width: 0; overflow: hidden; text-overflow: ellipsis; }
.uploading { display: inline-flex; align-items: center; gap: 4px; color: var(--el-color-primary); }

.badge {
  --c: var(--el-color-info);
  flex: none; width: 34px; height: 34px; border-radius: 6px;
  display: grid; place-items: center; padding: 0 2px; overflow: hidden;
  font-size: 10px; font-weight: 700; line-height: 1.1; text-align: center; white-space: nowrap;
  color: var(--c); background: color-mix(in srgb, var(--c) 14%, transparent);
}
.thumb {
  flex: none; width: 34px; height: 34px; padding: 0; border: 1px solid var(--el-border-color-lighter);
  border-radius: 6px; overflow: hidden; background: var(--el-fill-color-light); cursor: zoom-in;
}
.thumb:hover, .thumb:focus-visible { border-color: var(--el-color-primary); outline: none; }
.thumb img { display: block; width: 100%; height: 100%; object-fit: cover; }
.k-pdf { --c: #D9363E; }
.k-doc { --c: #2B6CD4; }
.k-sheet { --c: #1A8A4A; }
.k-slide { --c: #D2691E; }
.k-image { --c: #8E44AD; }
.k-video { --c: #C2185B; }
.k-audio { --c: #00838F; }
.k-archive { --c: #8D6E2F; }
.k-code { --c: #455A9C; }
.k-text { --c: var(--el-text-color-regular); }
:global(html.dark .k-pdf) { --c: #F0757B; }
:global(html.dark .k-doc) { --c: #79A8F2; }
:global(html.dark .k-sheet) { --c: #5FC98B; }
:global(html.dark .k-slide) { --c: #F2A35E; }
:global(html.dark .k-image) { --c: #C38FDB; }
:global(html.dark .k-video) { --c: #F27BA5; }
:global(html.dark .k-audio) { --c: #5CC8D2; }
:global(html.dark .k-archive) { --c: #D2B272; }
:global(html.dark .k-code) { --c: #94A6E0; }

.drop {
  box-sizing: border-box; width: 100%; margin-top: 10px; padding: 18px 12px;
  display: flex; align-items: center; justify-content: center; gap: 10px;
  border: 1px dashed var(--el-border-color); border-radius: 8px; background: transparent;
  color: var(--el-text-color-secondary); font: inherit; font-size: 13px; cursor: pointer; text-align: left;
  transition: border-color .15s, color .15s, background-color .15s;
}
.drop.compact { padding: 10px 12px; }
.drop:hover, .drop:focus-visible, .dragging .drop {
  border-color: var(--el-color-primary); color: var(--el-color-primary); outline: none;
}
.dragging .drop { border-style: solid; background: var(--el-bg-color); }
.drop strong { font-weight: 500; margin-right: 8px; }
.drop-icon { font-size: 22px; flex: none; }
.drop.compact .drop-icon { font-size: 18px; }
.limit { color: var(--el-text-color-secondary); font-size: 12px; }
</style>
