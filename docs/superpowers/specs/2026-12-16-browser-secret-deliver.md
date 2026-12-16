# 浏览器取到的密钥直接投递

状态：已实现，待真机验证（依赖浏览器桥接服务的取密接口）
日期：2026-12-16

## 1. 问题

有些密钥只在网页上生成或显示：邮箱的应用授权码、第三方平台的 API Key、验证器种子。AI 员工可以在用户本人的浏览器里操作到这一步，但要把值交给业务系统，现有做法都要经过模型：读页面文字或截图会把值带进上下文；让用户再复制进安全表单（`2026-12-16-credential-deliver.md`）又多了一步人工搬运。

目标：agent 在用户本人的浏览器里取到的值，不经过模型，由平台在用户每次确认后直接交给业务系统声明了 `secret_fields` 的操作。

用户决策：

- 每次都要本人在确认卡上点一下；不做自动确认。
- 去向只有「投递给业务系统的操作」，不支持存成个人凭证。

## 2. 链路

```
agent ─ 浏览器脚本里 secret.capture ─▶ 浏览器桥接服务（值加密暂存约 10 分钟，一次性）
agent ◀─ 只拿到票据 bsec_…（标签、来源页面、长度）
agent ─ POST /api/runtime/credentials/requests  source={"browser_secret": "bsec_…"} + deliver ─▶ CoreMan
CoreMan ─ GET 元数据（本人令牌 + 服务密钥）─▶ 桥接服务；核对目标；私聊发确认卡（无输入框）
本人点「确认提交」─▶ credential_deliver 任务：再核对目标 → POST …/redeem（兑换即删）→ 投递 → 续接
本人点「取消」/ 过期 / 核对不通过 ─▶ DELETE（作废票据）
```

## 3. 桥接服务的取密接口（约定）

挂在提供浏览器的那个 MCP 系统（`token_delivery = mcp`）上，平台在服务端调用：

| 方法 | 路径 | 成功的 `data` |
|---|---|---|
| `GET` | `{base}/internal/browser/v1/secrets/{id}` | 元数据 |
| `POST` | `{base}/internal/browser/v1/secrets/{id}/redeem` | 元数据 + `value`（兑换即删） |
| `DELETE` | `{base}/internal/browser/v1/secrets/{id}` | `{"id", "deleted": true}` |

- 请求头：`Authorization: Bearer <本人令牌>`（与每轮挂载这个 MCP 系统用的同一套签发，subject 是本人，平台在服务端现签，不下发给 agent）和 `X-Redeem-Key: <服务密钥>`。agent 每轮拿到的令牌与平台签的相同，挡住 agent 自己兑换的是服务密钥：它只在平台服务端，不进运行节点、环境变量、技能与提示词。
- 元数据：`id`、`owner`、`agent`、`device`、`session_id`、`origin`（协议 + 主机 + 路径）、`label`、`length`、`possibly_exposed`、`created_at`、`expires_at`。
- 状态：401 重签一次令牌再试；503（票据未消耗）稍等重试一次；404 / 500 按票据已作废处理（不存在、过期、已兑换、不是本人或解不开），让 agent 重新取；403 是平台配置问题（服务密钥不对、令牌没有使用权限），不重试。
- 客户端（`coreman/core/personal_credentials/browser_secret.py`）不走环境代理、不跟随跳转；值和服务密钥不进日志、异常文本与说明。

## 4. 配置

`systems` 新增两列（迁移 `0205`，可空，只加列）：

- `browser_secrets_url`：取密接口的服务端地址（HTTP(S)，不带凭证、查询串和片段；一般是集群内地址，和公开的 `mcp_url` 不同）。
- `browser_secrets_key_enc`：服务密钥，用平台密钥加密（AAD `systems.browser_secrets_key_enc:<系统标识>`）。

只有 MCP 系统能填。管理接口 `browser_secrets_key` 只写不读：不传沿用、传空串清除，响应只给 `browser_secrets_key_set`，审计只记「设置」或「清除」。命令行：`coreman systems set <系统> --secrets-url <地址> --secrets-key <文件或 ->`（`-` 从标准输入读，终端里不回显；文件内容为空则清除）。

用哪个系统：授权给这位 AI 员工、已启用、地址和密钥都配好的 MCP 系统（多个时按排序取第一个），系统标识记进请求行，后续查看、兑换、作废都用它。没有配好时拒绝发起：整个平台没配就说「管理员要配置」，配了但这位 AI 员工没被授权就说「请管理员授权」。

## 5. 发起

`POST /api/runtime/credentials/requests`：

```json
{
  "source": {"browser_secret": "bsec_…"},
  "purpose": "把邮箱授权码设置到 Demo 系统",
  "deliver": {"system": "demo", "operation_id": "setDemoSecret", "path_params": {"id": "42"}, "field": "secret"}
}
```

- 形状（`policy.parse_browser_request`）：`source` 与 `fields`、`save` 互斥；`deliver` 必填；票据编号形如 `bsec_` 加 8–128 个字母数字或 `_-`；`deliver.body` 不能含 `field`。
- 只在对话来源、本人在场的轮次（定时任务、个人助理无人在场的轮次都拒绝）。
- 目标核对与直接投递完全相同（`_deliver_target`：系统授权与平台代理、本人权限码、`field` 在 `secret_fields`、其余参数合规且不含密钥字段名、写入授权、发起那一轮的写限制，记下操作定义摘要与服务器地址）。
- 查看票据元数据：主人必须是当前对话的本人（令牌 subject）。404 等都按失效拒绝，提示重新取。
- 确认卡只发私聊：本人没有私聊送达记录就拒绝（`unreachable`）；群里发起时群里只说「已私信你一张确认卡」。
- 请求行：`fields` 是一个占位字段（`BROWSER_SECRET`，标签取票据标签），`save` 为 false，`deliver` 里多一个 `source`（票据编号、主人、agent、设备、会话、来源页面、标签、长度、`possibly_exposed`、到期时间、系统标识）。请求随票据一起过期（取票据到期与 1 小时中较早的）。同一张票据已有未处理的确认卡时复用它。
- 返回给 agent 的说明：已发确认卡，用户确认后自动续接；取消或超时票据作废。

## 6. 确认卡

飞书 Card 2.0，没有输入框，两个按钮「确认提交」「取消」（回调值 `{"task_id": "credential@<请求>", "decision": "confirm" | "decline"}`）。内容：

- 用途；密钥「标签」（注明标签由 AI 员工填写）、长度、读取自哪个页面（只说明从哪读到的，不说明它属于谁、该用在哪）、取密的 agent、浏览器会话与设备；
- 将提交给「系统」的「操作」与其余参数（与直接投递同一段文字）；
- 只在 `possibly_exposed` 为真时提醒「可能已被 AI 员工读到过，担心就取消、重新生成」；不在任何情况下说「安全」；
- 说明：点确认后平台以你的身份取出并直接提交，不经过聊天、不发给模型、AI 员工也拿不到，只提交一次、不保存；有效期（分钟数与到期时间）。

企业微信发网页链接，网页（`GET /api/me/credential-requests/{id}` 的 `browser_secret`）显示同样的说明和两个按钮，`POST …/confirm`、`POST …/cancel`。`submit` 拒绝这类请求（没有表单可交）。

点击路由：飞书网关在封存表单值之外把 `decision`（只认这两个值）带进卡片回调；`credential_cards` 见到 `decision` 就交给 `service.confirm` / `service.decline`，照常核对点击人是发起人本人、卡片是平台发到这个会话的。

## 7. 确认、兑换与投递

`service.confirm`：核对本人、未处理、未过期；请求标记 `submitted`，排 `credential_deliver` 任务（与直接投递同一个去重键），审计 `personal_credential.confirmed`（票据编号与目标，不含值），卡片改为「正在提交」。

投递任务（`runtime/worker/credential_deliver.py`）对浏览器来源的请求：

1. 锁住请求行，记 `redeeming_at`（被放回再跑时不再兑换）。
2. 按当前授权重建本人的代理上下文，`deliver.check` 再核对目标（操作定义与地址须与确认时相同）；不通过就不兑换。
3. 以本人身份兑换票据；值少于 6 个字符不投递（替换不可靠）。兑换成功后记 `sending_at` 并提交，然后 `deliver.run`，后面与直接投递完全相同：响应里值的各种写法先替换，失败只留错误码与信息，结果只记一次，续接或单独告诉用户，失联由巡检收尾。
4. 没走到投递（核对不通过、兑换失败、中途断在兑换之前）时，收尾排一个作废任务。

错误给人看的说明（`cards.NOT_SENT`）：`browser_secret_gone`（已失效，请让 AI 员工重新取）、`browser_secret_config`（平台配置有误，请联系管理员）、`browser_secret_unavailable`（暂时不可用）、`browser_secret_short`（太短，不像密钥）。续接消息对失效与暂时不可用加一句「重新用 secret.capture 取一次，再用新的票据发起」，配置错误不加。

## 8. 取消、过期与作废

本人取消（`service.decline`，审计 `personal_credential.declined`）、请求过期（`expire_due`）、飞书表单被取消，都经 `_close` 排一个 `credential_deliver` 任务，载荷带 `discard`（去重键 `credential-request:<id>:discard`）。任务尽力调用 `DELETE`：已经不在（404）也算作废成功；失败只记异常类型，票据到期也会自己失效。

## 9. 安全性质

- 值只出现在：桥接服务、投递任务兑换后的局部变量、发往业务系统的请求里。不进模型、环境变量、请求行、任务载荷与结果、出站消息、审计、调用记录与日志。
- 服务密钥只在平台服务端（加密存库、只写不读）；agent 拿着同样的本人令牌也兑换不了。
- 每次都要本人点确认；票据主人必须是当前对话的本人；确认卡只发私聊。
- 投递前按当前授权再核对一次，操作定义与地址须与本人确认时相同；兑换至多一次，投递至多一次。
- 残余：`possibly_exposed` 是桥接服务的尽力判断，看不出截图里的暴露；标签是 agent 写的文字；页面上恶意或被注入的脚本不在防范范围内。确认卡按这个口径措辞，不说「安全」。

## 10. 测试

- 单元：请求形状（与 `fields`/`save` 混用、缺 `deliver`、票据编号形状、多余键、body 含密钥字段）；确认卡没有输入框、按钮与回调值、标签来源说明、只在 `possibly_exposed` 时提醒、不说「安全」；企业微信文案压平 agent 文字；续接消息何时提示重新取；网关只带过 `confirm` / `decline`。
- 接口与集成（假业务系统 + 假桥接服务，`tests/fakes/browser_bridge.py`）：发起只查看不兑换、带服务密钥与本人令牌、请求随票据过期、同一票据复用；票据主人不是本人、票据失效、403、503 两次、未配置、未授权、没有私聊、形状不对都拒绝且不建请求；401 重签与 503 重试各一次；网页确认 → 兑换 → 投递（值被替换、不在任何表里、续接说明来源）；`submit` 拒绝；兑换时票据已失效不投递并提示重新取；兑换 403 说配置错误、收尾作废票据；核对不通过不兑换并作废；取消、过期作废票据；只有本人能确认；飞书卡片按钮确认与取消。
- 管理：取密地址与密钥的校验、只写不读、不传沿用与清除、审计不含密钥；命令行 `--secrets-url`、`--secrets-key`。
- 网页：没有输入框、显示说明与参数、确认与取消、只在可能暴露时提醒。

## 11. 上线

迁移 `0205` 只加可空列。API 与 worker 一起升级（旧 worker 不认识浏览器来源的投递）。运行节点不用升级。上线后管理员在提供浏览器的 MCP 系统上配置取密接口地址与服务密钥（与桥接服务配置的服务密钥一致），并把这个系统授权给要用的 AI 员工。
