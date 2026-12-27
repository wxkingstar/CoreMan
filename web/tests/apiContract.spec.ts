import { resolve } from 'node:path'
import { beforeAll, describe, expect, it } from 'vitest'

import { isObject, record, recordRequests, taken, template, type Json, type Sent } from './apiContract.recorder'
import { isRow, NOT_REQUESTS, SAMPLES, unfilled } from './apiContract.samples'
import { parameterShapes, type Shape } from './apiContract.types'

/**
 * 前端发出的请求与后端接口的对照，前端这一侧。
 *
 * 每个请求函数都真的调用一遍，只把传输层换成记录器，录下的方法、地址、参数、请求体与
 * tests/fixtures/web_api_requests.json 比对；后端的 tests/api/test_web_request_contract.py 拿同一份清单去对真实路由。
 * 改了接口调用后用 `npx vitest run tests/apiContract.spec.ts -u` 更新清单，再跑后端那条确认对得上。
 */
interface Entry {
  requests: Sent[]
  /** 类型里声明为可以不给、可以是 null、只能取固定值的请求体字段与查询参数。 */
  optional?: string[]; nullable?: string[]; values?: Record<string, (string | number)[]>
}

const MANIFEST = resolve(process.cwd(), '../tests/fixtures/web_api_requests.json')
const modules = import.meta.glob<Record<string, unknown>>('../src/api/*.ts', { eager: true })
const same = (a: unknown, b: unknown) => JSON.stringify(a) === JSON.stringify(b)

/** 模块里导出的全部函数：直接导出的，和放在一个对象里导出的。 */
const exported = new Map<string, (...args: unknown[]) => unknown>()
for (const [file, module] of Object.entries(modules)) {
  const prefix = file.replace(/^.*\/|\.ts$/g, '')
  for (const [name, value] of Object.entries(module)) {
    if (typeof value === 'function') exported.set(`${prefix}.${name}`, value as never)
    else if (isObject(value)) for (const [key, inner] of Object.entries(value)) if (typeof inner === 'function') exported.set(`${prefix}.${name}.${key}`, inner as never)
  }
}
const samples = new Map<string, unknown[][]>()
for (const [name, calls] of Object.entries(SAMPLES)) {
  if (Array.isArray(calls)) samples.set(name, calls)
  else for (const [key, list] of Object.entries(calls)) samples.set(`${name}.${key}`, list as unknown[][])
}

/** 某个参数落在请求的哪里：整个请求体（或它的一部分字段）、请求体里的一项、查询参数。对不上的是路径参数。 */
function locate(arg: unknown, request: Sent): string | null {
  const plain = JSON.parse(JSON.stringify(arg ?? null) ?? 'null') as Json
  if (plain === null) return null
  const query: Record<string, string> = Object.fromEntries(new URLSearchParams(request.query))
  for (const place of [request.body, query]) {
    if (!isObject(place)) { if (same(place, plain)) return ''; continue }
    if (isObject(plain) && Object.keys(plain).length && Object.entries(plain).every(([key, value]) => same(place[key], place === query ? String(value) : value))) return ''
    const hit = Object.keys(place).filter((key) => same(place[key], place === query ? String(plain) : plain))
    if (hit.length === 1) return hit[0]
  }
  return null
}

const join = (prefix: string, name: string) => (prefix ? `${prefix}.${name}` : name)

/** 把一个参数的声明摊平成「字段路径 → 约束」，同时核对样例把声明的字段填全了。 */
function flatten(shape: Shape, path: string, given: unknown[], entry: Required<Pick<Entry, 'optional' | 'nullable' | 'values'>>, missing: string[]) {
  if (path) {
    if (shape.optional) entry.optional.push(path)
    if (shape.nullable) entry.nullable.push(path)
    if (shape.values) entry.values[path] = shape.values
  }
  if (shape.items) flatten(shape.items, `${path}[]`, given.flatMap((value) => (Array.isArray(value) ? value as unknown[] : [])), entry, missing)
  for (const [name, field] of Object.entries(shape.fields ?? {})) {
    // 整个参数可以不给、字段又直接摊在请求里的，每个字段都可以不给。
    if (!path && shape.optional) field.optional = true
    const values = given.filter(isObject).filter((value) => name in value).map((value) => value[name])
    if (!values.length) missing.push(join(path, name))
    flatten(field, join(path, name), values, entry, missing)
  }
}

const manifest: Record<string, Entry> = {}
const missing: string[] = []
const silent: string[] = []

recordRequests()
beforeAll(async () => {
  for (const [name, calls] of [...samples].sort(([a], [b]) => (a < b ? -1 : 1))) {
    const call = exported.get(name)
    if (!call) continue
    const shapes = parameterShapes(name)
    const requests: Sent[] = []
    const facts = { optional: [] as string[], nullable: [] as string[], values: {} as Record<string, (string | number)[]> }
    const places = new Map<number, string>()
    unfilled.clear()
    for (const args of calls) {
      const result = await Promise.resolve(call(...args)).catch(() => undefined)
      let sent = taken()
      // 只给出链接、由浏览器自己去取的：等同于一次 GET。
      if (!sent.length && typeof result === 'string') { record('GET', result); sent = taken() }
      if (sent.length !== 1) silent.push(`${name}(${JSON.stringify(args)}) 发出 ${sent.length} 个请求`)
      for (const request of sent) {
        const { method, path, ...rest } = request
        requests.push({ method, route: template(path, args), path, ...rest })
        args.forEach((arg, index) => {
          const place = isRow(Object(arg) as object) ? null : locate(arg, request)
          if (place !== null) places.set(index, place)
        })
      }
    }
    missing.push(...[...unfilled].map((field) => `${name}：整行里的 ${field}`))
    shapes.forEach((_, index) => { if (calls.every((args) => args[index] === undefined)) missing.push(`${name}：第 ${index + 1} 个参数`) })
    for (const [index, place] of places) {
      const lost: string[] = []
      flatten(shapes[index], place, calls.map((args) => args[index]).filter((arg) => arg !== undefined && arg !== null), facts, lost)
      missing.push(...lost.map((field) => `${name}：${field}`))
    }
    const entry: Entry = { requests }
    if (facts.optional.length) entry.optional = facts.optional.sort()
    if (facts.nullable.length) entry.nullable = facts.nullable.sort()
    if (Object.keys(facts.values).length) entry.values = facts.values
    manifest[name] = entry
  }
})

describe('requests sent by web/src/api', () => {
  it('has a sample call for every exported function', () => {
    const known = [...samples.keys(), ...NOT_REQUESTS]
    expect([...exported.keys()].filter((name) => !known.includes(name))).toEqual([])
    expect(known.filter((name) => !exported.has(name))).toEqual([])
    expect(silent).toEqual([])
  })

  it('fills in every declared parameter and field, so that none is left out of the comparison', () => {
    expect(missing).toEqual([])
  })

  it('sends exactly what the shared manifest lists', async () => {
    await expect(`${JSON.stringify(manifest, null, 1)}\n`).toMatchFileSnapshot(MANIFEST)
  })
})
