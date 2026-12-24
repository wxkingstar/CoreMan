import { call, http } from './client'
import type {
  ModelProviderIn,
  ModelProviderOut,
  ModelProviderPatch,
  ProviderBindingIn,
  ProviderBindingOut,
  ProviderBindingPatch,
  ProviderTestIn,
  ProviderTestOut,
  RelayOut,
} from './types'

const providerBase = '/api/admin/model-providers'
const relayBase = '/api/admin/relay-servers'

/** 外部模型供应商管理（仅 ai_committee / platform_admin）。 */
export const modelProviders = {
  list: () => call<ModelProviderOut[]>(http.get(providerBase)),
  get: (id: string) => call<ModelProviderOut>(http.get(`${providerBase}/${id}`)),
  create: (body: ModelProviderIn) => call<ModelProviderOut>(http.post(providerBase, body)),
  /** 乐观锁：`version` 随 PATCH 一起提交，旧版本会得到 409 (40901)。 */
  update: (id: string, body: ModelProviderPatch) =>
    call<ModelProviderOut>(http.patch(`${providerBase}/${id}`, body)),
  remove: (id: string) => call<null>(http.delete(`${providerBase}/${id}`)),
  /** 用最小请求探测供应商连通性；网络错误也按 `ok: false` 返回（不走 HTTP 错误）。 */
  test: (id: string, body: ProviderTestIn = {}) =>
    call<ProviderTestOut>(http.post(`${providerBase}/${id}/test`, body, { timeout: 30000 })),
}

/** 运行时实例与外部供应商的绑定（仅 ai_committee / platform_admin）。 */
export const providerBindings = {
  list: (relayId: string) =>
    call<ProviderBindingOut[]>(http.get(`${relayBase}/${relayId}/provider-bindings`)),
  create: (relayId: string, body: ProviderBindingIn) =>
    call<ProviderBindingOut>(http.post(`${relayBase}/${relayId}/provider-bindings`, body)),
  update: (relayId: string, bindingId: string, body: ProviderBindingPatch) =>
    call<ProviderBindingOut>(
      http.patch(`${relayBase}/${relayId}/provider-bindings/${bindingId}`, body),
    ),
  remove: (relayId: string, bindingId: string) =>
    call<null>(http.delete(`${relayBase}/${relayId}/provider-bindings/${bindingId}`)),
  /** 关闭后该实例不再暴露节点本地订阅模型，用于锁定纯外部 API 节点。 */
  setSubscriptionModels: (relayId: string, allowSubscriptionModels: boolean) =>
    call<RelayOut>(
      http.put(`${relayBase}/${relayId}/subscription-models`, {
        allow_subscription_models: allowSubscriptionModels,
      }),
    ),
}
