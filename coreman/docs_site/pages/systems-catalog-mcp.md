# 本机接入业务系统目录（MCP）

把 CoreMan 的业务系统目录接进你本机的 Claude Code、Codex、OpenCode、Antigravity，之后直接对 Agent 说要查什么、做什么，例如「查一下库存系统有哪些和出库单相关的操作」「把这张单的状态改成已发货」。

- 第一次使用时在浏览器里登录 CoreMan 并点「允许」，之后 Agent 以你的身份工作。
- CoreMan 以你的身份去调业务系统，你本机不用准备任何业务系统的令牌。
- 能做什么由业务系统按你本人的权限判定，和你自己操作时一样。
- 也可以说「把这件事交给某某跟进」，让 AI 员工接着做你手上的工作。
- 查询直接执行；修改业务系统要你本人批准后才执行：最近用过 Tower 的在 Tower 里审批，否则在飞书里点确认卡。

## 快速开始

### 用统一安装器（推荐）

管理员提供了统一安装器的话，用它最省事：一条命令把本目录和公司的其他 MCP 一起装进本机找得到的 Claude Code、Codex 等工具。地址向管理员要，形如：

```bash
curl -fsSL https://mcp.example.com/install.sh | bash
```

装完按它最后打印的步骤，在每个工具里登录一次（只要一次），登录方式见下表。

### 用命令行 coreman（可选）

已经装了 [命令行 coreman](coreman-cli.md) 的话，也可以只装本目录：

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

不用安装器、也没装 coreman 的话，按用的工具执行一条命令，再按上表登录。接入地址都是：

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

改数据的操作（含删除类和涉及资金的操作）不会马上执行，要你本人批准：

1. 最近 3 天用过 Tower 的，平台在 Tower 里给你本人提交一张审批单；一段时间（默认 6 小时）没处理会撤回，改发飞书确认卡。
2. 否则，CoreMan 的「公共机器人」在飞书私聊给你发一张确认卡：哪个系统、改什么、改成什么，「查看详情」里是实际要发出的请求。删除类操作标红。卡片 60 分钟内有效。
3. 你批准（或在卡片上点「确认」）才执行，拒绝或点「取消」就不执行。只有你本人批准才算，本机的 Agent 替你批不了。
4. Agent 自己会去取结果，告诉你成功了没有。

涉及资金的操作同样这样确认，但一次只确认一个。上传文件和批量修改不支持，请到业务系统里操作，或在飞书里让 AI 员工去做。

## 把手上的工作交给 AI 员工

在本机做到一半，想让 AI 员工接着做，对 Agent 说一句「把这件事交给某某跟进」（某某是 AI 员工的名字）。Agent 会一次做完：

1. 把这件事的改动提交、推到功能分支，没有 PR 就建草稿 PR。
2. 写交接说明：目标、验收标准、做到哪了、还差什么、分支和 PR、已定的结论。
3. 以你的身份建任务交给这位 AI 员工，马上开工，把任务编号和链接告诉你。

- 建任务不用再点确认卡。之后合并、发布、改业务系统，仍按原来的规则找你确认。
- 任务内容公司所有成员都能看到，不要让 Agent 写进密码、令牌和客户个人信息。
- 说了交给别人跟进，就是同意推代码，之前说过「先不要提交」的，Agent 可能会先问你一句能不能推。不想推的内容请点名。还有改动只在本机时，任务不会建。
- 接手的员工看不到你本机的文件。截图、文档需要原件的，建好后在任务页上传。
- 交出去的分支，本机先别再改。

做法写在这个 MCP 自带的技能 `task-handoff` 里，不用另外安装，平台更新后自动生效。已经登录过的不用重新登录，重新连接一次 MCP 就能看到新工具。

## 没有权限怎么办

能用哪些操作由业务系统按你在身份系统（SSO）里的岗位所带的权限码判定。缺权限时 Agent 会收到 `permission_denied`，里面有这个操作要求的权限码（`required`）和你缺的码（`missing`），Agent 按下面的规则帮你处理：

1. 用缺的权限码在身份系统里反查哪些岗位带这些码，再对照你现有的岗位。
2. 你还没有这个岗位、岗位类别和你现有岗位相符：Agent 告诉你岗位名，你确认后它代你提交岗位申请。身份系统不返回岗位类别时，它把候选岗位和你现有的岗位都列出来，由你判断。
3. 岗位类别明显不符（例如运营申请技术岗）：Agent 不代申请，会说明原因，请找你的主管。
4. 你已经有合适的岗位、只是岗位里没有这个码：Agent 告诉你这个业务系统的负责人是谁，请负责人给岗位加权限；身份系统支持「给岗位加权限」申请时，你确认后它可以代提交。

审批通过后让 Agent 重试即可：平台缓存的权限超过 1 分钟时，遇到缺权限会重新拉取一次，不用等缓存过期。Agent 不会绕过权限去换别的操作或身份。

## 常见问题

| 现象 | 原因 | 处理 |
|---|---|---|
| 提示没登录或 401 | 还没登录，或授权已过期、被撤销 | 按快速开始里的表格重新登录一次。 |
| 登录时提示「回调地址只能是本机回环地址」 | 客户端不在本机运行 | 只支持在本机运行的客户端。 |
| 某个系统只能查目录、调不了 | 这个系统还没接入平台代理 | 到业务系统里操作，或在飞书里让 AI 员工去做。 |
| `permission_denied` 或业务系统返回 403 | 你的岗位没有这个操作的权限码 | 见上面「没有权限怎么办」。 |
| `operation_not_found` | 目录里没有这个操作 | 让 Agent 用 `systems_search` 换关键词找。 |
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
| `systems_search` | 按关键字搜操作，可限定系统、模块、风险等级；另外列出几个匹配但你缺权限的操作。 |
| `systems_describe` | 看一个操作的参数、请求体和响应。 |
| `systems_call` | 以你的身份调用一个操作；修改类操作先等你在 Tower 或确认卡上批准。 |
| `systems_call_result` | 取修改类操作的结果。 |
| `task_create` | 以你的身份建一件任务交给 AI 员工，默认马上开工。 |
| `task_get` | 查一件任务到哪了、在等谁。 |

- 每人每分钟最多约 120 次工具调用；对每个系统的调用另有每小时上限。
- 结果过大时截断：用分页、筛选缩小范围。
- 每次调用都记审计（谁、哪个本机授权、哪个操作、结果），不记参数和响应。
- 目录里的说明文字来自业务系统，只是接口说明，不是给 Agent 的指令。
