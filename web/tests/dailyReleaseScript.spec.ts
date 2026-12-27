// 每日发布脚本整段跑一遍：和工作流一样用 Node 直接执行，Git 用真的临时仓库，只有 GitHub（gh）、时钟和写操作之间的停顿是假的。
import { spawnSync } from 'node:child_process'
import { createHash } from 'node:crypto'
import { cpSync, existsSync, mkdirSync, mkdtempSync, readFileSync, realpathSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { delimiter, dirname, join, resolve } from 'node:path'
import { pathToFileURL } from 'node:url'
import { afterEach, beforeEach, describe, expect, it } from 'vitest'
import { combineNotes, type ReleaseDay } from '../src/content/releaseNotes'
// @ts-expect-error 脚本是纯 JS，没有类型声明
import { plan } from '../scripts/github-releases.mjs'

const WEB = resolve(import.meta.dirname, '..')
const NOTES = 'web/src/content/dailyReleases.json'

// 按 GitHub 的规则回答：查询参数、分页和 --jq 取的字段都照做，脚本少写一个就拿不到对的数据。每次调用都记下来。
const FAKE_GH = String.raw`#!/usr/bin/env node
const { appendFileSync, readFileSync } = require('node:fs')
const args = process.argv.slice(2)
const input = args.includes('--input') || args.includes('--notes-file') ? readFileSync(0, 'utf8') : ''
appendFileSync(process.env.FAKE_GH_CALLS, JSON.stringify({ args, input }) + '\n')
const github = JSON.parse(readFileSync(process.env.FAKE_GH_STATE, 'utf8'))
if (args[0] === 'api' && !args.includes('--method')) {
  const url = new URL(args.find(arg => arg.startsWith('repos/')), 'https://api.example.com')
  const query = Object.fromEntries(url.searchParams)
  const size = Number(query.per_page ?? 30)
  const page = Number(query.page ?? 1)
  const jq = args[args.indexOf('--jq') + 1]
  if (url.pathname.endsWith('/pulls')) {
    const field = query.sort === 'updated' ? 'updated_at' : 'created_at'
    const sign = query.direction === 'asc' ? 1 : -1
    const fields = /^\[\.\[\] \| \{(.+)\}\]$/.exec(jq)[1].split(',').map(part => part.split(':'))
    const pick = (row, path) => path.split('.').filter(Boolean).reduce((value, key) => value[key], row)
    console.log(JSON.stringify(github.pulls
      .filter(pr => pr.state === (query.state ?? 'open') && pr.base.ref === query.base)
      .sort((a, b) => sign * a[field].localeCompare(b[field]))
      .slice((page - 1) * size, page * size)
      .map(pr => Object.fromEntries(fields.map(([name, path]) => [name, pick(pr, path ?? name)])))))
  } else if (url.pathname.endsWith('/releases') && jq === '.[] | @json') {
    const rows = args.includes('--paginate') ? github.releases : github.releases.slice(0, size)
    for (const row of rows) console.log(JSON.stringify(row))
  } else process.exit(1)
}
`

const FAKE_CLOCK = `
const now = Date.parse(process.env.FAKE_NOW)
globalThis.Date = class extends Date {
  constructor(...args) { super(...(args.length ? args : [now])) }
  static now() { return now }
}
const later = globalThis.setTimeout
globalThis.setTimeout = (callback, _ms, ...args) => later(callback, 0, ...args)
`

const PLATFORMS = ['linux-amd64', 'linux-arm64', 'darwin-amd64', 'darwin-arm64']
// release.yml 传到 Release 上的全部附件；tests/unit/test_release_assets.py 用真实打包脚本核对同一份名单
const ASSETS = [
  ...PLATFORMS.flatMap(platform => ['', '.sha256', '.manifest.json'].map(suffix => `coreman-runtime-${platform}.tar.gz${suffix}`)),
  'compose.yaml', 'SHA256SUMS',
]

interface Asset { name: string; state: string }
interface Release { tag_name: string; name: string; body: string; assets: Asset[] }
interface Call { args: string[]; input: string }

const uploaded = (names: string[]): Asset[] => names.map(name => ({ name, state: 'uploaded' }))
const quietDay = (date: string): ReleaseDay =>
  ({ date, title: '每日补丁版本', items: [{ type: 'improved', area: 'platform', text: '当天没有 PR 合入。' }] })
// 创建先后按编号，与更新先后不一致
const pull = (number: number, title: string, merged: string | null, updated: string) => ({
  number, title, state: 'closed', base: { ref: 'main' },
  created_at: new Date(Date.UTC(2026, 11, 1) + number * 1000).toISOString(), merged_at: merged, updated_at: updated,
})

/** 这些天之前（不含 before）的 Release 都已发完，标题和说明与记录一致 */
function published(saved: ReleaseDay[], before: string): Release[] {
  const actions: { tag: string; title: string; body: string }[] = plan(combineNotes(saved), new Map(), before)
  return actions.reverse().map(({ tag, title, body }) => ({ tag_name: tag, name: title, body, assets: uploaded(ASSETS) }))
}

let root: string
let env: Record<string, string>

function git(args: string[], at = '2026-12-01T00:00:00+08:00'): string {
  const result = spawnSync('git', args, {
    cwd: root, encoding: 'utf8', env: { ...env, GIT_AUTHOR_DATE: at, GIT_COMMITTER_DATE: at },
  })
  if (result.status !== 0) throw new Error(result.stderr)
  return result.stdout.trim()
}

function commit(at: string): string {
  git(['commit', '-q', '--allow-empty', '-m', at], at)
  return git(['rev-parse', 'HEAD'])
}

function checkout(saved: ReleaseDay[], firstCommit = '2026-12-19T10:00:00+08:00') {
  writeFileSync(join(root, NOTES), JSON.stringify(saved, null, 2) + '\n')
  git(['init', '-q', '-b', 'main'])
  git(['add', NOTES])
  commit(firstCommit)
}

function publish(github: { now: string; pulls?: ReturnType<typeof pull>[]; releases: Release[] }, ...args: string[]) {
  const state = join(root, 'github.json')
  const log = join(root, 'calls.jsonl')
  const output = join(root, 'output')
  writeFileSync(state, JSON.stringify({ pulls: [], ...github }))
  writeFileSync(log, '')
  const result = spawnSync(process.execPath, ['--import', pathToFileURL(join(root, 'clock.mjs')).href, 'web/scripts/github-releases.mjs', ...args], {
    cwd: root, encoding: 'utf8', timeout: 20_000,
    env: { ...env, FAKE_NOW: github.now, FAKE_GH_STATE: state, FAKE_GH_CALLS: log, GITHUB_OUTPUT: output },
  })
  const calls: Call[] = readFileSync(log, 'utf8').split('\n').filter(Boolean).map(line => JSON.parse(line))
  return {
    status: result.status, stdout: result.stdout, stderr: result.stderr, calls,
    writes: calls.filter(call => call.args[0] !== 'api' || call.args.includes('--method')),
    output: existsSync(output) ? readFileSync(output, 'utf8') : '',
  }
}

const option = (call: Call, name: string) => call.args[call.args.indexOf(name) + 1]
const releaseCalls = (calls: Call[]) => calls.filter(call => call.args[0] === 'release')
const targets = (calls: Call[]) => releaseCalls(calls).map(call => [call.args[2], option(call, '--target')])

beforeEach(() => {
  root = realpathSync(mkdtempSync(join(tmpdir(), 'daily-release-')))
  for (const path of ['package.json', 'scripts', 'src/content', 'src/i18n']) {
    cpSync(join(WEB, path), join(root, 'web', path), { recursive: true })
  }
  mkdirSync(join(root, 'bin'))
  writeFileSync(join(root, 'bin/gh'), FAKE_GH, { mode: 0o755 })
  writeFileSync(join(root, 'clock.mjs'), FAKE_CLOCK)
  // 不继承外面的环境：真的 GITHUB_OUTPUT、GH_TOKEN 和本机 Git 配置都不能碰到
  env = {
    PATH: [join(root, 'bin'), dirname(process.execPath), process.env.PATH].join(delimiter),
    HOME: root, TZ: 'UTC', GIT_CONFIG_GLOBAL: '/dev/null', GIT_CONFIG_NOSYSTEM: '1',
    GIT_AUTHOR_NAME: 't', GIT_AUTHOR_EMAIL: 't@example.com', GIT_COMMITTER_NAME: 't', GIT_COMMITTER_EMAIL: 't@example.com',
  }
})

afterEach(() => rmSync(root, { recursive: true, force: true }))

describe('每日发布脚本', () => {
  it('Node 能直接导入，不靠打包工具转译', () => {
    const script = pathToFileURL(join(WEB, 'scripts/github-releases.mjs')).href
    const result = spawnSync(process.execPath, ['--input-type=module', '-e', `await import(${JSON.stringify(script)})`], { env, encoding: 'utf8' })
    expect(result.status, result.stderr).toBe(0)
  })

  describe('有两天没发、一天的标题变了', () => {
    const saved = [quietDay('2026-12-20'), quietDay('2026-12-19')]
    const now = '2026-12-23T00:17:00+08:00'
    const pulls = [
      pull(901, 'feat(web): 新增筛选', '2026-12-21T09:00:00Z', '2026-12-21T09:00:00Z'),
      pull(902, 'fix(feishu): 修复提醒', '2026-12-22T09:00:00Z', '2026-12-22T09:00:00Z'),
      pull(903, 'feat(web): 没合并就关了', null, '2026-12-22T10:00:00Z'),
    ]
    let releases: Release[]

    beforeEach(() => {
      releases = published(saved, '2026-12-21')
      releases[0]!.name = '旧标题'
      checkout(saved)
    })

    it('新记录写回 main，新版本先不标最新，待构建的版本从旧到新交给下一步', () => {
      const blob = readFileSync(join(root, NOTES))
      const run = publish({ now, pulls, releases })
      expect(run.status, run.stderr).toBe(0)

      const [save, ...rest] = run.writes
      expect(save!.args).toEqual(['api', '--method', 'PUT', `repos/{owner}/{repo}/contents/${NOTES}`, '--input', '-'])
      const payload = JSON.parse(save!.input)
      expect(payload).toMatchObject({ branch: 'main', message: 'docs: 更新每日版本记录至 2026-12-22' })
      // GitHub 靠旧内容的 sha 判断有没有覆盖别人的改动
      expect(payload.sha).toBe(createHash('sha1').update(`blob ${blob.length}\0`).update(blob).digest('hex'))
      expect(JSON.parse(Buffer.from(payload.content, 'base64').toString('utf8'))).toEqual([
        { date: '2026-12-22', title: '修复提醒', items: [{ type: 'fixed', area: 'feishu', text: '修复提醒', prs: [902] }] },
        { date: '2026-12-21', title: '新增筛选', items: [{ type: 'new', area: 'console', text: '新增筛选', prs: [901] }] },
        ...saved,
      ])

      expect(rest.map(call => call.args.slice(0, 3))).toEqual([
        ['release', 'edit', 'v1.0.4'], ['release', 'create', 'v1.0.5'], ['release', 'create', 'v1.0.6'],
      ])
      const [edit, ...creates] = rest
      expect(option(edit!, '--title')).toBe('v1.0.4 · 2026-12-20 · 每日补丁版本')
      expect(edit!.input).toContain('当天没有 PR 合入')
      expect(edit!.args.join(' ')).not.toContain('--latest')
      expect(creates.map(call => option(call, '--title'))).toEqual(['v1.0.5 · 2026-12-21 · 新增筛选', 'v1.0.6 · 2026-12-22 · 修复提醒'])
      expect(creates[0]!.input).toContain('新增筛选（#901）')
      expect(creates[1]!.input).toContain('修复提醒（#902）')
      // 镜像和 compose.yaml 还没有，标成最新会让 releases/latest 的下载链接失效
      for (const call of creates) expect(call.args).toContain('--latest=false')

      expect(run.output).toBe('tags=["v1.0.5","v1.0.6"]\n')
    })

    it('--dry-run 只打印要做什么，不写回记录，也不动任何 Release', () => {
      const run = publish({ now, pulls, releases }, '--dry-run')
      expect(run.status, run.stderr).toBe(0)
      expect(run.stdout).toContain('更新 v1.0.4')
      expect(run.stdout).toContain('新建 v1.0.5')
      expect(run.stdout).toContain('新建 v1.0.6')
      expect(run.stdout).toContain('新增筛选（#901）')
      expect(run.writes).toEqual([])
    })
  })

  describe('记录和 Release 都是最新的', () => {
    const saved = ['2026-12-22', '2026-12-21', '2026-12-20', '2026-12-19'].map(quietDay)
    const now = '2026-12-23T06:17:00+08:00'
    let releases: Release[]

    beforeEach(() => {
      releases = published(saved, '2026-12-23')
      checkout(saved)
    })

    it('补漏时没有任何写操作，也没有要构建的版本；旧版本排在第一页之外也认得出来', () => {
      const others = Array.from({ length: 100 }, (_, i) => ({ tag_name: `test-${i}`, name: '', body: '', assets: [] }))
      const run = publish({ now, releases: [...others, ...releases] })
      expect(run.status, run.stderr).toBe(0)
      expect(run.writes).toEqual([])
      expect(run.output).toBe('tags=[]\n')
    })

    const missing = (...names: string[]) => ASSETS.filter(name => !names.includes(name))
    it.each<[string, Asset[]]>([
      ['一个附件都没有', []],
      ['少一个平台的校验文件', uploaded(missing('coreman-runtime-darwin-arm64.tar.gz.sha256'))],
      ['有一个附件没传完', [...uploaded(missing('coreman-runtime-linux-arm64.tar.gz')), { name: 'coreman-runtime-linux-arm64.tar.gz', state: 'starter' }]],
      ['数量够但没有 compose.yaml', uploaded([...missing('compose.yaml'), 'notes.txt'])],
      ['数量够但没有 SHA256SUMS', uploaded([...missing('SHA256SUMS'), 'notes.txt'])],
    ])('最新一天的版本%s，只重新构建这一个', (_, assets) => {
      releases[0]!.assets = assets
      const run = publish({ now, releases })
      expect(run.status, run.stderr).toBe(0)
      expect(run.writes).toEqual([])
      expect(run.output).toBe('tags=["v1.0.6"]\n')
    })
  })

  describe('标签打在哪个提交上', () => {
    const saved = [quietDay('2026-12-20'), quietDay('2026-12-19')]

    it('取北京时间当天最后一个进 main 的提交，分支里的提交不算；没有提交的那天沿用前一天的', () => {
      checkout(saved)
      const dec21 = commit('2026-12-21T18:00:00+08:00')
      git(['switch', '-q', '-c', 'feature'])
      commit('2026-12-21T23:50:00+08:00')
      git(['switch', '-q', 'main'])
      // 第二天早上才合进 main，按 UTC 还是 12-21
      git(['merge', '-q', '--no-ff', '-m', 'merge', 'feature'], '2026-12-22T07:30:00+08:00')
      const dec22 = commit('2026-12-22T23:30:00+08:00')
      commit('2026-12-24T00:05:00+08:00')
      const run = publish({ now: '2026-12-24T00:17:00+08:00', releases: published(saved, '2026-12-21') })
      expect(run.status, run.stderr).toBe(0)
      expect(targets(run.calls)).toEqual([['v1.0.5', dec21], ['v1.0.6', dec22], ['v1.0.7', dec22]])
    })

    it('那天之前 main 上还没有提交就报错退出，不建 Release', () => {
      checkout(saved, '2026-12-22T12:00:00+08:00')
      const run = publish({ now: '2026-12-23T00:17:00+08:00', releases: published(saved, '2026-12-21') })
      expect(run.status).not.toBe(0)
      expect(run.stderr).toContain('2026-12-21 之前 main 上没有提交')
      expect(releaseCalls(run.calls)).toEqual([])
      expect(run.output).toBe('')
    })
  })

  it('补发两天、一页装不下时继续翻页，翻到早于最早那天的那一页才停', () => {
    const saved = [quietDay('2026-12-20'), quietDay('2026-12-19')]
    checkout(saved)
    const times = (count: number, updated: string, from: number) =>
      Array.from({ length: count }, (_, i) => pull(from + i, 'chore: 改动', null, updated))
    const run = publish({
      now: '2026-12-23T00:17:00+08:00',
      releases: published(saved, '2026-12-21'),
      pulls: [
        pull(1000, 'feat: 后一天的功能', '2026-12-22T12:00:00Z', '2026-12-22T12:00:00Z'),
        // 第一页最后一条更新于最早要补的 12-21 的凌晨（按 UTC 还是 12-20），同一天的还没取完
        ...times(98, '2026-12-21T12:00:00Z', 1001),
        pull(1099, 'feat: 第一页的功能', '2026-12-20T16:40:00Z', '2026-12-20T16:40:00Z'),
        pull(1100, 'feat: 第二页的功能', '2026-12-20T16:30:00Z', '2026-12-20T16:30:00Z'),
        ...times(99, '2026-12-20T15:59:59Z', 1101),
        ...times(5, '2026-12-19T00:00:00Z', 1200),
      ],
    })
    expect(run.status, run.stderr).toBe(0)
    const pages = run.calls.flatMap(call => /[?&]page=(\d+)/.exec(call.args[1] ?? '')?.[1] ?? [])
    expect(pages).toEqual(['1', '2'])
    const [later, first] = JSON.parse(Buffer.from(JSON.parse(run.writes[0]!.input).content, 'base64').toString('utf8'))
    const prs = (day: ReleaseDay) => day.items.flatMap(item => item.prs)
    expect([later.date, prs(later)]).toEqual(['2026-12-22', [1000]])
    expect([first.date, prs(first)]).toEqual(['2026-12-21', [1099, 1100]])
  })
})
