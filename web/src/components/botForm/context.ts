import { inject, type ComputedRef, type InjectionKey, type Ref } from 'vue'
import type { BotIn, BotOut, EffortLevel, RelayOut, TeamOut } from '@/api/types'

/** BotForm 与其分区子组件共享的表单状态和联动逻辑；状态只在 BotForm 里维护一份。 */
export interface BotFormContext {
  mode: 'create' | 'edit'
  botId?: string
  /** 编辑时载入的机器人（表单在 BotForm 挂载后才填入，子组件初始化时要看原值用这个）。 */
  savedBot?: BotOut
  form: BotIn
  fieldErrors: Record<string, string>
  isManager: ComputedRef<boolean>
  teamList: Ref<TeamOut[]>
  relayList: Ref<RelayOut[]>
  runtimeGroups: ComputedRef<{ id: string; name: string }[]>
  selectedRuntime: ComputedRef<string | null>
  runtimeBackends: ComputedRef<RelayOut[]>
  modelOptions: ComputedRef<string[]>
  /** 当前模型支持的思考档位（xhigh / max 看模型目录）。 */
  supportedEfforts: ComputedRef<EffortLevel[]>
  sensitiveVisible: ComputedRef<boolean>
  credKeys: ComputedRef<readonly string[]>
  /** 新建飞书员工时改为手动填写已有应用凭证（默认扫码创建）；企微开启扫码时同理。 */
  manualCredentials: Ref<boolean>
  /** 平台设置允许扫码创建企业微信机器人。 */
  wecomQrEnabled: Ref<boolean>
  /** 部署配了群聊旁听的判断服务（编辑已有机器人时由后端告知）。 */
  observeReady: ComputedRef<boolean>
  onBotKeyInput: () => void
  /** 新建时按名称自动生成标识（用户手改过标识就不再联动）。 */
  onNameInput: () => void
  onPlatformChange: () => void
  onEnvChange: (values: Record<string, string>) => void
  onEnvInvalid: (message: string) => void
  selectRuntime: (id: string | null) => Promise<void>
  selectRelay: (id: string | null, keepModel?: boolean) => Promise<void>
}

export const botFormKey: InjectionKey<BotFormContext> = Symbol('botForm')

export function useBotFormContext(): BotFormContext {
  const context = inject(botFormKey)
  if (!context) throw new Error('BotForm sections must be rendered inside BotForm')
  return context
}
