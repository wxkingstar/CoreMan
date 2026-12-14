import { workspaceFilesZh, workspaceFilesEn } from './workspaceFiles'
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
import { homeZh, homeEn, homeJa } from './home'

export type Locale = 'zh' | 'ja' | 'en'
const STORAGE_KEY = 'coreman.locale'

function saved(): Locale {
  try {
    const v = localStorage.getItem(STORAGE_KEY)
    return v === 'ja' || v === 'en' ? v : 'zh'
  } catch {
    return 'zh'
  }
}

export const i18n = createI18n({ legacy: false, locale: saved(), fallbackLocale: 'zh', messages: { zh: { ...zh, workspaceFiles: workspaceFilesZh, collaboration: collaborationZh, apiAccess: apiAccessZh, apiTasksGuide: apiTasksGuideZh, skillEditor: skillEditorZh, assistant: assistantZh, knowledge: knowledgeZh, autoSwitch: autoSwitchZh, onboarding: onboardingZh, home: homeZh }, ja: { ...ja, workspaceFiles: workspaceFilesEn, collaboration: collaborationJa, apiAccess: apiAccessJa, apiTasksGuide: apiTasksGuideJa, skillEditor: skillEditorJa, assistant: assistantJa, knowledge: knowledgeJa, autoSwitch: autoSwitchJa, onboarding: onboardingJa, home: homeJa }, en: { ...en, workspaceFiles: workspaceFilesEn, collaboration: collaborationEn, apiAccess: apiAccessEn, apiTasksGuide: apiTasksGuideEn, skillEditor: skillEditorEn, assistant: assistantEn, knowledge: knowledgeEn, autoSwitch: autoSwitchEn, onboarding: onboardingEn, home: homeEn } } })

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
