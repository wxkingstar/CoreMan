import { readdirSync, readFileSync } from 'node:fs'
import { join, resolve, sep } from 'node:path'
import ts from 'typescript'
import { describe, expect, it } from 'vitest'
import { i18n } from '@/i18n'

const SRC = resolve('src')

function flatten(value: object, prefix = ''): string[] {
  return Object.entries(value).flatMap(([key, entry]) => typeof entry === 'string' ? [prefix + key] : flatten(entry, `${prefix}${key}.`))
}
const known = flatten(i18n.global.messages.value.zh)

/** 从 t( 后面取出整个括号里的内容；引号里的括号不算。 */
function argumentsAt(source: string, start: number): string {
  let depth = 1
  let quote = ''
  for (let i = start; i < source.length; i++) {
    const char = source[i]
    if (quote) {
      if (char === '\\') i++
      else if (char === quote) quote = ''
    } else if (char === "'" || char === '"' || char === '`') quote = char
    else if (char === '(') depth++
    else if (char === ')' && --depth === 0) return source.slice(start, i)
  }
  return ''
}

const escape = (text: string) => text.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')

/** 一个条目名表达式可能取到的写法：写死的部分原样保留，运行时才知道的部分记作 .+ 。 */
function shapes(node: ts.Expression): string[] {
  if (ts.isStringLiteralLike(node)) return [escape(node.text)]
  if (ts.isParenthesizedExpression(node)) return shapes(node.expression)
  if (ts.isConditionalExpression(node)) return [...shapes(node.whenTrue), ...shapes(node.whenFalse)]
  if (ts.isTemplateExpression(node)) {
    return [escape(node.head.text) + node.templateSpans.map(span => '.+' + escape(span.literal.text)).join('')]
  }
  if (ts.isBinaryExpression(node) && node.operatorToken.kind === ts.SyntaxKind.PlusToken) {
    return shapes(node.left).flatMap(left => shapes(node.right).map(right => left + right))
  }
  return ['.+']
}

/** 代码里用到的全部条目名：t('…')、i18n.global.t('…') 和 keypath="…"，附上所在文件。 */
function usedKeys(): Map<string, string> {
  const used = new Map<string, string>()
  for (const file of readdirSync(SRC, { recursive: true, encoding: 'utf8' })) {
    if (!/\.(vue|ts)$/.test(file) || file.startsWith(`i18n${sep}`)) continue
    const source = readFileSync(join(SRC, file), 'utf8')
    const add = (shape: string) => { if (!used.has(shape)) used.set(shape, file) }
    for (const match of source.matchAll(/(?<![\w$.])(?:i18n\.global\.)?t\(/g)) {
      const call = ts.createSourceFile('call.ts', `t(${argumentsAt(source, match.index + match[0].length)})`, ts.ScriptTarget.Latest)
      const statement = call.statements[0]
      if (!statement || !ts.isExpressionStatement(statement) || !ts.isCallExpression(statement.expression)) continue
      const key = statement.expression.arguments[0]
      if (key) shapes(key).forEach(add)
    }
    // 只负责补前缀的小函数：const g = (key: string) => t(`apiTasksGuide.${key}`)，条目名写在 g('…') 里。
    for (const [, wrapper, param, body] of source.matchAll(/\bconst (\w+) = \((\w+): string[^)]*\)[^=\n]*=>(.*)/g)) {
      const names = [...source.matchAll(new RegExp(`(?<![\\w$.])${wrapper}\\('([^']+)'`, 'g'))].map(([, name]) => name)
      for (const [, before, inner, after] of body.matchAll(/\bt\(`([^`$]*)\$\{(\w+)\}([^`$]*)`/g)) {
        if (inner === param) names.forEach(name => add(escape(before + name + after)))
      }
    }
    for (const [, key] of source.matchAll(/\skeypath="([^"]+)"/g)) add(escape(key))
  }
  used.delete('.+')
  return used
}

describe('texts used by the pages', () => {
  // 条目写错或删掉时，页面上显示的是 bots.switch.xxx 这样的代号；三种语言一起删，互相比对发现不了。
  it('all exist in the message catalogue', () => {
    const used = usedKeys()
    // 扫描本身失灵时也要红，而不是「一个都没用到，所以都存在」。
    expect(used.size).toBeGreaterThan(1000)
    expect([...used.keys()]).toEqual(expect.arrayContaining(['apiTasksGuide\\.title', 'advice\\.stats\\.messagesValue']))
    const missing = [...used].filter(([shape]) => {
      const pattern = new RegExp(`^${shape}$`)
      return !known.some(key => pattern.test(key))
    }).map(([shape, file]) => `${file}: ${shape.replace(/\\/g, '')}`)
    expect(missing).toEqual([])
  })
})
