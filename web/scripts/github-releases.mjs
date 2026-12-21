// 把「版本更新」页的按天记录（src/content/releaseNotes.ts）同步成 GitHub Release，让仓库的 Releases 也能看到每天的迭代。
// 每个已经过完的北京时间日期一条，标签打在当天最后一个合进 main 的提交上：
// - releaseNotes.ts 的 VERSIONED_FROM 之前的日子是只有说明的每日更新 daily-YYYY-MM-DD，当天打过版本标签（version）的跳过，那一天由 release.yml 负责；
// - VERSIONED_FROM 起每天是一个补丁版本：写了 version 的用它，没写的接着上一天加第三位（v1.0.0 → v1.0.1）。新建的版本标签
//   写进 GITHUB_OUTPUT 的 tags，由每日工作流接着调 release.yml 发镜像和 compose.yaml（GITHUB_TOKEN 推的标签不会自己触发工作流）。
// 已发布的条目标题或内容变了会就地更新，标签不动；当天还没过完、但手动打过标签的版本也会更新说明。
// 用法：node web/scripts/github-releases.mjs [--dry-run]（需要 Node 22.18+ 直接运行 .ts，gh 已登录或设置了 GH_TOKEN）。
import { execFileSync } from 'node:child_process'
import { appendFileSync } from 'node:fs'
import { pathToFileURL } from 'node:url'
import { DAILY_NOTES, combineNotes, versionsOf } from '../src/content/releaseNotes.ts'
import zh from '../src/i18n/zh.ts'

const TYPES = ['new', 'improved', 'fixed']
const FOOTER = 'CoreMan 每天都在迭代，这里列出这一天（北京时间）合进 main、使用者能感知到的新功能、改进和修复，完整历史见管理台「版本更新」页。'
  + '每日更新不单独发布镜像，部署和升级请使用 vX.Y.Z 版本标签。'
const AUTO_FROM = '2026-12-19'
const UPGRADE = '镜像标签与版本号相同，升级：`./deploy/coreman upgrade all <版本标签>`；快速体验用本版本附带的 compose.yaml。'
const VERSIONED_FOOTER = 'CoreMan 每天发一个补丁版本，这里列出这一天（北京时间）合进 main、使用者能感知到的新功能、改进和修复，完整历史见管理台「版本更新」页。' + UPGRADE
const AUTO_FOOTER = 'CoreMan 每天发布一个补丁版本，按北京时间汇总当天合入 main 的 PR。完整历史见管理台「版本更新」页。' + UPGRADE

export function tagFor(day, version) {
  return version ?? `daily-${day.date}`
}

export function titleFor(day, version) {
  return version ? `${version} · ${day.date} · ${day.title}` : `${day.date} · ${day.title}`
}

export function renderBody(day, version) {
  const { types, areas } = zh.releaseNotes
  const lines = []
  for (const type of TYPES) {
    const items = day.items.filter(item => item.type === type)
    if (!items.length) continue
    lines.push(`### ${types[type]}`, '')
    for (const item of items) {
      const prs = item.prs?.length ? `（${item.prs.map(pr => `#${pr}`).join('、')}）` : ''
      const text = item.text.endsWith('。') ? `${item.text.slice(0, -1)}${prs}。` : `${item.text}${prs}`
      lines.push(`- **${areas[item.area]}**：${text}`)
    }
    lines.push('')
  }
  const footer = !version ? FOOTER : day.date >= AUTO_FROM ? AUTO_FOOTER : VERSIONED_FOOTER
  lines.push('---', '', footer)
  return lines.join('\n')
}

/** 北京时间的今天，YYYY-MM-DD */
export function beijingToday(now = new Date()) {
  return new Intl.DateTimeFormat('en-CA', { timeZone: 'Asia/Shanghai', year: 'numeric', month: '2-digit', day: '2-digit' }).format(now)
}

const normalize = text => (text ?? '').replace(/\r\n/g, '\n').trim()

/**
 * 算出要新建和要更新的 Release，按日期从早到晚排，新建时先建早的，列表里最新的一天排在最前。
 * @param existing 已有 Release，tag → { name, body }
 */
export function plan(days, existing, today) {
  const versions = versionsOf(days)
  const actions = []
  for (const day of [...days].sort((a, b) => a.date.localeCompare(b.date))) {
    const version = versions.get(day.date)
    if (!version && day.version) continue
    const tag = tagFor(day, version)
    const title = titleFor(day, version)
    const body = renderBody(day, version)
    const current = existing.get(tag)
    if (!current) {
      if (day.date < today) actions.push({ kind: 'create', date: day.date, tag, title, body, versioned: Boolean(version) })
    } else if (current.name !== title || normalize(current.body) !== normalize(body)) {
      actions.push({ kind: 'update', date: day.date, tag, title, body })
    }
  }
  return actions
}

function run(command, args, input) {
  return execFileSync(command, args, { input, encoding: 'utf8', stdio: ['pipe', 'pipe', 'inherit'], maxBuffer: 64 * 1024 * 1024 })
}

/** 当天（北京时间）结束前 main 上最后一个提交；只沿 first-parent 走，即合并进 main 的那一刻 */
function lastCommitOf(date) {
  const sha = run('git', ['rev-list', '-1', '--first-parent', `--before=${date}T23:59:59+08:00`, 'HEAD']).trim()
  if (!sha) throw new Error(`${date} 之前 main 上没有提交`)
  return sha
}

const sleep = ms => new Promise(resolve => setTimeout(resolve, ms))

// 19 日已有部分手写记录，从这一天开始补齐。已归档的日期不随 PR 改名而变化。
export function missingDates(saved, today) {
  const done = new Set(saved.map(day => day.date))
  const dates = []
  for (let time = Date.parse(AUTO_FROM); time < Date.parse(today); time += 86400000) {
    const date = new Date(time).toISOString().slice(0, 10)
    if (!done.has(date)) dates.push(date)
  }
  return dates
}

const areas = [
  ['feishu', /飞书|feishu|lark/i], ['wecom', /企微|企业微信|wecom/i],
  ['assistant', /个人助理|assistant/i], ['tasks', /任务|work-tasks/i],
  ['runtime', /运行时|runtime/i], ['skills', /技能|skill/i],
  ['systems', /业务系统|systems/i], ['console', /管理台|工作台|首页|\(web\)/i],
]

function change({ number, title }) {
  const prefix = title.match(/^(feat|fix|chore|docs|test|ci|perf|refactor|build|style|revert)(?:\([^)]+\))?!?[:：]\s*/i)
  const text = title.slice(prefix?.[0].length ?? 0).trim() || title
  const kind = prefix?.[1].toLowerCase()
  const type = kind === 'fix' || /^修复/.test(text) ? 'fixed'
    : kind === 'feat' || /^新增/.test(text) ? 'new' : 'improved'
  const area = areas.find(([, pattern]) => pattern.test(title))?.[0] ?? 'platform'
  return { type, area, text, prs: [number] }
}

export function generateDays(dates, pulls) {
  const groups = new Map(dates.map(date => [date, new Map()]))
  for (const pr of pulls) {
    if (!pr.merged_at || pr.base !== 'main') continue
    groups.get(beijingToday(new Date(pr.merged_at)))?.set(pr.number, pr)
  }
  return dates.map(date => {
    const items = [...groups.get(date).values()].sort((a, b) => a.number - b.number).map(change)
    if (!items.length) return {
      date, title: '每日补丁版本',
      items: [{ type: 'improved', area: 'platform', text: '当天没有 PR 合入 main，按计划发布每日补丁版本。' }],
    }
    const first = items.find(item => item.type === 'new') ?? items[0]
    const headline = Array.from(first.text).slice(0, 60).join('')
    return { date, title: headline + (items.length > 1 ? ' 等 ' + items.length + ' 项更新' : ''), items }
  })
}

// 按更新时间倒序翻页。合并时间不会晚于更新时间，无需依赖搜索索引或 1000 条搜索上限。
function mergedPulls(start) {
  const pulls = []
  for (let page = 1; ; page++) {
    const batch = JSON.parse(run('gh', ['api',
      'repos/{owner}/{repo}/pulls?base=main&state=closed&sort=updated&direction=desc&per_page=100&page=' + page,
      '--jq', '[.[] | {number,title,merged_at,updated_at,base:.base.ref}]']))
    pulls.push(...batch)
    if (batch.length < 100 || beijingToday(new Date(batch.at(-1).updated_at)) < start) return pulls
  }
}

function saveDays(days) {
  const path = 'web/src/content/dailyReleases.json'
  const content = Buffer.from(JSON.stringify(days, null, 2) + '\n').toString('base64')
  const sha = run('git', ['rev-parse', 'HEAD:' + path]).trim()
  run('gh', ['api', '--method', 'PUT', 'repos/{owner}/{repo}/contents/' + path, '--input', '-'],
    JSON.stringify({ branch: 'main', message: 'docs: 更新每日版本记录至 ' + days[0].date, sha, content }))
}

// 标签创建后若构建中断，下次继续。已完成的新版之前不再重建旧镜像，避免 latest 回退。
export function pendingBuilds(days, existing, today) {
  const tags = []
  for (const [date, tag] of [...versionsOf(days)].reverse()) {
    if (date >= today) continue
    if (existing.get(tag)?.complete) break
    tags.unshift(tag)
  }
  return tags
}

async function main() {
  const dryRun = process.argv.includes('--dry-run')
  const today = beijingToday()
  const dates = missingDates(DAILY_NOTES, today)
  const generated = dates.length ? generateDays(dates, mergedPulls(dates[0])) : []
  const saved = [...generated, ...DAILY_NOTES].sort((a, b) => b.date.localeCompare(a.date))
  const days = combineNotes(saved)
  const listed = run('gh', ['api', '--paginate', 'repos/{owner}/{repo}/releases?per_page=100', '--jq', '.[] | @json'])
  const existing = new Map(listed.split('\n').filter(Boolean).map(line => {
    const release = JSON.parse(line)
    const assets = new Set(release.assets.filter(asset => asset.state === 'uploaded').map(asset => asset.name))
    // 四个平台各有安装包、清单和校验文件，另有 compose 和总校验表。
    const complete = assets.size >= 14 && assets.has('compose.yaml') && assets.has('SHA256SUMS')
    return [release.tag_name, { name: release.name ?? '', body: release.body ?? '', complete }]
  }))
  const actions = plan(days, existing, today)
  const built = pendingBuilds(days, existing, today)
  if (generated.length && !dryRun) saveDays(saved)
  if (built.length) console.log('待构建版本：' + built.join(', '))
  if (!actions.length) console.log('GitHub Release 已与版本更新记录一致')
  for (const action of actions) {
    if (action.kind === 'create') {
      const target = lastCommitOf(action.date)
      console.log(`新建 ${action.tag} → ${target.slice(0, 8)}：${action.title}`)
      if (dryRun) {
        console.log(action.body)
        continue
      }
      // 先不标 Latest：每日更新没有镜像和 compose.yaml；补丁版本等 release.yml 传完附件再标，releases/latest 不会短暂 404
      run('gh', ['release', 'create', action.tag, '--target', target, '--title', action.title, '--notes-file', '-', '--latest=false'], action.body)
    } else {
      console.log(`更新 ${action.tag}：${action.title}`)
      if (dryRun) continue
      run('gh', ['release', 'edit', action.tag, '--title', action.title, '--notes-file', '-'], action.body)
    }
    // GitHub 对连续写操作有频率限制，补发多天时放慢一点
    await sleep(1500)
  }
  if (process.env.GITHUB_OUTPUT) appendFileSync(process.env.GITHUB_OUTPUT, `tags=${JSON.stringify(built)}\n`)
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) await main()
