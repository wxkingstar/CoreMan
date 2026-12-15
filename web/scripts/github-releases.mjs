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
import { RELEASE_NOTES, versionsOf } from '../src/content/releaseNotes.ts'
import zh from '../src/i18n/zh.ts'

const TYPES = ['new', 'improved', 'fixed']
const FOOTER = 'CoreMan 每天都在迭代，这里列出这一天（北京时间）合进 main、使用者能感知到的新功能、改进和修复，完整历史见管理台「版本更新」页。'
  + '每日更新不单独发布镜像，部署和升级请使用 vX.Y.Z 版本标签。'
const VERSIONED_FOOTER = 'CoreMan 每天发一个补丁版本，这里列出这一天（北京时间）合进 main、使用者能感知到的新功能、改进和修复，完整历史见管理台「版本更新」页。'
  + '镜像标签与版本号相同，升级：`./deploy/coreman upgrade all <版本标签>`；快速体验用本版本附带的 compose.yaml。'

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
  lines.push('---', '', version ? VERSIONED_FOOTER : FOOTER)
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

async function main() {
  const dryRun = process.argv.includes('--dry-run')
  const listed = run('gh', ['api', '--paginate', 'repos/{owner}/{repo}/releases?per_page=100', '--jq', '.[] | @json'])
  const existing = new Map(listed.split('\n').filter(Boolean).map(line => JSON.parse(line)).map(release => [release.tag_name, { name: release.name ?? '', body: release.body ?? '' }]))
  const actions = plan(RELEASE_NOTES, existing, beijingToday())
  const built = []
  if (!actions.length) console.log('GitHub Release 已与版本更新记录一致')
  for (const action of actions) {
    if (action.kind === 'create') {
      const target = lastCommitOf(action.date)
      console.log(`新建 ${action.tag} → ${target.slice(0, 8)}：${action.title}`)
      if (dryRun) continue
      // 先不标 Latest：每日更新没有镜像和 compose.yaml；补丁版本等 release.yml 传完附件再标，releases/latest 不会短暂 404
      run('gh', ['release', 'create', action.tag, '--target', target, '--title', action.title, '--notes-file', '-', '--latest=false'], action.body)
      if (action.versioned) built.push(action.tag)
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
