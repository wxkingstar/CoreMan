// 已检查过首次引导的用户 id：每次登录只查一次；退出登录（auth store 的 logout）时清掉，
// 换人或重新登录后会再查。单独成文件，免得 auth store 引入整个路由。
let checked: string | null = null

export function onboardingCheckedFor(userId: string) { return checked === userId }
export function markOnboardingChecked(userId: string) { checked = userId }
export function resetOnboardingCheck() { checked = null }
