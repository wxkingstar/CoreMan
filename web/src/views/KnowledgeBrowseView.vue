<script setup lang="ts">
import NoteMarkdown from '@/components/assistant/NoteMarkdown.vue'
import LoadState from '@/components/LoadState.vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { computed, onMounted, reactive, ref, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import { knowledgeBrowse, type BrowsePage, type BrowsePageDetail } from '@/api/knowledge'
import { errorMessage } from '@/utils/errors'
import { formatDateTime } from '@/utils/format'
import { namedLinks } from '@/utils/knowledgeLinks'
import { usePagedList } from '@/utils/pagedList'

/** 全体成员看的知识库：浏览、搜索、看一页、报错。 */
const { t } = useI18n()
const TOPICS = ['company', 'systems', 'roles', 'bots', 'decisions', 'playbooks', 'other']
const filters = reactive({ topic: '', q: '' })
const pages = usePagedList<BrowsePage>(knowledgeBrowse.pages, filters)
const open = ref<boolean | null>(null), openError = ref('')

async function start() {
  openError.value = ''
  try {
    open.value = (await knowledgeBrowse.overview()).open
    if (open.value) await pages.load()
  } catch (e) { openError.value = errorMessage(e) }
}
onMounted(start)

const path = ref('')
const page = ref<BrowsePageDetail | null>(null)
const loading = ref(false), error = ref('')
let generation = 0
async function loadPage() {
  const request = ++generation
  page.value = null
  error.value = ''
  if (!path.value) return
  loading.value = true
  try {
    const found = await knowledgeBrowse.page(path.value)
    if (request === generation) page.value = found
  } catch (e) {
    if (request === generation) error.value = errorMessage(e)
  } finally {
    if (request === generation) loading.value = false
  }
}
watch(path, loadPage)
// 服务端用中文标在句末，换成界面语言的说法。
const content = computed(() => namedLinks((page.value?.content ?? '').replace(/〔仅供参考〕/g, `〔${t('knowledge.browse.reference')}〕`)))

async function report() {
  const target = path.value
  let problem: string
  try {
    const answer = await ElMessageBox.prompt(t('knowledge.browse.reportBody'), t('knowledge.browse.report'), {
      inputType: 'textarea', inputValidator: value => !!value?.trim() || t('knowledge.browse.reportEmpty'),
      confirmButtonText: t('knowledge.browse.reportSend'), cancelButtonText: t('common.cancel'),
    })
    problem = answer.value.trim()
  } catch { return }
  try {
    await knowledgeBrowse.report(target, problem)
    ElMessage.success(t('knowledge.browse.reported'))
  } catch (e) { ElMessage.error(errorMessage(e)) }
}
</script>

<template>
  <div class="knowledge-browse">
    <div class="page-header cm-page-header">
      <h2>{{ t('knowledge.title') }}</h2>
      <p class="cm-page-intro">
        {{ t('knowledge.browse.intro') }}
      </p>
    </div>
    <LoadState
      :loading="open === null && !openError"
      :error="openError"
      @retry="start"
    />
    <el-empty
      v-if="open === false"
      :description="t('knowledge.browse.closed')"
    />
    <template v-if="open">
      <el-form
        :inline="true"
        @submit.prevent="pages.first"
      >
        <el-form-item :label="t('knowledge.pages.topic')">
          <el-select
            v-model="filters.topic"
            clearable
            style="width: 150px"
            @change="pages.first"
          >
            <el-option
              v-for="value in TOPICS"
              :key="value"
              :label="t(`knowledge.pages.topics.${value}`)"
              :value="value"
            />
          </el-select>
        </el-form-item>
        <el-form-item :label="t('knowledge.items.search')">
          <el-input
            v-model="filters.q"
            clearable
            :placeholder="t('knowledge.browse.searchHint')"
            style="width: 280px"
            data-test="browse-search"
          />
        </el-form-item>
        <el-form-item>
          <el-button
            type="primary"
            data-test="browse-query"
            @click="pages.first"
          >
            {{ t('knowledge.items.query') }}
          </el-button>
        </el-form-item>
      </el-form>
      <LoadState
        :error="pages.error.value"
        @retry="pages.load"
      />
      <el-table
        v-loading="pages.loading.value"
        :data="pages.items.value"
        :empty-text="t('knowledge.browse.empty')"
        row-key="path"
      >
        <el-table-column
          :label="t('knowledge.pages.name')"
          min-width="420"
        >
          <template #default="{ row }: { row: BrowsePage }">
            <el-button
              link
              type="primary"
              :data-test="`browse-open-${row.path}`"
              @click="path = row.path"
            >
              {{ row.title }}
            </el-button>
            <p class="hint">
              {{ row.summary }}
            </p>
            <ul
              v-if="row.snippets.length"
              class="snippets"
            >
              <li
                v-for="(text, index) in row.snippets"
                :key="index"
              >
                {{ text }}
              </li>
            </ul>
          </template>
        </el-table-column>
        <el-table-column
          :label="t('knowledge.pages.topic')"
          width="140"
        >
          <template #default="{ row }: { row: BrowsePage }">
            {{ t(`knowledge.pages.topics.${row.topic}`) }}
          </template>
        </el-table-column>
        <el-table-column
          :label="t('knowledge.pages.updated')"
          width="180"
        >
          <template #default="{ row }: { row: BrowsePage }">
            {{ row.updated_at ? formatDateTime(row.updated_at) : t('knowledge.browse.live') }}
          </template>
        </el-table-column>
      </el-table>
      <el-pagination
        :total="pages.total.value"
        :current-page="pages.page.value"
        :page-size="pages.perPage.value"
        :page-sizes="[20, 50, 100]"
        layout="total, prev, pager, next, sizes"
        @current-change="pages.turn"
        @size-change="pages.resize"
      />
    </template>
    <el-drawer
      :model-value="!!path"
      size="min(860px, 100%)"
      :title="page?.title ?? ''"
      @close="path = ''"
    >
      <LoadState
        :loading="loading"
        :error="error"
        @retry="loadPage"
      />
      <div
        v-if="page"
        data-test="browse-page"
      >
        <p class="hint">
          {{ t('knowledge.browse.legend') }}
          <template v-if="page.omitted">
            {{ t('knowledge.browse.omitted', { n: page.omitted }) }}
          </template>
        </p>
        <el-button
          class="report"
          data-test="browse-report"
          @click="report"
        >
          {{ t('knowledge.browse.report') }}
        </el-button>
        <NoteMarkdown
          :content="content"
          :resolve="(target) => [target]"
          @open-link="path = $event"
        />
      </div>
    </el-drawer>
  </div>
</template>

<style scoped>
.hint { margin: 4px 0 0; color: var(--el-text-color-secondary); font-size: 12px; line-height: 1.6; }
.snippets { margin: 4px 0 0; padding-left: 18px; font-size: 12px; line-height: 1.6; }
.report { margin: 12px 0; }
.el-pagination { margin-top: 12px; }
</style>
