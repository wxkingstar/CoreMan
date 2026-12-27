# 业务系统 OpenAPI 接入规范（v1）

想让 CoreMan 机器人发现并调用自己 API 的业务系统，按本规范提供一份 OpenAPI 描述即可。CoreMan 只认这一份契约，不为单个系统写适配器。平台侧如何使用这份描述，见 CoreMan 仓库的 `docs/business-system-catalog.md`。

业务系统始终是唯一的权限执行方。CoreMan 只用描述里的权限字段决定"给机器人展示哪些操作"，不替代系统自己的鉴权。

## 1. 描述文件与获取接口

- 格式：OpenAPI 3.0.x 或 3.1.x，JSON 或 YAML，覆盖机器人可以调用的全部 HTTP 操作。
- 地址：填在管理台「业务系统 → OpenAPI 地址」，必须与系统地址同源，使用 HTTPS。
- 认证：接受与业务 API 相同的令牌（按系统配置的令牌签发方，Bearer 或 Cookie），只要求已认证，不要求具体权限。建议不要对匿名访问开放；有意公开的描述也能读取。
- 内容：对所有调用者返回同一份，不按调用者裁剪。CoreMan 跨用户缓存这份内容，权限过滤由平台完成（见第 5、7 节）。
- 缓存：返回 `ETag`，支持 `If-None-Match` 并返回 304。
- 限制：正文不超过 10 MiB；只允许文件内引用（`#/components/...`），不支持外部 `$ref`；CoreMan 不跟随重定向。

## 2. 每个操作的必填项

| 字段 | 要求 |
|---|---|
| `operationId` | 在本系统内唯一且长期稳定，匹配 `^[A-Za-z][A-Za-z0-9_]{0,99}$`。语义不兼容的变更使用新的 id |
| `tags[0]` | 所属模块。必须在顶层 `tags` 中定义并写 `description`。CoreMan 只按第一个 tag 分组 |
| `summary` | 不超过 80 字，说清这个操作做什么、关键边界是什么。不要写"获取数据""列表接口"这类空话；需求编号、内部决策代号、实现说明放进 `description`，不要写进摘要 |
| `x-permission` | 调用所需权限，见第 5 节 |
| 参数与请求体 | 有类型，每个字段有 `description`，必填字段写进 `required` |
| 2xx 响应 | JSON 响应有明确的 schema，不能留空（`schema: {}`），也不要只写 `type: object` 加 `additionalProperties: true` |

推荐填写：

- `description`：什么场景用、统计口径、单位、时区、分页方式、与相近操作的区别。
- `example` / `examples`：至少给出典型请求体。

## 3. 模块（顶层 tags）与业务分组

- 每个 tag 写 `name` 和 `description`（不超过 200 字）。机器人先看到的是模块列表，说明要能让它判断"要找的操作在不在这里"。
- 每个模块建议不超过 60 个可见操作，超过就拆分。
- 同一系统内命名风格保持一致。`name` 是稳定标识，机器人和调用方按它引用模块，改名等同于删掉旧模块。

以下字段可选，填了能让机器人更快、更准地找到操作：

```yaml
tags:
  - name: Ops Carriers               # 稳定标识，不改
    x-displayName: 承运商管理         # 面向机器人的展示名，不超过 60 字
    description: 承运商主数据维护：新增、修改、停用承运商及其服务线路
    x-agent:
      aliases: [承运商, carrier]      # 别名：中英文叫法、业务俗称；最多 10 个，每个不超过 40 字
      limits: 停用后的恢复只能在网页端操作   # 本模块机器人做不了的事，不超过 200 字
x-tagGroups:                         # 业务分组，Redoc 通行扩展
  - name: 物流
    description: 承运商、发货、运费    # 可选，不超过 200 字
    tags: [Carriers, Ops Carriers, Shipments]
```

- `x-displayName`：模块标识是英文、缩写或历史命名时，给一个说清职责的名字。名字相近的模块要靠展示名和 `description` 区分职责，例如"承运商选项（只读下拉）"与"承运商管理"。
- `aliases`：机器人搜索时，整句与别名相同的模块排在前面；别名里的词也参与匹配。只写真实使用的叫法，不要堆砌关键词。
- `limits`：系统具备、但不向机器人开放的能力（例如退款执行仅网页端可用），写在这里，机器人浏览和查看该模块操作时都会看到。被限制的操作本身仍须按第 4 节标记 `hidden` 或对应的 `risk`，`limits` 只是说明，不是开关。
- `x-tagGroups`：模块较多（建议超过 20 个）时声明。机器人浏览系统时先看到分组和各组模块数，再按需展开。一个模块只出现在一个分组；没有列入任何分组的模块归入"其他"。分组按系统真实的业务划分，不必套用固定类目。

## 4. 操作级扩展 `x-agent`

```yaml
x-agent:
  risk: read            # read | write | destructive | financial
  hidden: false         # true 时不出现在目录中
  hint: 金额单位为分；按创建时间倒序返回   # 可选，不超过 500 字
  extra_permissions: [stock:cost:read]       # 可选，见第 5 节
  aliases: [作废单据, void]                  # 可选，最多 10 个，每个不超过 40 字
  secret_fields: [secret]                    # 可选，接收密码或密钥的请求体顶层字段
  approval: system                           # 可选，这个写操作由业务系统自己审批
```

- `risk` 以这里的声明为准，平台不按 HTTP 方法推断。缺省时 GET、HEAD 视为 `read`，其他方法视为 `write`。用 POST 传查询条件的只读操作必须写 `risk: read`。
  - `write`：可以撤回或修改的写操作，例如创建草稿、更新资料。
  - `destructive`：不可撤销，例如作废、删除、过账、冲销。
  - `financial`：涉及资金流动，例如退款、打款。平台默认不向机器人开放。
- `hidden: true`：登录与回调、只允许人工会话的操作、内部维护接口。**系统在服务端要求人工会话的操作，必须标记为 hidden。**
- `hint`：调用时容易出错的地方。全系统通用的约定写在根级 `guide`（第 6 节），不要每个操作重复。
- `aliases`：这个操作的其他叫法。搜索词与 `operationId` 或某个别名完全相同时，该操作排第一。
- `secret_fields`：请求体（JSON）里接收密码、密钥、授权码的顶层字段，例如「设置某账号的应用专用密码」。声明后这个操作不能经 `systems_call` 用模型给的参数调用；平台只在用户通过 CoreMan 的个人凭证安全表单填写后，以用户本人身份把值直接填进这个字段提交（直接投递），值不经过对话、不进 AI 的运行环境。这类字段在 schema 里建议同时标 `writeOnly: true`，响应里不要回显它（平台会把回显的值替换掉，但不应依赖）。`destructive`、`financial` 的操作不能直接投递。
- `approval: system`：经机器人提交的请求不当场执行，业务系统自己找人审批（例如提交到审批系统），返回 `202`，批准后由业务系统执行。这是声明，还要管理员给这个系统打开「系统自带审批」才生效；生效后平台不再为该操作发确认卡，请求直接以用户本人身份发给业务系统，避免同一次修改审批两遍。没打开时照常发确认卡。只对 `risk: write` 生效，`destructive`、`financial` 和批量提交一律仍要确认。声明了就必须做到：服务端按令牌里的 `act` 识别机器人发起的请求，任何情况下都不能不经审批直接执行；`202` 的响应里给出变更单号和查询进度的操作，同一请求重复提交不要重复建单。
- 只在网页端可用的能力：服务端要求人工会话的，按上面的规则标 `hidden`；仍向机器人开放但需要人确认的，如实标 `destructive` 或 `financial`。不要只在 `guide` 或模块说明里写"仅网页端可用"而让操作照常出现在目录中，平台判断能否调用只看 `hidden` 与 `risk`。

## 5. 权限 `x-permission`

- 字符串：调用所需的权限码。字符串数组：需要同时具备的全部权限码。`none`：只要登录即可。
- 多个权限码具备任意一个即可调用时，另加 `x-permission-any`：权限码数组，持有其中一个就能调用；此时 `x-permission` 写其中一个权限码（单个字符串，不能是数组或 `none`）。例如 `x-permission: stock:doc:read` 加 `x-permission-any: [stock:doc:read, stock:report:read]`。数组为空、含非字符串或 `none`、不包含 `x-permission` 的码时，整个声明被忽略，只按 `x-permission` 判断。服务端必须确实接受列出的每一个权限码。
- 权限码必须与第 6 节权限查询接口返回的权限码处于同一命名空间。
- 匹配规则：持有 `*` 匹配全部；持有以 `:*` 结尾的码（如 `stock:doc:*`）匹配所有以 `stock:doc:` 开头的码；其余精确匹配。
- 条件权限（例如某个参数取某值时需要额外权限）和字段级脱敏，写进 `description`，并在 `x-agent.extra_permissions` 中列出。展示过滤只看 `x-permission` 和 `x-permission-any`。
- 系统应有测试保证 `x-permission` 与代码实际检查的权限一致，避免描述与实现脱节。

## 6. 根级扩展 `x-agent`

```yaml
x-agent:
  guide: |
    所有时间参数为 UTC ISO 8601；金额字段为整数分。
    响应统一包裹为 {"code":0,"data":...}；错误时 code 非 0，message 为原因。
    列表接口用 page、page_size 分页，page_size 最大 100。
  permissions:
    operationId: getMe
    pointer: /data/permissions
```

- `guide`：全系统通用的约定，不超过 2000 字，例如时区、金额单位、响应包裹格式、错误格式、分页方式。机器人浏览这个系统时先读到它；超过 600 字时只显示开头，全文按需获取，所以最重要的约定写在最前面。具体操作的限制不要只写在这里，写进该操作的 `description`、`hint` 和 `risk`。
- `permissions`：指向一个返回"当前调用者权限码"的操作（GET、无必填参数、`x-permission: none`）。`pointer` 是 [RFC 6901](https://www.rfc-editor.org/rfc/rfc6901) JSON Pointer，指向一个字符串数组。未声明时平台不做权限过滤，所有未隐藏的操作都会出现在目录中。

## 7. 取值很多的参数 `x-agent-options`

品牌、类目、供应商这类可选值成百上千的参数，不要把全部取值内联成 `enum`（单个 `enum` 不超过 50 个值）。改为在参数或 schema 属性上声明一个查询可选值的只读操作：

```yaml
- name: brand
  in: query
  schema: { type: string }
  description: 品牌编码
  x-agent-options: listBrandOptions
```

机器人需要取值时调用 `listBrandOptions`。被引用的操作应支持关键字过滤和分页。

## 8. 错误

- 权限不足返回 403，并在正文中给出所需权限码；能提供权限申请地址更好，机器人会据此提示用户申请。
- 错误正文格式写进根级 `guide`。

## 9. 最小示例

```yaml
openapi: 3.0.3
info: { title: 库存, version: "1.0" }
x-agent:
  guide: 时间为 UTC ISO 8601；金额为整数分。
  permissions: { operationId: getMe, pointer: /data/permissions }
tags:
  - name: documents
    description: 出入库单据：创建草稿、确认、作废、查询
paths:
  /api/stock/me:
    get:
      operationId: getMe
      tags: [documents]
      summary: 当前调用者身份与权限码
      x-permission: none
      responses:
        "200":
          description: OK
          content:
            application/json:
              schema:
                type: object
                properties:
                  data:
                    type: object
                    properties:
                      permissions: { type: array, items: { type: string } }
  /api/stock/documents/{id}/cancel:
    post:
      operationId: cancelDocument
      tags: [documents]
      summary: 作废一张已确认的单据并回滚库存
      description: 只能作废状态为 confirmed 的单据；作废后不可恢复。
      x-permission: stock:doc:confirm
      x-agent: { risk: destructive }
      parameters:
        - { name: id, in: path, required: true, schema: { type: string }, description: 单据 ID }
      requestBody:
        required: true
        content:
          application/json:
            schema:
              type: object
              required: [reason]
              properties:
                reason: { type: string, description: 作废原因，写入审计日志 }
      responses:
        "200":
          description: OK
          content:
            application/json:
              schema:
                type: object
                properties:
                  data:
                    type: object
                    properties:
                      id: { type: string }
                      status: { type: string, enum: [cancelled] }
```

## 10. 自检

用 [Spectral](https://github.com/stoplightio/spectral) 和 CoreMan 提供的规则集检查描述文件，建议放进系统自己的 CI：

```bash
npx @stoplight/spectral-cli lint api/openapi.yaml --ruleset business-system-contract.spectral.yaml
```

规则集发布在 `{{COREMAN_BASE_URL}}/integration/business-system-contract.spectral.yaml`，也可以在 CoreMan 管理台「业务系统」编辑页下载。规则集只覆盖能静态检查的部分；`x-permission` 与代码实现是否一致，需要系统自己的测试保证。
