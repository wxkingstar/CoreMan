# OpenCode 运行时

运行时除了 Claude Code 和 Codex，也能用 [OpenCode](https://opencode.ai) CLI 跑 AI 员工。OpenCode 背后可以接多家模型；CoreMan 默认按 OpenCode Go 套餐（`opencode-go` 服务商）配置模型目录，例如 Kimi K3、GLM-5.3、DeepSeek V4 Pro、Qwen3.8 Max。

## 准备节点

1. 在运行时用户环境里安装 OpenCode CLI（`opencode` 在服务的 `PATH` 里）。推荐 2.x（2.4.0 实测过）；1.19 起的 1.x 仍可用。驱动与节点守护进程按 `opencode --version` 识别大版本（缓存 5 分钟），先升运行时、后升 CLI 也不会中断：1.x 升到 2.x 用 `opencode upgrade --major`，会把旧会话、`auth.json` 里的凭据迁进 2.x 的数据库，员工的会话照常续上。
2. 升级运行时到包含 `runtime-opencode` 驱动的版本。节点发现 CLI 后，心跳会让平台为这台机器补建一个 OpenCode 实例（relay），不用重新安装。
3. 登录：在「运行时管理」→「席位」的 OpenCode 一栏点「登录」，在 OpenCode 控制台订阅 OpenCode Go、生成 API Key，贴回管理台。Key 由节点写进该席位的 `auth.json`（权限 600），平台不保存。也可以在机器上自己执行 `opencode auth login`，结果一样（2.x 下这样登录的凭据不归哪个席位管，换席位不会换掉它）。

节点列表里 OpenCode 单独一列，显示安装、登录状态与已登录的服务商。

**额度**：节点每小时用席位的 API Key 问一次 OpenCode Go 的用量接口（`GET https://opencode.ai/inference/go/v1/usage`，不消耗模型额度，与 CLI 版本无关），5 小时（`rolling`）与每周（`weekly`，周一 00:00 UTC 重置）两个窗口记进额度列；管理台点名读某个席位时也走这个接口。月额度（`monthly`）暂不显示。Key 无效（401）或没有 Go 订阅（403）时额度显示读取失败。

## 模型

模型名写作 `opencode/<服务商>/<模型>`，例如 `opencode/opencode-go/kimi-k3`；驱动调 CLI 前去掉开头的 `opencode/`。迁移 `0072` 预置了几种 OpenCode Go 模型并把 Kimi K3 设为默认；节点登录后，驱动用 `opencode models` 列出已登录套餐的模型（OpenCode Go 的 `opencode-go/` 与 Google AI 套餐的 `google-ai-plan/`），随心跳进模型目录。节点只登录了 Google AI 套餐时，这个实例不提供 Go 模型，健康检查和换到这里的员工改用它上报的模型里目录排最前的一个；想换成别的，调模型目录的排序。思考档位：1.x 经 `--variant`，模型不认的档位被忽略；2.x 写成 `--model 服务商/模型#档位`，模型没有这个档位时 OpenCode 直接报错，驱动改用模型的默认档位重跑这一轮。

## 驱动做了什么

`runtime_daemon/drivers/cmd/relay-opencode` 与 relay-codex 同形，每一轮跑一次 `opencode run --format json`（2.x 加 `--standalone --auto`：起一个私有服务，不连、也不拉起节点上常驻的 OpenCode 服务；权限策略没禁止的直接放行，不会停下来等人确认。会话的一轮改由驱动起同样的私有服务，`run` 用 `--server` 连它，这样中途插话能送进去，见 [IM reply lifecycle](../im-reply-lifecycle.md)）：

- **工作目录**：2.x 按环境变量 `PWD` 而不是进程的当前目录认项目目录（实测），驱动启动 `opencode` 时两者一起设。

- **续聊**：CoreMan 会话绑定一个 OpenCode 会话（`<会话>/opencode_session.txt`），后续轮次只发最新一条消息并带 `--session`。绑定的会话不在了就用平台的续接文本开新会话（1.x 跑的时候报 `Session not found`；2.x 遇到不存在的 ID 会悄悄用这个 ID 新建空会话，所以续聊和分叉前驱动先查数据库 `session_v2` 表确认会话还在）：带了续接文本时直接接着做，不再提示；没有续接文本时才在回复前说明会话记录已不存在。
- **平台规则**：系统提示每轮写成 `<会话>/coreman_rules.md`，经配置层的 `instructions` 交给 OpenCode，续聊时也用当前规则。
- **配置层**：MCP 服务与权限经 `OPENCODE_CONFIG_CONTENT` 给这一轮，不改节点上的 OpenCode 配置。2.x 仍认这套写法（实测 `{env:变量}` 请求头、本地 MCP 的环境变量、权限规则都照常生效），另加 `automations: false` 关掉 2.x 自带的自动化：开着时模型能自己排一个过后在节点上执行的 shell 任务，员工的定时任务一律走 CoreMan。协作、本人飞书 / 企微工具、业务系统目录、业务系统 MCP 的令牌写成 `{env:变量}`，只在子进程环境里；没有凭据的服务显式关闭。工作目录 `.mcp.json` 里的 MCP 技能挂成 `skill_<名字>`，与 Codex 同名。
- **权限**：默认放开（`permission: "allow"`，与 Codex 的免审批一致）；`read-only` 禁止编辑与 shell，`workspace-write` 禁止工作目录之外。
- **附件与图片**：附件放在工作目录的 `.relay_uploads/` 下用 `--file` 传入；正文里链接的本地图片 `![说明](路径)` 随流回传给飞书。
- **过程与用量**：工具调用显示为工具进度，推理显示为思考过程；每步的 token 相加作为本轮用量（含缓存读写）。
- **出错**：2.x 输出 `error` 事件（`{"type":…,"message":…}`）并退出，驱动照常回报。1.x 模型调用失败时只写日志、既不输出事件也不退出（实测），驱动读 `--print-logs` 的错误日志，20 秒内没有新进展就结束这一轮并回报原因；`usage limit reached` 一类的额度告示会触发「切到空闲实例」。

## 席位与换运行时

- 席位目录经 `OPENCODE_SEAT_HOME` 交给驱动，席位的 Key 在席位目录的 `opencode/auth.json`。
  - 1.x：驱动只在运行 `opencode` 时把席位目录设为 `XDG_DATA_HOME`；会话库用 `OPENCODE_DB` 固定在默认位置，各席位共用，换席位后会话照常续上。MCP 技能的 OAuth 令牌按席位分开。
  - 2.x：凭据和会话存在同一个数据库里，库里存的凭据优先于环境变量，数据目录里的 `auth.json` 会被复制进库（都已实测），所以不再改 `XDG_DATA_HOME`。驱动把当前席位的 Key 以 `cred_coreman<Key 指纹>` 为 ID 导入数据库（`opencode auth import`，导入用的临时文件随即删除），再 `opencode auth switch` 设为当前凭据；席位的 `auth.json` 没变时不再跑 CLI。换了 Key 就是新的 ID，重新导入。MCP 技能的 OAuth 令牌也在库里，各席位共用。
- MCP 技能授权用 `opencode mcp auth skill_<名字>`，流程与 Claude / Codex 相同。
- 换运行时（OpenCode → OpenCode）时，源节点把会话导出（1.x `opencode export`，2.x `opencode session export`）成 `<会话>/opencode_import.json`，随绑定搬到目标节点；目标节点的驱动续聊前导入，保留会话 ID。1.x 已有同 ID 会话时合并，不丢消息；2.x 会跳过已有的会话（`Session already exists`），驱动这时先删掉本机的旧副本（只删导出里那个、也正是绑定的会话）再导入，以搬来的为准。跨后端换（如 Claude → OpenCode）时与其他后端一样用文本续接。
- **一次性回合清理（`session-purge`）**：OpenCode 2.x 支持按绑定会话 ID 调用 `opencode session delete <sessionID> --standalone` 删除数据库里的会话及子会话并清理驱动会话目录（`ping` 上报 `session_purge: 1`）；1.x 不支持（上报 `0`）。「给我的建议」在没有可用的 Claude / Codex 公用运行时时，会回退选用健康、有余量且支持 `session_purge` 的 OpenCode 2.x 公用运行时。
- OpenCode 没有自带记忆，与 Codex 一样在提示里写明 `.coreman-memory/` 的位置。

## 环境变量

机器人与技能的环境变量里不能出现 `OPENCODE_` 开头的变量（会改写 CLI 的配置与权限），请求会被拒绝；驱动也会丢掉这类变量和 `XDG_DATA_HOME`。

需要数据库迁移 `0072`，API、worker 与运行时节点都要升级。支持 2.x 与 OpenCode Go 额度只需升级运行时节点。支持只登录 Google AI 套餐的节点要升级 API、worker 与该节点，先升服务端。支持「给我的建议」使用 OpenCode 2.x 需要同时升级调度进程（scheduler）与运行时节点。
