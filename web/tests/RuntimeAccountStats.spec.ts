import { mount } from '@vue/test-utils'
import { expect, it } from 'vitest'
import { i18n } from '@/i18n'
import RuntimeAccountStats from '@/components/RuntimeAccountStats.vue'
import type { RuntimeNode } from '@/api/runtimeNodes'

const seat = (id: string, account: string, login: 'ready' | 'required' = 'ready') => ({ id, label: id, account, login, active: false })
const node = (id: string, capabilities: Record<string, unknown>, online = true) => ({ id, name: id, online, capabilities, backends: [] }) as unknown as RuntimeNode

it('counts each account once per provider and estimates the monthly cost', () => {
  const nodes = [
    node('n1', {
      claude: { installed: true, login: 'ready', seats: [seat('s1', 'A@example.com'), seat('s2', 'b@example.com'), seat('s3', '', 'required')] },
      codex: { installed: true, login: 'ready', account: 'gpt@example.com' },
      opencode: { installed: true, login: 'ready', account: 'opencode-go' },
    }),
    node('n2', {
      claude: { installed: true, login: 'ready', seats: [seat('s1', 'a@example.com'), seat('token', '')] },
      antigravity: { installed: false, login: 'ready', account: 'x@example.com' },
      codex: { installed: true, login: 'required' },
    }),
    // 登录失效（推理检查被拒）的当前席位不计入。
    { ...node('n4', { opencode: { installed: true, login: 'ready', account: 'expired@example.com' } }), backends: [{ model_provider: 'opencode', health_status: 'auth_fail' }] } as unknown as RuntimeNode,
    // 离线节点上的账号不计入。
    node('n3', { codex: { installed: true, login: 'ready', account: 'offline@example.com' } }, false),
  ]
  const wrapper = mount(RuntimeAccountStats, { props: { nodes }, global: { plugins: [i18n] } })
  const count = (p: string) => wrapper.get(`[data-test="account-count-${p}"] .count`).text()
  // a@ 在两台节点上只算一次（不分大小写）；读不到账号的席位认不出是哪个号，不计入，只提示。
  expect(count('claude')).toBe('2')
  expect(count('antigravity')).toBe('0')
  expect(count('codex')).toBe('1')
  expect(count('opencode')).toBe('1')
  expect(wrapper.get('[data-test="account-monthly-cost"]').text()).toBe('$610')
  expect(wrapper.find('[data-test="account-unknown"]').exists()).toBe(true)
  expect(wrapper.get('.total').text()).toBe('4 个账号?')
})
