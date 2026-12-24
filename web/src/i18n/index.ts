import { workspaceFilesZh, workspaceFilesEn, workspaceFilesJa } from './workspaceFiles'
import { createI18n } from 'vue-i18n'
import { collaborationZh, collaborationEn, collaborationJa } from './collaboration'
import { apiAccessZh, apiAccessEn, apiAccessJa } from './apiAccess'
import { apiTasksGuideZh, apiTasksGuideEn, apiTasksGuideJa } from './apiTasksGuide'
import ja from './ja'
import en from './en'
import skillEditorEn from './skillEditorEn'
import zh from './zh'
import { skillEditorZh, skillEditorJa } from './skillEditor'
import { assistantZh, assistantEn, assistantJa } from './assistant'
import { knowledgeZh, knowledgeEn, knowledgeJa } from './knowledge'
import { autoSwitchZh, autoSwitchEn, autoSwitchJa } from './autoSwitch'
import { onboardingZh, onboardingEn, onboardingJa } from './onboarding'
import { adviceZh, adviceEn, adviceJa } from './advice'
import { homeZh, homeEn, homeJa } from './home'
import { modelProvidersZh, modelProvidersEn, modelProvidersJa } from './modelProviders'

export type Locale = 'zh' | 'ja' | 'en'
const STORAGE_KEY = 'coreman.locale'

const isLocale = (v: string | null): v is Locale => v === 'zh' || v === 'ja' || v === 'en'

// 没选过语言时跟随浏览器：按浏览器的语言偏好顺序取第一个支持的（zh-TW、ja-JP 这类只看主语言），都不支持用英文。
function fromBrowser(): Locale {
  for (const tag of navigator.languages) {
    const language = tag.toLowerCase().split('-')[0]
    if (isLocale(language)) return language
  }
  return 'en'
}

function initial(): Locale {
  try {
    const v = localStorage.getItem(STORAGE_KEY)
    if (isLocale(v)) return v
  } catch {
    /* 私密模式等无 localStorage 时按浏览器语言 */
  }
  return fromBrowser()
}

export const i18n = createI18n({ legacy: false, locale: initial(), fallbackLocale: 'zh', messages: { zh: { ...zh, workspaceFiles: workspaceFilesZh, collaboration: collaborationZh, apiAccess: apiAccessZh, apiTasksGuide: apiTasksGuideZh, skillEditor: skillEditorZh, assistant: assistantZh, knowledge: knowledgeZh, autoSwitch: autoSwitchZh, onboarding: onboardingZh, home: homeZh, advice: adviceZh, ...modelProvidersZh }, ja: { ...ja, workspaceFiles: workspaceFilesJa, collaboration: collaborationJa, apiAccess: apiAccessJa, apiTasksGuide: apiTasksGuideJa, skillEditor: skillEditorJa, assistant: assistantJa, knowledge: knowledgeJa, autoSwitch: autoSwitchJa, onboarding: onboardingJa, home: homeJa, advice: adviceJa, ...modelProvidersJa }, en: { ...en, workspaceFiles: workspaceFilesEn, collaboration: collaborationEn, apiAccess: apiAccessEn, apiTasksGuide: apiTasksGuideEn, skillEditor: skillEditorEn, assistant: assistantEn, knowledge: knowledgeEn, autoSwitch: autoSwitchEn, onboarding: onboardingEn, home: homeEn, advice: adviceEn, ...modelProvidersEn } } })

export function getLocale(): Locale {
  return i18n.global.locale.value as Locale
}

export function setLocale(l: Locale): void {
  i18n.global.locale.value = l
  document.documentElement.lang = l === 'zh' ? 'zh-CN' : l
  try {
    localStorage.setItem(STORAGE_KEY, l)
  } catch {
    /* 私密模式等无 localStorage 时忽略 */
  }
}
