// 把「版本更新」页的按天记录（src/content/releaseNotes.ts）同步成 GitHub Release，让仓库的 Releases 也能看到每天的迭代。
// 每个已经过完的北京时间日期一条：标签 daily-YYYY-MM-DD 打在当天最后一个合进 main 的提交上；当天打过版本标签（version）的跳过，
// 那一天由版本发布流程（release.yml）负责。已发布的条目标题或内容变了会就地更新，标签不动。
// 用法：node web/scripts/github-releases.mjs [--dry-run]（需要 Node 22.18+ 直接运行 .ts，gh 已登录或设置了 GH_TOKEN）。
import { execFileSync } from 'node:child_process'
import { pathToFileURL } from 'node:url'
import { RELEASE_NOTES } from '../src/content/releaseNotes.ts'
import zh from '../src/i18n/zh.ts'

const TYPES = ['new', 'improved', 'fixed']
const FOOTER = 'CoreMan 每天都在迭代，这里列出这一天（北京时间）合进 main、使用者能感知到的新功能、改进和修复，完整历史见管理台「版本更新」页。'
  + '每日更新不单独发布镜像，部署和升级请使用 vX.Y.Z 版本标签。'

export function tagFor(day) {
  return `daily-${day.date}`
}

export function titleFor(day) {
  return `${day.date} · ${day.title}`
}

export function renderBody(day) {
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
  lines.push('---', '', FOOTER)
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
  const finished = days.filter(day => day.date < today).sort((a, b) => a.date.localeCompare(b.date))
  const newest = finished.at(-1)?.date
  const actions = []
  for (const day of finished) {
    if (day.version) continue
    const tag = tagFor(day)
    const title = titleFor(day)
    const body = renderBody(day)
    const current = existing.get(tag)
    if (!current) actions.push({ kind: 'create', date: day.date, tag, title, body, latest: day.date === newest })
    else if (current.name !== title || normalize(current.body) !== normalize(body)) actions.push({ kind: 'update', date: day.date, tag, title, body })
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
  if (!actions.length) {
    console.log('GitHub Release 已与版本更新记录一致')
    return
  }
  for (const action of actions) {
    if (action.kind === 'create') {
      const target = lastCommitOf(action.date)
      console.log(`新建 ${action.tag} → ${target.slice(0, 8)}${action.latest ? '（Latest）' : ''}：${action.title}`)
      if (dryRun) continue
      run('gh', ['release', 'create', action.tag, '--target', target, '--title', action.title, '--notes-file', '-', `--latest=${action.latest}`], action.body)
    } else {
      console.log(`更新 ${action.tag}：${action.title}`)
      if (dryRun) continue
      run('gh', ['release', 'edit', action.tag, '--title', action.title, '--notes-file', '-'], action.body)
    }
    // GitHub 对连续写操作有频率限制，补发多天时放慢一点
    await sleep(1500)
  }
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) await main()
