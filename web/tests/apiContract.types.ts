import { readdirSync } from 'node:fs'
import { resolve } from 'node:path'
import ts from 'typescript'

/**
 * 从 web/src/api 的类型声明里读出每个请求函数的参数：有哪些字段、哪些可以不给、哪些可以是 null、固定取值有哪些。
 * 页面拼的数据只受这些类型约束，运行时看不到，所以直接问编译器。
 */
export interface Shape {
  optional?: true
  nullable?: true
  values?: (string | number)[]
  fields?: Record<string, Shape>
  items?: Shape
}

const API_DIR = resolve(process.cwd(), 'src/api')
const OPTIONS: ts.CompilerOptions = {
  strict: true, noEmit: true, skipLibCheck: true, types: [], target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.ESNext,
  moduleResolution: ts.ModuleResolutionKind.Bundler,
}

/** 只认 src/api 里的文件，别的依赖（axios、文案）一概不解析：要的只是接口自己声明的类型。 */
function createProgram(): ts.Program {
  const host = ts.createCompilerHost(OPTIONS)
  const names = new Set(readdirSync(API_DIR).filter((name) => name.endsWith('.ts')).map((name) => name.slice(0, -3)))
  host.resolveModuleNameLiterals = (literals) => literals.map(({ text }) => {
    const name = text.replace(/^(@\/api|\.)\//, '')
    return names.has(name)
      ? { resolvedModule: { resolvedFileName: resolve(API_DIR, `${name}.ts`), extension: ts.Extension.Ts, isExternalLibraryImport: false } }
      : { resolvedModule: undefined }
  })
  return ts.createProgram([...names].map((name) => resolve(API_DIR, `${name}.ts`)), OPTIONS, host)
}

const program = createProgram()
const checker = program.getTypeChecker()

function shapeOf(type: ts.Type, depth = 0): Shape {
  const parts = type.isUnion() ? type.types : [type]
  const real = parts.filter((part) => !(part.flags & (ts.TypeFlags.Undefined | ts.TypeFlags.Null | ts.TypeFlags.Void)))
  const shape: Shape = {}
  if (parts.some((part) => part.flags & ts.TypeFlags.Null)) shape.nullable = true
  if (real.length && real.every((part) => part.isStringLiteral() || part.isNumberLiteral())) {
    shape.values = real.map((part) => (part as ts.LiteralType).value as string | number).sort()
    return shape
  }
  const objects = real.filter((part) => part.flags & ts.TypeFlags.Object || part.isIntersection())
  if (depth > 6 || !objects.length || objects.length !== real.length) return shape
  const lists = objects.filter((part) => checker.isArrayType(part))
  if (lists.length) {
    shape.items = shapeOf(checker.getTypeArguments(lists[0] as ts.TypeReference)[0], depth + 1)
    return shape
  }
  const fields: Record<string, Shape> = {}
  for (const part of objects) {
    // 键不固定的（Record<string, …>）没有字段名可对。
    if (checker.getIndexInfosOfType(part).length) return shape
    for (const property of checker.getPropertiesOfType(part)) {
      const field = shapeOf(checker.getTypeOfSymbol(property), depth + 1)
      if (property.flags & ts.SymbolFlags.Optional) field.optional = true
      fields[property.name] = field
    }
  }
  shape.fields = fields
  return shape
}

/** 某个请求函数的各个参数；`path` 是「模块.导出[.方法]」。 */
export function parameterShapes(path: string): Shape[] {
  const [module, ...names] = path.split('.')
  const file = program.getSourceFile(resolve(API_DIR, `${module}.ts`))
  const exported = file && checker.getSymbolAtLocation(file) && checker.getExportsOfModule(checker.getSymbolAtLocation(file)!).find((item) => item.name === names[0])
  if (!exported) throw new Error(`类型里找不到 ${path}`)
  let type = checker.getTypeOfSymbol(exported)
  for (const name of names.slice(1)) type = checker.getTypeOfSymbol(checker.getPropertyOfType(type, name)!)
  const [signature] = type.getCallSignatures()
  return signature.getParameters().map((parameter) => {
    const shape = shapeOf(checker.getTypeOfSymbol(parameter))
    const declaration = parameter.valueDeclaration
    if (declaration && ts.isParameter(declaration) && (declaration.questionToken || declaration.initializer)) shape.optional = true
    return shape
  })
}
