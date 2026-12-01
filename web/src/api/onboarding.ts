import { call, http } from './client'

export interface OnboardingProvider { installed: boolean; login: 'ready' | 'required' | 'unknown' }
export interface OnboardingNode { id: string; name: string; online: boolean; providers: Record<string, OnboardingProvider> }
export interface OnboardingBot { id: string; name: string; platform: 'feishu' | 'wecom'; connection_state: string; heartbeat_at: string | null }
export interface OnboardingDelivery { state: 'delivered' | 'sending' | 'failed'; error: string | null }
export interface OnboardingLastTurn { status: string; error_code: string | null; error_message: string | null; request_at: string | null; delivery?: OnboardingDelivery | null }
export interface OnboardingStatus {
  completed_at: string | null
  public_base_url: string
  deployment: 'standard' | 'quickstart'
  steps: {
    runtime: { done: boolean; nodes: OnboardingNode[] }
    bot: { done: boolean; bot: OnboardingBot | null }
    first_message: { done: boolean; last: OnboardingLastTurn | null }
  }
}

const base = '/api/admin/onboarding'
export const onboarding = {
  status: () => call<OnboardingStatus>(http.get(base)),
  complete: () => call<{ completed_at: string }>(http.post(`${base}/complete`)),
}
