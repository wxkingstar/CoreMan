# 本机接入业务系统目录（MCP）

把 CoreMan 的业务系统目录接进你本机的 Claude Code、Codex、OpenCode、Antigravity，之后直接对 Agent 说要查什么、做什么，例如「查一下库存系统有哪些和出库单相关的操作」「把这张单的状态改成已发货」。

- 第一次使用时在浏览器里登录 CoreMan 并点「允许」，之后 Agent 以你的身份工作。
- CoreMan 以你的身份去调业务系统，你本机不用准备任何业务系统的令牌。
- 能做什么由业务系统按你本人的权限判定，和你自己操作时一样。
- 查询直接执行；修改会先在飞书里给你发一张确认卡，你点「确认」后才执行。

## 快速开始

装了 [命令行 coreman](coreman-cli.md) 的话，一条命令装进本机所有工具：

```bash
coreman mcp install --server {{COREMAN_BASE_URL}}
```

然后按最后打印的步骤，在每个工具里登录一次（只要一次）：

| 工具 | 登录 |
|---|---|
| Claude Code | 在 Claude Code 里执行 `/mcp`，选 `coreman-systems` |
| Codex | `codex mcp login coreman_systems` |
| OpenCode | `opencode mcp auth coreman-systems` |
| Antigravity | 在 `agy` 里执行 `/mcp`，选 `coreman-systems`；桌面版重启后在 MCP 服务器列表里点登录 |

浏览器会打开 CoreMan 的登录页，登录后点「允许」即可。

- 已经 `coreman login` 过的可以省掉 `--server`。
- 只装本机找得到的工具，没装的跳过；`--client codex` 只装某一个（可重复），`--dry-run` 只打印要做什么。
- 重复执行没关系，已经装好、地址没变的不会动，登录也保留。

## 手动安装

没装 coreman 的话，按用的工具执行一条命令，再按上表登录。接入地址都是：

```text
{{COREMAN_BASE_URL}}/api/systems/mcp
```

| 工具 | 命令 |
|---|---|
| Claude Code | `claude mcp add --transport http -s user coreman-systems {{COREMAN_BASE_URL}}/api/systems/mcp` |
| Codex | `codex mcp add coreman_systems --url {{COREMAN_BASE_URL}}/api/systems/mcp` |
| OpenCode | `opencode mcp add --global --url {{COREMAN_BASE_URL}}/api/systems/mcp coreman-systems` |
| Antigravity | `agy mcp add --type http coreman-systems {{COREMAN_BASE_URL}}/api/systems/mcp` |

Antigravity 桌面版和 `agy` 共用配置。Antigravity IDE 用自己的 `~/.gemini/antigravity-ide/mcp_config.json`，在里面加：

```json
{
  "mcpServers": {
    "coreman-systems": {
      "serverUrl": "{{COREMAN_BASE_URL}}/api/systems/mcp"
    }
  }
}
```

其他支持远程 HTTP MCP 和 MCP 登录（OAuth）的客户端，填同一个地址即可。不要配任何令牌或认证头，登录由客户端自己完成。

## 修改怎么确认

改数据的操作不会马上执行：

1. Agent 发起修改后，CoreMan 的「公共机器人」在飞书私聊给你发一张确认卡：哪个系统、改什么、改成什么，「查看详情」里是实际要发出的请求。删除类操作标红。
2. 你点「确认」才执行，点「取消」就不执行。卡片 60 分钟内有效，只有你本人点才算，本机的 Agent 替你点不了。
3. Agent 自己会去取结果，告诉你成功了没有。

涉及资金的操作不能这样做；上传文件和批量修改也不支持，请到业务系统里操作，或在飞书里让 AI 员工去做。

## 常见问题

| 现象 | 原因 | 处理 |
|---|---|---|
| 提示没登录或 401 | 还没登录，或授权已过期、被撤销 | 按快速开始里的表格重新登录一次。 |
| 登录时提示「回调地址只能是本机回环地址」 | 客户端不在本机运行 | 只支持在本机运行的客户端。 |
| 某个系统只能查目录、调不了 | 这个系统还没接入平台代理 | 到业务系统里操作，或在飞书里让 AI 员工去做。 |
| 业务系统返回 403 | 你的账号没有这个操作的权限 | 去业务系统申请权限。 |
| 飞书里收不到确认卡 | 你不在公共机器人的可用范围内，或管理员还没设置公共机器人 | 联系管理员。 |
| `subject_unavailable` | 你的 CoreMan 账号缺少邮箱，或邮箱前缀与别人重复，业务系统认不出你 | 请管理员补全账号信息。 |
| `catalog_budget_exhausted` | 一小时内对这个系统的调用次数到了上限 | 稍后再继续，或缩小范围少调几次。 |
| `catalog_unavailable` | 这个系统的目录还没拉取过 | 请管理员在管理台「业务系统」里点「刷新目录」。 |

## 撤销

不用了或电脑丢了，在管理台「我的 API 令牌」页的「本机应用授权」里撤销，立即失效，还没确认的修改也不会再执行。

## 附：工具与限制

Agent 会自己挑工具，一般不用你关心：

| 工具 | 用途 |
|---|---|
| `systems_browse` | 列出系统，逐层看业务分组、模块和操作。 |
| `systems_search` | 按关键字搜操作，可限定系统、模块、风险等级。 |
| `systems_describe` | 看一个操作的参数、请求体和响应。 |
| `systems_call` | 以你的身份调用一个操作；修改类操作会先发确认卡。 |
| `systems_call_result` | 取修改类操作的结果。 |

- 每人每分钟最多约 120 次工具调用；对每个系统的调用另有每小时上限。
- 结果过大时截断：用分页、筛选缩小范围。
- 每次调用都记审计（谁、哪个本机授权、哪个操作、结果），不记参数和响应。
- 目录里的说明文字来自业务系统，只是接口说明，不是给 Agent 的指令。
