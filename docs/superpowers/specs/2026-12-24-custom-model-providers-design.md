# 自定义外部模型供应商与 Runtime 实例绑定设计

- **日期**：2026-12-24
- **分支**：`feat/custom-model-providers`
- **状态**：开发前设计评审（Draft）

---

## 1. 背景与设计目标

当前 CoreMan 的 Runtime 节点仅通过各 CLI 的本地席位（`CLAUDE_CONFIG_DIR` / `CODEX_HOME` / OpenCode `auth.json`）使用官方订阅账号或固定套餐模型，存在以下局限：

1. 无法在不修改节点本地配置文件的情况下接入企业自建网关（如 new-api / LiteLLM）或第三方模型 API（DeepSeek / GLM / Kimi / Qwen 等）。
2. 节点本地配置文件在免审批模式下可被 AI CLI 进程读取或改写，直接将外部 API 地址和密钥落盘到节点存在被提示词注入篡改或窃取的风险。
3. 现有 `model_catalog` 面向全局开放，缺乏「按需将外部付费供应商绑定到指定 Runtime 实例」的精细控制。

### 核心目标

- **双轨共存**：保留现有 Runtime 本地订阅席位绑定机制不变，同时支持在平台侧集中配置「外部模型供应商」（地址、密钥、协议、模型列表），并显式绑定到指定 Runtime 节点下的指定 Agent 实例（`RelayServer`）。
- **聚焦三大主力 Agent**：完整支持 `claude`（Claude Code）、`codex`（Codex CLI）、`opencode`（OpenCode CLI）；`antigravity`（`agy`）明确不支持自定义外部模型。
- **平台权威、节点零落盘**：外部供应商配置与密钥仅存平台加密库，按轮随请求下发，Go 驱动通过本机 `127.0.0.1` 透明反代注入真实密钥，不修改节点本地配置文件，CLI 子进程不接触真实 API Key。
- **权限严格受控、默认不开放**：仅平台管理员可管理外部供应商与实例绑定；新供应商默认不对任何 Runtime 开放，且不参与订阅限流的自动切换兜底。
- **用量解耦**：外部 API 的额度控制、计费与限流交由外部网关/供应商后台处理，CoreMan 不重复建设外部 API 用量计费系统。

---

## 2. 关键问题解答

### Q1：每条消息都是由 Go 驱动现拉 CLI 子进程吗？如何做到按轮使用自定义模型？

是的。当前 CoreMan 处理单轮对话的链路为：

```text
飞书/企微消息
  -> CoreMan 服务端 (coreman/core/relay/client.py) 拼装 POST /v1/chat/completions
  -> 节点守护进程 (runtime_daemon/daemon.py) 经反向通道转发给本机对应 Go 驱动
  -> Go 驱动 (relay-claude / relay-codex / relay-opencode) 临时拼装启动参数与 env，拉起 CLI 子进程
  -> 流式 SSE 返回结果，本轮结束后 CLI 子进程退出
```

Go 驱动是**被动、无状态的执行器**，不是由 Go 主动去拉取平台配置。服务端在发起 `/v1/chat/completions` 时判断当前 `bot.model` 是否属于绑定的外部模型：
- **订阅模型**：请求体与现状完全一致，Go 驱动照常使用节点本地激活席位。
- **外部模型**：服务端校验该模型已显式绑定到当前 `RelayServer`，解密 `api_key`，在请求体中附加 `provider_config`；Go 驱动据此覆盖本轮 CLI 的端点与模型参数。

### Q2：每次启动新子进程，会话亲和性（Session ID）和 Prompt Cache 能保证吗？

能保证，因为 CoreMan 原本就不是常驻子进程模型，亲和性依赖**节点绑定 + 本地持久化会话 + 串行锁**：

| 维度 | 保障机制 | 外部模型改造注意点 |
|---|---|---|
| 节点与并发亲和 | AI 员工固定绑定 `RelayServer`，Go 驱动按 `session_id` 加锁（`proc.AcquireSession`） | 保持不变 |
| Claude Code 会话续接 | 会话落盘于 `CLAUDE_CONFIG_DIR/projects/`，每轮 `--resume <session_id>` | **不可更换 `CLAUDE_CONFIG_DIR`**，仅覆盖 `ANTHROPIC_BASE_URL` / `ANTHROPIC_AUTH_TOKEN` 并剥离 `CLAUDE_CODE_OAUTH_TOKEN` |
| Codex 会话续接 | `codex_thread.txt` 记录 `session_id -> thread_id`，每轮 `codex exec resume <thread_id>` | **不可更换 `CODEX_HOME`**，仅用 `-c model_provider=...` 覆盖本轮端点 |
| OpenCode 会话续接 | 会话存于 `opencode.db`，每轮 `opencode run --session <id>` | **不可更换 `OPENCODE_DB`**，仅在 `OPENCODE_CONFIG_CONTENT` 注入 `provider` 段 |
| 上游 Prompt Cache | 依赖请求体前缀一致性与缓存头，与客户端是否同一进程无关 | Go 本地反代必须原样透传请求体及缓存/会话相关 Header |

### Q3：机器人被提示词注入后，会不会改掉配置或偷走外部 API Key？

- **平台侧配置改不了**：机器人没有 CoreMan 管理 API 权限（`SECURITY.md` 明确 `coreman` 系统保留，发言者令牌不可调管理接口）；每轮模型与 `provider_config` 由服务端下发，覆盖节点本地任何修改。
- **本地配置文件改了也没用**：外部供应商配置不写回 `~/.claude`、`~/.codex/config.toml`、`opencode.json`，CLI 改了本地文件也不会影响下一轮的 `provider_config`。
- **防窃取真实 Key（进阶隔离）**：Go 驱动在进程内起一个仅监听 `127.0.0.1` 的轻量反向代理，传给 CLI 子进程的是 `http://127.0.0.1:<port>` 和本轮随机占位 token；真 Key 仅保存在 Go 驱动内存中，转发上游时替换鉴权 Header。即使免审批模式下模型执行 `env` 或读磁盘文件，也拿不到真实 API Key。

### Q4：权限怎么控制？如何防止乱用导致消耗突增？

1. **配置权限**：外部供应商的增删改、以及将其绑定到 Runtime 实例，均**仅限 `platform_admin`（与 `ai_committee`）**，写全量审计日志，密钥只写不回显。
2. **默认不继承**：外部模型**不进入** `RelayServer` 原有的 `supported_models_mode = "inherit"` 自动继承集，必须由管理员显式绑定到具体实例后才对该实例可见。
3. **实例级锁定**：绑定时管理员可精确勾选该实例放行哪些外部模型，且可关闭该实例的订阅模型暴露，实现「某台 Runtime 锁死只跑指定 1 个外部模型」，机器人管理员无法切换到其它模型。
4. **限流自动切换隔离**：订阅实例触发限流自动切换时，**默认禁止切到绑定了外部付费 API 的实例**，也不会自动将订阅模型改写为外部模型，防止订阅限流把流量意外灌进按量付费网关。

---

## 3. 典型使用场景

1. **场景 A：纯外部 API 节点（无需登官方订阅）**
   - 节点只安装了 `claude` 或 `opencode` CLI，未登录任何官方订阅账号。
   - 管理员在平台建好 `newapi-prod`（Anthropic 协议）或 `deepseek-api`（OpenAI 协议），绑定到该节点的对应实例并勾选 `deepseek-v3`。
   - 该实例状态变为可用（仅暴露绑定的外部模型），挂在该节点上的 AI 员工直接选用 `opencode/deepseek-api/deepseek-v3` 对话。
2. **场景 B：订阅 + 外部模型同节点双轨共存**
   - 节点已登录 Claude Pro/Max 或 Codex 订阅席位，同时管理员把一个外部供应商绑定到同一实例。
   - 员工 A 继续用官方订阅模型 `claude-opus-5-6`，员工 B 选用外部模型 `claude/my-gw/claude-sonnet-4-6`，互不干扰、无需切席位。
3. **场景 C：单模型锁定节点（防误用）**
   - 某团队专用 Runtime 节点，管理员关闭该实例的订阅模型继承，仅绑定外部供应商的 1 个低成本模型。
   - 该节点上所有 AI 员工只能使用这 1 个模型，机器人管理员编辑 Bot 时无法切换到昂贵模型。
4. **场景 D：紧急止血 / 轮换 Key**
   - 外部供应商 Key 泄露或异常时，管理员在平台一键「停用供应商」或「更新 API Key」或「解除实例绑定」，下一轮请求立即生效，无需登录任何 Runtime 节点。

---

## 4. 整体架构设计

### 4.1 数据模型

新增两张核心表，**不复用/不污染**会被心跳覆写的 `relay_servers.supported_models` 列：

#### 1) `model_providers`（外部模型供应商）

| 字段 | 类型 | 说明 |
|---|---|---|
| `id` | `UUID` PK | 供应商 ID |
| `slug` | `Text` UNIQUE | 唯一标识（`^[a-z0-9][a-z0-9_-]{0,49}$`），如 `newapi-prod`、`deepseek` |
| `display_name` | `Text` | 展示名称 |
| `endpoints` | `JSONB` | 该供应商支持的协议与对应地址映射（至少填一项），key 仅限 `anthropic` / `openai_responses` / `openai_chat`，value 为 `http(s)://` URL，例如 `{"anthropic": "https://api.example.com/anthropic", "openai_chat": "https://api.example.com/v1"}` |
| `api_key_enc` | `Text` | AES-256-GCM 密文（`Cipher.encrypt(..., "model_providers.api_key_enc")`） |
| `extra_headers_enc` | `Text` nullable | 可选自定义请求头 JSON 密文（如需额外鉴权头） |
| `models` | `JSONB` | 该供应商下管理员登记的模型列表（`[{id, display_name, supports_xhigh, supports_max}]`） |
| `is_active` | `Boolean` | 总开关，关闭后所有绑定实例立即停用该供应商 |
| `version` | `Integer` | 乐观锁 |
| `created_at` / `updated_at` | `Timestamp` | 时间戳 |

#### 2) `relay_provider_bindings`（Runtime 实例 ↔ 外部供应商绑定）

| 字段 | 类型 | 说明 |
|---|---|---|
| `id` | `UUID` PK | 绑定 ID |
| `relay_server_id` | `UUID` FK → `relay_servers.id` | 目标 Runtime 下的具体 Agent 实例（`claude` / `codex` / `opencode`） |
| `provider_id` | `UUID` FK → `model_providers.id` | 绑定的外部供应商 |
| `protocol` | `Text` CHECK | 本实例使用该供应商的哪一种协议（`anthropic` / `openai_responses` / `openai_chat`），必须存在于 `provider.endpoints` 中且与实例 Agent 兼容 |
| `allowed_models` | `ARRAY(Text)` | 该实例放行的模型 ID 白名单（须为 `provider.models` 的子集，非空） |
| `is_active` | `Boolean` | 绑定启停开关 |
| `created_at` / `updated_at` | `Timestamp` | 时间戳 |
| 唯一约束 | `(relay_server_id, provider_id)` | 同一实例对同一供应商仅一条绑定 |

#### 3) `relay_servers` 补充字段（可选，一期建议加上）

- `allow_subscription_models: Boolean`（默认 `true`）：设为 `false` 时，该实例仅暴露绑定的外部模型，不暴露节点本地订阅模型（用于场景 C 锁定）。

#### 协议兼容性约束（绑定时后端强制校验）

同一供应商（例如自建 new-api、DeepSeek、GLM 等）只需配置**一份密钥和模型列表**，按实际能力填写支持的协议及对应地址；绑定到不同 Agent 实例时自动匹配对应协议与地址：

| Agent 实例 (`relay_servers.model_provider`) | 允许选用的协议（须已在 `provider.endpoints` 中配置地址） | 默认自动选择顺序 |
|---|---|---|
| `claude` | `anthropic` | `anthropic` |
| `codex` | `openai_responses`、`openai_chat` | `openai_responses` → `openai_chat` |
| `opencode` | `anthropic`、`openai_responses`、`openai_chat` | `openai_chat` → `openai_responses` → `anthropic`（绑定时管理员可切换） |
| `antigravity` | **禁止绑定（返回 422）** | — |

---

### 4.2 模型命名与解析规则

保持现有前缀路由（`coreman/core/relay/models.py:backend_of`）不变：

- 订阅模型：沿用现有格式，如 `claude-opus-5-6`、`codex/gpt-6.2-sol`、`opencode/opencode-go/kimi-k3`。
- 外部绑定模型：统一使用 `<backend>/ext/<provider_slug>/<model_id>`（加 `ext/` 命名空间避免与原生模型名或 `opencode-go/` 冲突）：
  - Claude：`claude/ext/my-gw/claude-sonnet-4-6`（`backend_of` 走 `claude`）
  - Codex：`codex/ext/newapi/gpt-5.4`（`backend_of` 走 `codex`）
  - OpenCode：`opencode/ext/deepseek/deepseek-v3`（`backend_of` 走 `opencode`）

`effective_models(relay, catalog, bindings)` 计算逻辑：
1. 若 `relay.allow_subscription_models` 为 `true` 且节点对应 CLI 已登录订阅（`cap.login != "required"`），纳入原生订阅可用模型。
2. 合并该 `relay` 下所有 `binding.is_active && provider.is_active` 对应的 `<backend>/ext/<slug>/<model_id>`。
3. 当 `bot.model` 以 `<backend>/ext/` 开头时，服务端按 `(relay_id, slug, model_id)` 查绑定表并校验有效性；无效或已停用直接拒绝本轮请求（不降级到订阅账号）。

---

### 4.3 平台 → 节点下发协议与 Go 驱动实现

#### 1) 能力协商（防旧节点静默回退）
- 节点心跳 `capabilities.<backend>` 新增 `custom_provider_v1: true`。
- 平台在「给实例绑定外部供应商」或「下发带 `provider_config` 的请求」前，强校验目标节点对应后端已声明 `custom_provider_v1: true`；旧节点直接拒绝并提示升级 Runtime，**绝不静默丢弃 `provider_config` 打到订阅账号上**。

#### 2) 请求体扩展（`POST /v1/chat/completions`）

```json
{
  "model": "claude/ext/my-gw/claude-sonnet-4-6",
  "provider_config": {
    "slug": "my-gw",
    "protocol": "anthropic",
    "base_url": "https://gateway.example.com",
    "api_key": "sk-...",
    "model_id": "claude-sonnet-4-6",
    "extra_headers": {}
  }
}
```
> 注意：`provider_config` 中的 `api_key` 与 `extra_headers` 在 `openai.LogRequestBody` 及所有 Go/Python 日志中必须脱敏。

#### 3) Go 驱动公共组件：`pkg/extproxy`（本机 `127.0.0.1` 透明反代）
- 三个 Go 驱动复用同一个 `pkg/extproxy` 包。
- 收到带 `provider_config` 的请求时，分配一个绑定本轮的随机 `nonce`（占位 token），将 `nonce -> {base_url, api_key, protocol, extra_headers}` 注册到驱动进程内监听 `127.0.0.1:0` 的 HTTP 反代路由表；本轮结束 `defer` 注销。
- 反代收到 CLI 发来的请求后：
  - 校验占位 `nonce`（不匹配返回 401）；
  - 替换为真实上游 `base_url` 与鉴权头（Anthropic 替换 `x-api-key` / `Authorization`，OpenAI 替换 `Authorization: Bearer ...`，附加 `extra_headers`）；
  - **原样透传**请求体、流式 SSE 响应以及 Prompt Cache / 会话相关 Header；
  - 继承节点统一的出站代理与 `trust.pem` 私有 CA 信任链。

#### 4) 三个 Go 驱动的 CLI 注入方式

- **`relay-claude`**（`runtime_daemon/drivers/cmd/relay-claude/`）：
  - 保留 `CLAUDE_CONFIG_DIR`（保证 `--resume` 续会话）；
  - 从子进程环境中剥离 `CLAUDE_CODE_OAUTH_TOKEN`；
  - 注入 `ANTHROPIC_BASE_URL=http://127.0.0.1:<port>/p/<turn_id>`、`ANTHROPIC_AUTH_TOKEN=<nonce>`（以及按实测需要处理 `ANTHROPIC_API_KEY`）；
  - `--model <provider_config.model_id>`。
- **`relay-codex`**（`runtime_daemon/drivers/cmd/relay-codex/`）：
  - 保留 `CODEX_HOME`（保证 `codex exec resume` 续线程）；
  - 命令行追加：
    - `-c model_provider="coreman_ext"`
    - `-c model_providers.coreman_ext.name="coreman_ext"`
    - `-c model_providers.coreman_ext.base_url="http://127.0.0.1:<port>/p/<turn_id>"`
    - `-c model_providers.coreman_ext.env_key="COREMAN_EXT_API_KEY"`
    - `-c model_providers.coreman_ext.wire_api="responses"`（或 `"chat"`，随 `protocol` 定）
  - 子进程环境注入 `COREMAN_EXT_API_KEY=<nonce>`；
  - `--model <provider_config.model_id>`。
- **`relay-opencode`**（`runtime_daemon/drivers/cmd/relay-opencode/`）：
  - 保留 `OPENCODE_DB`（保证 `--session` 续会话）；
  - 在本轮 `OPENCODE_CONFIG_CONTENT` 的 `turnConfig` 中新增 `provider` 字段，定义 `coreman_ext` 供应商（`npm` 对应 `@ai-sdk/anthropic` 或 `@ai-sdk/openai-compatible`，`options.baseURL` 指向 `http://127.0.0.1:<port>/p/<turn_id>`，`options.apiKey` 写 `{env:COREMAN_EXT_API_KEY}`，并在 `models` 中声明 `model_id`）；
  - 子进程环境注入 `COREMAN_EXT_API_KEY=<nonce>`；
  - `--model coreman_ext/<provider_config.model_id>`。

---

## 5. 开发前风险排查清单（代码级审计结论）

在核对当前仓库代码后，确认以下 **8 个关键坑点** 必须在开发设计中显式处理：

| # | 风险点 | 代码位置 | 影响 | 处理方案 |
|---|---|---|---|---|
| 1 | **心跳无条件覆写 `supported_models` 与 `supported_models_mode`** | `coreman/api/routers/runtime_protocol.py:604-640` | 若把外部模型存在 `relay_servers.supported_models`，下次心跳会被清空 | 独立建 `relay_provider_bindings` 表，心跳不碰绑定表；`effective_models` 统一合并计算 |
| 2 | **未登录订阅号时被标为 `auth_fail` / `login_required`** | `runtime_protocol.py:631`、`coreman/core/bots/relay_policy.py:78`、`web/src/views/RuntimeNodesView.vue:283` | 纯外部 API 节点（不登官方账号）会被平台和前端当成「AI 未登录」禁止选用 | 当 `cap.installed == True` 且该实例存在有效外部供应商绑定时，实例对外部模型可用，不标 `login_required` / `auth_fail`（仅屏蔽订阅模型） |
| 3 | **节点本地周期健康检查 / 额度探测** | `runtime_daemon/daemon.py:1024` | 节点无订阅登录时，本地周期探测发默认模型会失败并上报 `auth_fail` | 无订阅登录时跳过本地订阅探测；外部模型健康以真实对话结果 + 平台侧「测试连通性」为准 |
| 4 | **旧版 Runtime 节点忽略 `provider_config`** | `runtime_daemon/drivers/pkg/openai/types.go` | 旧节点收到带 `provider_config` 的请求会悄悄忽略并扣官方订阅额度 | 心跳新增 `custom_provider_v1` 能力位；未声明的旧节点禁止绑定外部供应商、禁止派发外部模型请求 |
| 5 | **限流自动切换 / Rebalance 误切到外部付费实例** | `coreman/core/bots/auto_switch.py:341`、`coreman/core/bots/rebalance.py` | 订阅限流时若自动切到外部 API 实例，会导致意外账单暴涨 | 订阅模型自动切换候选过滤显式排除外部模型，且禁止把订阅模型自动改写成 `ext/` 模型 |
| 6 | **个人助理沙箱（bubblewrap）网络白名单** | `runtime_daemon/README.md` 沙箱章节 | 助理沙箱网络只放行固定官方域名与平台地址，私有/自定义域名会被拦截 | 一期明确 `assistant_only` 节点禁止绑定外部供应商（后端返回 422），后续按需再扩展沙箱放行 |
| 7 | **Claude Code 本地 OAuth 登录态与自定义 Key 优先级** | `runtime_daemon/drivers/cmd/relay-claude/process.go` | 若节点同时存在 `~/.claude` OAuth 登录态和 `ANTHROPIC_BASE_URL` + `ANTHROPIC_AUTH_TOKEN`，需确认 CLI 不会优先走本地 OAuth | 动手前先在目标版本 Claude Code CLI 上做最小实测验证（验证 `CLAUDE_CODE_OAUTH_TOKEN` 剥离 + `ANTHROPIC_BASE_URL` + `ANTHROPIC_AUTH_TOKEN` / `ANTHROPIC_API_KEY` 在 `--resume` 下的真实行为） |
| 8 | **会话中途跨协议/跨供应商切换失败** | `relay-codex`、`relay-claude` | 同一个进行中的会话从官方订阅硬切到第三方网关时，可能因加密 reasoning / thinking signature 不兼容报错 | 属于预期边界：提示用户新开会话，或触发已有 `resume_fallback` 兜底；同时日志中严禁打印 `api_key` 明文 |

---

## 6. 分阶段开发计划（开发前准备）

### Phase 0：CLI 行为实测验证（编码前必做）
- 在本机实测目标版本的 3 个 CLI 在「已有订阅登录态 + 保留历史会话目录」前提下，按轮切到 `127.0.0.1` 代理端点的实际行为：
  1. `claude --resume <sid> --model <m>` + `ANTHROPIC_BASE_URL` + `ANTHROPIC_AUTH_TOKEN`
  2. `codex exec resume <tid> -c model_provider=... --model <m>`（分别测 `responses` 与 `chat`）
  3. `opencode run --session <sid> --model coreman_ext/<m>` + `OPENCODE_CONFIG_CONTENT`

### Phase 1：数据层与管理 API（CoreMan 服务端）
- Alembic 迁移：新建 `model_providers`、`relay_provider_bindings`，`relay_servers` 新增 `allow_subscription_models`。
- 加密封装：使用现有 `Cipher`（独立 AAD `model_providers.api_key_enc` / `model_providers.extra_headers_enc`）。
- 管理员 CRUD API（`/api/admin/model-providers`）+ 实例绑定 API（`/api/admin/relay-servers/{id}/provider-bindings`）+ 连通性测试接口 + 审计日志。
- 改造 `effective_models`、`relay_default_model`、`relay_policy`、`runtime_protocol` 心跳、`auto_switch` 隔离校验、`RelayClient.to_body()` 下发 `provider_config`。

### Phase 2：Go 驱动与守护进程（Runtime Daemon）
- 新增 `runtime_daemon/drivers/pkg/extproxy`（`127.0.0.1` 单轮透明反代 + 请求日志脱敏）。
- 扩展 `pkg/openai/types.go` 的 `ChatCompletionRequest`（增加 `ProviderConfig`）。
- 分别接入 `relay-opencode` → `relay-codex` → `relay-claude`，并在心跳中上报 `custom_provider_v1: true`。
- 补充 Go 单元测试与模拟上游集成测试（验证不落盘、Key 不进 CLI env、会话续接、Prompt Cache 头透传）。

### Phase 3：管理台前端与回归测试
- 管理台新增「外部模型供应商」管理页（仅管理员可见）。
- 「运行时管理」节点实例展开页支持绑定外部供应商、勾选放行模型、开关「保留订阅模型」。
- 覆盖端到端回归：纯外部 API 节点、订阅+外部共存节点、停用/改 Key 即时生效、旧节点拦截、自动切换不跨界。
