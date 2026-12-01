# 运行时席位

一台运行时上的 Claude Code、Antigravity、Codex 或 OpenCode 可以登录多个账号（席位），同一时间只用其中一个。某个账号的额度用完时，平台管理员或 AI 委员会成员在管理台把这台机器切到另一个席位，机器上的 AI 员工不用换运行时，接着工作。整个过程不需要登录到运行时机器上。

## 管理入口

「运行时管理」节点列表的操作列里点「席位」（平台管理员和 AI 委员会能看到，团队负责人和普通成员看不到，自己注册的私有运行时也一样）。弹框按 AI 类型分别列出席位：名称、账号、登录状态、额度，以及「登录」「设为当前」「移除」。

- **默认席位**：CLI 原来的位置（`~/.claude` / `~/.codex`，或服务环境给定的 `CLAUDE_CONFIG_DIR` / `CODEX_HOME`）。不能移除。
- **添加席位**：填一个名称（最多 60 字）。节点在 `<数据目录>/seats/<AI 类型>/<席位 id>/` 建配置目录，然后点「登录」。
- **登录**：节点上的 CLI 发起登录，管理台给出授权链接。
  - Claude：在浏览器里用这个席位的账号授权，把页面上显示的认证码贴回管理台，点「完成登录」。这样登录大约一个月后要重新登录。
  - Claude 也可以点「长期令牌登录」：节点执行 `claude setup-token`，授权步骤同上，得到一枚有效 1 年的令牌，存在席位目录的 `coreman-oauth-token.json`（0600），以这个席位运行 CLI 时经 `CLAUDE_CODE_OAUTH_TOKEN` 交给它。代价：令牌只有推理权限，读不到账号邮箱，账号一栏显示为空，额度按席位单独记，不和其它席位合并；到期不能刷新，管理台显示到期日期，到期前重新登录。之后再用普通「登录」会删掉这枚令牌，改回浏览器登录。需要运行时声明 `claude_setup_token_v1`，旧运行时不显示这个按钮。个人助理节点不建议用：长效令牌带进沙箱后被注入的助理读得到（见 `runtime_daemon/README.md`）。
  - Codex：设备码登录。在浏览器里用这个席位的账号登录并输入管理台显示的一次性代码，再点「我已完成」。
  - OpenCode：没有浏览器授权。在 OpenCode 控制台生成 OpenCode Go 的 API Key，贴回管理台，节点写进该席位的 `opencode/auth.json`。见 [OpenCode 运行时](opencode-runtime.md)。
  - Antigravity：节点在一个临时目录里启动 `agy` 并选 Google 登录。在浏览器里用这个席位的账号授权，把页面上显示的授权码贴回管理台，点「完成登录」。授权码只能用一次，也只对这一次登录有效；失败了重新点「登录」。
  - 令牌由 CLI 自己保存在该席位目录里，平台不保存。登录会话 15 分钟有效。
- **设为当前**：只能选已登录的席位。新对话用新席位；切换时正在进行的对话在原席位上跑完。
- **移除**：不能移除当前席位。节点会在该席位上退出登录并删除它的配置目录。

## 共用与不共用的内容

每个席位的凭据与账号状态分开保存。下面这些在席位目录里是指向默认席位的软链，各席位共用，所以换席位后员工的会话还能续上：

| AI | 共用 |
|---|---|
| Claude | `projects/`（会话与记忆）、`plugins/`、`skills/`、`agents/`、`commands/`、`hooks/`、`settings.json`、`CLAUDE.md` |
| Codex | `sessions/`、`archived_sessions/`、`prompts/`、`skills/`、`config.toml`、`AGENTS.md` |
| OpenCode | 会话库（驱动用 `OPENCODE_DB` 指向默认位置）；席位目录经 `OPENCODE_SEAT_HOME` 给出，只在运行 `opencode` 时作为 `XDG_DATA_HOME` |
| Antigravity | 除登录令牌外的全部内容（会话、设置、插件都在 `~/.gemini`，各席位共用） |

不共用的有：CLI 自己的全局状态文件（Claude 的 `.claude.json`，其中包括用户级 MCP 配置），以及 MCP 技能的 OAuth 令牌。已授权的 MCP 技能切到新席位后需要重新授权。

## 额度

额度按账号记（见 [运行时自动切换](runtime-auto-switch.md) 的「额度按账号记」）。弹框里每个席位显示的是它的账号此刻的额度和观测时间：同一个账号在别的节点上刚上报过，这里也跟着变。切换后实例上显示新席位账号的额度；这个账号还没有观测过时显示旧快照，没有就为空，不会再显示旧席位的数字，等下一次对话、每小时的采集，或在弹框里点「刷新额度」（Claude、Codex 席位；Claude 会发一次最小请求、用少量额度）。账号已知用完时显示「已用完，约 X 恢复」。额度提醒和额度表照常按当前席位计算。

切换后节点列表里的账号立刻换成新席位的，不用等下一次心跳。这需要运行时节点升级到包含这项改动的版本；没升级的节点仍要等下一次心跳才更正。

## 实现

- 当前席位写进守护进程的环境变量，之后启动的驱动、健康检查、技能安装和 MCP 授权都继承它。
- 切换时守护进程在新 socket 上起一个继承新席位环境的驱动，接后续请求；旧驱动等它手上的请求结束再停。
- 节点在心跳的 `capabilities.<AI>.seats` 上报各席位的账号与登录状态，并声明 `seat_switch_v1`。
- 接口：`POST /api/admin/runtime-nodes/{节点}/{AI}/seats`，以及 `…/seats/{席位}/login`、`…/login/complete`、`…/activate`、`…/quota-probe`、`DELETE …/seats/{席位}`，给平台管理员和 AI 委员会，并记审计（`runtime.seat_create`、`runtime.seat_login`、`runtime.seat_activate`、`runtime.seat_quota_probe`、`runtime.seat_remove`）。
- 节点声明 `seat_quota_probe_v1` 时能按席位读额度（节点操作 `seat-quota-probe`）；目前只有 Claude、Codex 声明。

需要数据库迁移 `0069`，运行时节点也要升级；未升级的节点在弹框里提示先升级。

## Antigravity 的席位

Antigravity 的 CLI 不能换配置目录，登录令牌是运行时用户主目录下的一个文件（`~/.gemini/antigravity-cli/antigravity-oauth-token`，1.5.19 在没有系统钥匙串的 Linux 上实测）。所以它的席位不靠环境变量区分：当前席位的令牌放在这个默认位置，其它席位的令牌收在 `<数据目录>/seats/antigravity/<席位 id>/` 下的同名路径里，「设为当前」时节点把两个文件对调。员工执行命令时的主目录不变；节点只在查看其它席位的登录状态时，把 `agy` 的 `HOME` 指到席位目录。

- 在 Linux 机器上直接执行 `agy` 登录或退出，改的是当前席位。
- 移除席位只删除节点上的令牌文件，不会到 Google 那边撤销授权；需要撤销时在 Google 账号的「第三方应用」里操作。
- 运行时启动 `agy` 时都带 `AGY_CLI_FORCE_FILE_TOKEN_STORAGE=true`，只认这个令牌文件。macOS 上 CLI 默认把令牌存进钥匙串，在机器上直接执行 `agy` 登录的账号运行时看不到：请在管理台登录，或手动登录时带上这个变量（带上后 macOS 也把令牌存在同一个文件里，1.5.19 实测）。
