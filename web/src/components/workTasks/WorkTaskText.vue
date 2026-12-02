<script setup lang="ts">
/**
 * 一段给人看的文字：里面提到的任务编号（如「等 T-73 的结果」）变成可点的链接，旁边带状态；
 * 给了 `people`（名字 → 真人或 AI 员工）时，提到的人画成带图标的小胶囊（`avatars` 里有头像的真人用真实头像）。
 * 「测试环境」这类环境说法是关键词：单独高亮，不当成名字（有个 AI 员工就叫「测试」）。
 */
import { computed } from 'vue'
import WorkTaskActor from './WorkTaskActor.vue'
import WorkTaskCode from './WorkTaskCode.vue'

const props = defineProps<{
  text: string
  linked?: Record<string, { title: string; status: string }>
  people?: Record<string, 'human' | 'bot'>
  avatars?: Record<string, string>
}>()
// 与后端 _CODE 一致：前后可以紧挨中文，不能是别的编号的一部分。
const CODE = /(?<![A-Za-z0-9_-])(T-\d+)(?!\d)/
type Part =
  | { text: string }
  | { code: string; title: string; status: string }
  | { name: string; type: 'human' | 'bot' }
  | { keyword: string }
// 环境关键词：先于名字切出来，免得「测试环境」里的「测试」被当成 AI 员工。
const KEYWORD = /((?:测试|正式|生产|线上|预发|开发|预览|沙箱|本地)环境)/

// 一个字的名字太容易误配，不标；长名字先配，免得「王小明」被「小明」截走。
const NAMES = computed(() => {
  const names = Object.keys(props.people ?? {}).filter(n => n.trim().length >= 2)
  if (!names.length) return null
  names.sort((a, b) => b.length - a.length)
  return new RegExp(`(${names.map(n => n.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')).join('|')})`)
})

function withNames(piece: string): Part[] {
  if (!NAMES.value || !piece) return [{ text: piece }]
  return piece.split(NAMES.value).map((s, i) => (i % 2 === 1 ? { name: s, type: props.people![s] } : { text: s }))
}

function withKeywords(piece: string): Part[] {
  return piece.split(KEYWORD).flatMap((s, i) => (i % 2 === 1 ? [{ keyword: s }] : withNames(s)))
}

const parts = computed<Part[]>(() =>
  (props.text || '').split(CODE).flatMap((piece, i) => {
    const info = i % 2 === 1 ? props.linked?.[piece] : undefined
    if (info) return [{ code: piece, ...info }]
    return withKeywords(piece)
  }),
)
</script>

<template>
  <span class="task-text">
    <template
      v-for="(part, i) in parts"
      :key="i"
    >
      <WorkTaskCode
        v-if="'code' in part"
        :code="part.code"
        :status="part.status"
        :title="part.title"
      />
      <WorkTaskActor
        v-else-if="'name' in part"
        :actor="part"
        :avatar="avatars?.[part.name]"
        chip
      />
      <span
        v-else-if="'keyword' in part"
        class="keyword"
        data-test="keyword"
      >{{ part.keyword }}</span>
      <template v-else>{{ part.text }}</template>
    </template>
  </span>
</template>

<style scoped>
.keyword {
  margin: 0 1px; padding: 0 5px; border-radius: 4px; font-weight: 500;
  color: var(--el-color-warning-dark-2); background: var(--el-color-warning-light-9);
}
</style>
