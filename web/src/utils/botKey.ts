const RE = /^[a-z0-9][a-z0-9_-]{1,49}$/
const ALPHABET = 'abcdefghijklmnopqrstuvwxyz0123456789'

export function randomSuffix(length: number, random: () => number = Math.random): string {
  let out = ''
  for (let i = 0; i < length; i++) out += ALPHABET[Math.floor(random() * ALPHABET.length) % ALPHABET.length]
  return out
}

/** 由名称生成机器人标识：英文名转成小写连字符；生成不出合法标识（如中文名）时用 bot-<6 位随机>。 */
export function makeBotKey(name: string, random: () => number = Math.random): string {
  const slug = name
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, '-')
    .replace(/^[-_]+|[-_]+$/g, '')
    .slice(0, 50)
    .replace(/[-_]+$/g, '')
  return RE.test(slug) ? slug : `bot-${randomSuffix(6, random)}`
}

/** 标识被占用时的备选：截短 makeBotKey 的结果给 -<4 位随机> 留位置，结果仍满足后端规则。 */
export function suffixedBotKey(name: string, random: () => number = Math.random): string {
  const suffix = `-${randomSuffix(4, random)}`
  const base = makeBotKey(name, random).slice(0, 50 - suffix.length).replace(/[-_]+$/g, '')
  return `${base}${suffix}`
}
