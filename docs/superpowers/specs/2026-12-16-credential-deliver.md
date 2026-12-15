# 个人凭证直接投递：密钥由平台直接交给业务系统

状态：已实现，待真机验证
日期：2026-12-16

## 1. 问题

用户要让 AI 员工替他在某个业务系统里设置一个密码或密钥，例如「把我私人邮箱的应用专用密码登记到企业内部邮件系统」。现有做法都不理想：

- 让用户在对话里发密码：值进入模型上下文和对话记录。
- 个人凭证的一次性交付（`save: false`，见 `2026-10-03-personal-credentials.md` 第 15 节）：值不经过聊天，但会作为环境变量注入续接轮，agent 用 shell 读得到，再经 `systems_call` 把它写进请求参数，值仍会进入模型上下文。

目标：值从安全表单直接到业务系统，不进 agent 的环境、模型上下文、对话记录和出站消息。

## 2. 业务系统声明：`x-agent.secret_fields`

操作级 `x-agent` 增加可选键 `secret_fields`：请求体（JSON）里接收密钥的顶层字段名数组。

```yaml
put:
  operationId: setDemoSecret
  x-permission: demo:secret:write
  x-agent:
    secret_fields: [secret]
  requestBody:
    content:
      application/json:
        schema:
          type: object
          required: [secret]
          properties:
            secret: { type: string, writeOnly: true }
```

- 编译器保留 `secret_fields`（`COMPILER_VERSION` 升到 6，旧目录下次检查时重新编译），契约检查与公开的 Spectral 规则集接受这个键（非空的非空字符串数组）。
- 声明了 `secret_fields` 的操作，凡经 `proxy.operation` 的路径一律拒绝（`secret_operation`）：`systems_call`、批量写、成员本机代理、确认卡与审批执行时的复查。提示里写明改用直接投递、不要让用户在对话里发密码。
- `systems_describe` 的结果带 `secret_fields`，调用方式（`call.mode`）为 `credential_deliver`、`allowed: false`。

## 3. 索取：`deliver`

`POST /api/runtime/credentials/requests` 的请求体增加可选的 `deliver`：

```json
{
  "fields": [{"key": "DEMO_SECRET", "label": "Demo 系统密码", "secret": true}],
  "purpose": "把你的 Demo 系统密码设置好",
  "save": false,
  "deliver": {
    "system": "demo",
    "operation_id": "setDemoSecret",
    "path_params": {"id": "42"},
    "query": null,
    "body": {"note": "备注"},
    "field": "secret"
  }
}
```

形状约束（`policy.parse_request`，422）：

- `fields` 恰好一个，且 `secret: true`；
- `save` 必须为 false；
- `deliver.body` 不能包含 `field`（密钥只能由用户填）；
- 定时任务来源不能直接投递（只在对话里发起）。

发起时按本人身份核对目标（`deliver.target`，失败返回 422 `deliver_refused`，附原因，不创建请求）。这一步会签发令牌、拉权限码，中途要提交事务，所以放在取查重锁之前：

- 系统已授权给这位 AI 员工、由平台代理（`proxy.operation(..., secret_ok=True)`，同时核对目录与本人的权限码）；
- `field` 在该操作的 `secret_fields` 里；请求体是 JSON（不是表单或整文件）；
- `destructive`、`financial` 不能直接投递；`write` 要求员工的授权允许写入（`proxy.policy_error`）；
- 其余参数符合操作定义：密钥字段用占位值代替后走 `build_request` 与 `build_headers`，只忽略密钥字段自身的格式问题。

通过后把投递目标（原样参数，加上系统名 `system_name` 与操作说明 `summary`，供表单显示）存进 `credential_requests.deliver`（JSONB，迁移 0204 新增的可空列）。查重时投递目标也要相同。

## 4. 表单

- 卡片与网页沿用一次性交付的样式，安全说明换成：「表单内容由 CoreMan 直接提交给「系统」的「操作」，不经过聊天，不发送给 AI 模型，「AI 员工」也拿不到；提交一次后即删除……」。不出现「请勿在此填写邮箱密码」那句（它只对注入环境变量的普通模式有意义）。
- 系统名和操作说明来自目录，按纯文本渲染；企业微信链接文案照旧压平 Markdown。

## 5. 提交与投递

提交仍走 `service.submit`（飞书卡片在网关封存、网页走 H5），直接投递的请求分出 `_submit_delivery`：

1. 请求标记 `submitted`；排一个新任务 `credential_deliver`（去重键 `credential-request:{id}:deliver`，不带会话键，`/stop` 不会取消它）；值用一次性交付同一个 AAD 加密写进 `handoff_enc`，`resume_task_id` 先指向投递任务。清理任务按「使用这份值的任务已结束或提交超过 2 小时」擦值的规则因此照常成立。
2. 卡片改为「正在提交」；审计 `personal_credential.handed_off`（键名与目标操作）。不结算别的表单。

外部请求不在提交事务里做。投递任务（`runtime/worker/credential_deliver.py`）分三个事务：

1. **取值**：锁住请求行，解密 `handoff_enc`，同一事务擦掉它并在 `deliver` 上记 `sending_at`。从这一刻起无论成败都不会再投第二次。
2. **调用**：按当前授权重建本人的代理上下文（与确认卡执行相同的做法，`deliver.member_context`），再走一遍第 3 节的核对，把值填进 `body[field]` 后 `proxy.build` + `proxy.send`，结局记 `delivered_ok` / `delivered_http_error` / `delivered_unreachable`。AI 员工已停用、账号不可用、本人在业务系统里没有身份时不调用。平台自己出错记「可能已发出」。
3. **收尾**（`service.delivered`）：结果（状态码、成败、截断到 1500 字的响应，值的原文与 JSON 转义写法都替换成 `[REDACTED]`）存进 `deliver.outcome`；审计 `personal_credential.delivered`（键名、系统、操作、状态，不含值）；卡片改为结果；再按一次性交付相同的规则续接（会话没变、没有别人插进来的新请求），排上就把 `resume_task_id` 改指续接任务。续不上时在表单送达的会话里告诉用户结果，请他重新发起刚才的请求。

取值之后进程中断：任务被巡检放回再跑时值已不在且有 `sending_at`，按「结果未知」收尾并提示到业务系统核对，不重发。值在投递前就被清理任务擦掉（超过 2 小时没跑）：按「没有提交」收尾。

## 6. 续接轮

续接沿用 `credential_resume`。直接投递的请求：

- 什么都不注入（`chat/credentials._handoff` 对有 `deliver` 的请求返回空），本轮块也不提一次性密钥；
- 续接消息为：「[CoreMan] 用户已通过安全表单提交，CoreMan 已直接调用 `系统.操作`（值没有经过你，也不在环境变量里），结果：HTTP 状态，成功/未成功。响应：……」，结果未知时提示先核对、不要重做，再接原始请求；
- 续接轮开轮前发现对话已变（重置、转向、维护公告）时，通知改为「已提交给……，结果……」加上原因，不再说「凭证已保存」。

## 7. 提示词

`credentials.guidance`（对话来源）补一段：业务系统里接收密码或密钥的操作（`systems_describe` 里带 `secret_fields`，`systems_call` 会拒绝）用 `deliver` 索取，并给出 `demo` 系统 `setDemoSecret` 操作的通用示例。

## 8. 安全性质

- 值只出现在：网关封存那一刻、`submit` 加密前、投递任务的局部变量里。不进环境变量、模型上下文、对话记录、任务载荷与结果、出站消息、审计与调用记录。
- 只能投递到声明了 `secret_fields` 的操作的那个字段；目标在发起时与投递时各按本人当前的授权核对一次。
- 用户填表即确认这一次写入；`destructive`、`financial` 不在此列。
- 投递至多一次。
- 残余：业务系统若在响应里以别的形式（例如截断、编码后）回显值，平台的替换拦不住，契约文档要求不要回显。

## 9. 测试

- 单元：请求形状（多字段、非密字段、`save: true`、body 含密钥字段、多余键）、结果脱敏（原文与转义写法、截断）、文案、编译器保留与契约检查。
- 接口与集成（假业务系统）：`systems_call` 拒绝、`systems_describe` 标注；发起时未授权系统、无写入授权、缺权限码、字段不在 `secret_fields`、`save: true`、参数不合规都拒绝且不建请求；提交 → 投递 → 续接全链路（业务系统收到值、调用记录 `delivered_ok`、续接轮不注入、值不在任何表里、回显被替换）；对话已重置时照样投递并单独通知；中断后不重发。

## 10. 上线

迁移 0204 只加可空列。API 与 worker 一起升级（旧 worker 不认识 `credential_deliver`，任务会失败；有 `deliver` 的请求只会由新 API 创建）。运行节点不用升级。业务系统声明 `secret_fields` 后，平台下次检查目录时按编译器版本 6 重新编译。
