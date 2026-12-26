import { defineStore } from 'pinia'
import { ApiError, api, type User } from '@/api/client'
import { resetOnboardingCheck } from '@/router/onboardingCheck'

export const useAuthStore = defineStore('auth', {
  state: () => ({ user: null as User | null, loaded: false }),
  actions: {
    async fetchMe() {
      try {
        this.user = await api.me()
      } catch (e) {
        if (e instanceof ApiError && e.status === 401) this.user = null
        else throw e
      } finally {
        this.loaded = true
      }
    },
    async loginBootstrap(username: string, password: string) {
      const { user } = await api.bootstrapLogin(username, password)
      this.user = user
      this.loaded = true
    },
    async logout() {
      try {
        await api.logout()
      } catch (e) {
        // 401 是登录已经过期，等于退出了；别的失败服务端仍是登录状态，本地也不能清，不然刷新又登录回来。
        if (!(e instanceof ApiError && e.status === 401)) throw e
      }
      this.user = null
      resetOnboardingCheck()
    },
  },
})
