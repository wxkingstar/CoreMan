# 运行时全自动切换 · 第 3b 期（同一份目录只改绑定）Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use subagent-driven-development (recommended) or executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 会话状态镜像（第 3a 期）开着时，把员工换到另一台节点上、看得见同一份工作目录的同一种 AI（Claude、Codex）的实例，不再隔离、不再等手上这一轮、不搬文件，只在一个事务里改绑定。手动切换（卡片、管理台、命令行）和额度用完时的自动切换都走这条路；自动切换当场完成，这一轮不用放回队列。每个会话仍按原来在同一份目录上切换时的规则带过去（两头节点都认可镜像的不搬，其余照原样搬文件，搬不成的文字续接），只是不靠隔离：改绑时能当场确认的当场确认，其余的在各自的第一轮开轮前接过来。开关关着（默认）时切换流程与今天完全相同。

**Architecture:** 条件、现场确认与会话的处理在新模块 `coreman/core/bots/rebind.py`：`ready()` 在不持有任何锁时确认条件（开关、两头节点的能力、同一种 AI、不是个人助理），现场探测是不是同一份目录，并问两头节点哪些会话的镜像可以直接用（`confirm`）。`switch_relay.rebind_bound()` 在调用方过完 `validate_switch`、锁住员工行之后，把条件带锁再看一遍，在同一个事务里改绑定、处理会话（`rebind.carry_sessions`：当场确认过的直接续用，其余记下「原生记录还在上一个实例上」——新列 `chat_sessions.rebound_from`）、记审计。`switch_relay()` 开头先试这条路，不成立就原样走原来的流程——所以管理台、命令行、卡片排的切换作业一处不用改。会话在新实例上的第一轮：开流时（`OpenStage._settle_rebound`，持有员工行锁、不能连节点）发现记号就抛 `ReboundPending`，处理器回滚开流的事务、不持锁调 `rebind.catch_up()` 把这个会话接过来（两头节点认可镜像，或照原来的方式搬这一个会话的文件），再开一次；接不过来就让这个会话换新、退回文字续接。自动切换：`plan_switch` 给这样的候选打上 `rebind` 提示，`ensure_capacity` 对它当场改绑定（`_try_rebind`，加锁顺序与复查同 `_try_relay`），返回新的 `Act("rebound")`。后台阶段的会话不关，留在原实例上跑完。

**Tech Stack:** Python 3.12 + SQLAlchemy（异步）+ Alembic + pytest；PostgreSQL；Vue 3 + TypeScript + vitest（只有预览里的一行提示）。一个只加一列的迁移。没有节点侧（`runtime_daemon/`、Go 驱动）改动：用到的节点操作（`ping`、`workspace-probe`、`session-mirror-status`、`session-export`、`session-read`、`session-import`）都是已有并已登记的。

**Spec:** `docs/superpowers/specs/2026-11-28-runtime-auto-switch.md`（§5 候选分层的第 2 层、§7.1 效果表里「同一份工作目录」一行、§8「切换一律等当前这一轮」一行、§9 前两条与「后台阶段的会话」一条、§12 第 3 期）。本计划建立在第 2b 期与第 3a 期**已经建成的代码**之上（第 3a 期做了镜像、恢复、开关、能力位、`chat_sessions.mirrored_session_id`、节点操作 `session-mirror-status`，以及换机时「两头节点都认可镜像的会话不再逐个搬」）。本计划做阶段简报第 5 条；第 8 条（沿革里的原生会话换回来）不做，原因见下面第 2 条。

## Planner rulings

规格和阶段简报没有定、或写得互相有出入、或第 3a 期建成之后必须重新定的做法，以及定错了的代价：

1. **只做另一台节点上的同一种 AI，而且只有 Claude 与 Codex。** 第 4 层（另一种底座、同一份目录）带不走原生会话，是另一套判断，这一期不动它。OpenCode 不走这条路：第 3a 期建成后，节点对 OpenCode 的会话从不报「镜像与原生文件一致」（它本机只有一个定长的绑定文件，比不出来），再加上它的恢复依赖一条没在真机上核实过的命令行输出；同一台节点上的另一个实例也不走：同一台节点上同一种 AI 的两个实例用的是同一份原生会话，没有「带过去」可言。代价：这几种情况仍然隔离、等当前一轮。平台这边用常量 `rebind.BACKENDS = ("claude", "codex")` 再限定一次，即使哪台节点为别的后端报了能力位也不认；以后要放开，改这个常量。
2. **不做「沿革里的原生会话换回来」（简报第 8 条）。** 它只出现在换底座再换回来的场景，落在本期不改的那条路径（带隔离的普通切换）上：要给会话行加一种新状态（「原生续聊 + 只补中间一段」）、改开轮时拼续接文本的那一段——而那一段第 5 期（接续摘要）也要改。它是优化：现在换回来带的是全部沿革的文字，内容不丢。代价：A → B → A（中间换过底座）之后在 A 上是文字续接。
3. **会话怎么带过去：与今天在同一份目录上切换时同一条规则，按会话各自静止的时刻做。** 今天（第 3a 期建成后）在同一份目录上换：隔离、等手上这一轮，然后对每个会话——源节点说镜像与原生文件一致（`current`）且目标节点说它打得开（`available`）的不搬，其余经 `session-export` / `session-read` / `session-import` 逐个搬，搬不成的换新会话、文字续接。只改绑定不隔离也不等，所以不能在切换当时对所有会话做这件事（有的正在跑一轮）。做法：
   - 改绑之前（不持锁）问两头节点，对「平台记着做过镜像、此刻没有任务在手上」的会话当场确认；带锁改绑时核对它确认之后没再开过轮，才直接续用。
   - 其余的会话原样留着，记下原生记录还在上一个实例上；它在新实例上的第一轮开轮前（这时平台按会话串行，同会话更早的任务都已结束——隔离和等待要保证的就是这一点），用同一条规则把这一个会话接过来：两头节点认可镜像，或照原来的方式搬文件。
   - 接不过来的换新会话、文字续接。

   所以对任何一个会话，结果都不比今天差——除了下面两种情况，它们是这一期的代价：改绑之后、这个会话的下一轮之前，上一个实例下线或被停用（今天是在切换当时就搬完的）；单个会话 45 秒搬不完（今天给全部会话 5 分钟）。这两种情况都退回文字续接，不会悄悄续一个旧状态。原计划的做法（只留平台记着做过镜像的会话、不问节点、其余当场换新）被替换：它让没镜像的会话从「原生搬过去」退成「文字续接」，又把平台的记号当成了事实——第 3a 期建成后那个记号只是提示。
4. **凭镜像省掉搬文件，要三样都成立：** 平台自己记着这个会话最近一轮由节点确认做了镜像（`chat_sessions.mirrored_session_id`），源节点报 `current`，目标节点报 `available`。只凭节点的说法不够：设置关过一段时间再打开时，一台已经没有这个会话原生文件的节点会把一份更早的完好镜像报成 `current`（第 3a 期的已知局限）；关着期间聊过的会话，平台的记号在第一轮没镜像的对话收尾时就被清掉了。代价：平台记号被清掉、而镜像其实是最新的会话，要多搬一次文件。
5. **当场确认只对静止的会话做，并且带锁再核对。** 问节点之前先读两样：哪些会话键有任务在手上（已认领或执行中，按任务表，不按对话记录——对话记录可能没写成），以及各会话此刻的活跃时间。有任务在手上的不问。带锁改绑时，活跃时间变了的（确认之后又开过轮）不算确认过。这样，确认过的会话在「问节点之前」到「改绑提交」之间没有任何一轮在跑，节点答的就是它的最终状态。代价：判断过严时（如别的入口的任务恰好挂着同一个会话键）这个会话留到第一轮再接，多一次接手。
6. **员工有轮次正在原实例上跑时，不问镜像。** 节点答 `session-mirror-status` 之前要等这个工作目录空闲（最多 30 秒），这期间占着整台节点的操作锁。改绑前的当场确认和第一轮的接手都先看一眼「这位员工有没有进行中的对话记录落在原实例上」：有就不问——当场确认整个跳过，接手则直接搬文件（搬文件不等空闲）。代价：这是按对话记录判断的提示，极少数没写成记录的轮次看不到，那时原节点的操作锁会被占住最多 30 秒（只影响它上面的目录操作，不影响对话）；平台这边改绑前的询问有 10 秒时限、接手有 45 秒时限。
7. **接手放在开流里，由处理器让出锁去做。** 开流（`_open`）持有员工行锁，不能连节点；所以开流发现记号时抛 `ReboundPending`，处理器让开流的事务回滚、不持锁接手、再开一次，第二次按结果办。一轮最多重开一次：第二次开流时情况又变了（接手期间又被改绑）就直接退回文字续接。会话上没有记号时，这条路不多做任何查询。所有经 `OpenStage` 开流的轮次（普通消息、续跑、平台轮次、协作与凭证/审批的续接）都经过它；自己指定 relay 会话、不经 `get_or_create` 的入口（问卷答案提交）只在「认领之后员工被换了实例」时现查一次记号。接不过来时会话键换新会话，效果与今天「这个会话没带过去」相同：凭证、审批、协作的续接因此按「会话已变」收场，和今天一样。代价：这样的第一轮在出现任何提示之前最多多等 45 秒。
8. **后台阶段：不关、不拒绝改绑，那个会话换新。** 改绑时已经在后台阶段的会话当场换新；改绑时那一轮还在跑、之后才进后台阶段的，在本人的下一条消息开轮时换新（它带着记号，开流时先看后台任务是不是还在上一个实例上写这个会话，是就不接手、直接换新）。原来那段后台阶段原样留在原实例上，观察与控制本来就按它自己记的实例走。别的轮次（群里别人的消息等）照旧排队等后台阶段结束，之后照常接手——那时原实例上的记录已经写完，接手时搬的是完整的文件。代价：那个会话接下来是文字续接；本人在那段后台阶段结束前又发起一轮、且这一轮自己也进了后台阶段时，原来那一段会被现有逻辑记为丢失，它的结果不再送达。
9. **每次都现场探测，探测结论只当提示用。** `runtime_node_links` 只用来给候选分层和打标记；动手前一律重新探测（上限 20 秒），出错、超时、节点太旧都退回原来的流程。代价：两台节点第一次互相自动切换时平台还不知道它们共享目录，那一次仍排切换作业（作业里探测后只改绑定并记下结论）。
10. **权限校验之前只读不写。** 探测和问镜像都发生在 `validate_switch` 之前（校验会取节点锁，持有它时不能连节点）。所以这一步对节点只读（探测文件除外，它在员工自己的目录里）：不在校验通过之前往目标节点上搬员工的会话文件——这也是「当场只确认、不搬」的原因。`switch_relay` 另外先看一眼调用人有没有切换这位员工的权限，没有就不连节点（校验会拒绝他）。
11. **手动切换不另开入口。** 管理台、命令行、卡片照旧排切换作业（或不带 `background` 当场调用），只改绑定发生在 `switch_relay` 里面。作业所在的车道被长任务占满时仍要等认领。
12. **`Act` 新增一种 `rebound`，对所有种类的轮次都一样。** 开轮前得到它就和换了席位一样：这一轮照常开、记一次切换次数；第 2b 期「只有普通消息才放回队列」的规则不受影响，因为只改绑定不把任何轮次放回队列。轮中撞限与定时任务不用改代码。动手前读两次全平台档位：探测节点之前（在 `ensure_capacity` 里）、锁员工之前（在 `_try_rebind` 里）。
13. **自动切换里条件不成立时不记记录。** `_try_rebind` 返回 `unavailable`（含探测超时）时什么都不记，紧接着照原来的方式给同一个候选排作业，结论由作业记——每个结论仍然只有一条记录。被规则挡下、读不到额度、数据库繁忙才记 `failed` / `skipped` 并换下一个候选。
14. **要求工作目录状态是「就绪」；不回收也不部署记忆，不调 `workspace-init`。** 记忆在工作目录里（声明了 `state_mirror_v1` 的节点都已经是这种布局）。代价：平台保存的记忆快照不会因为一次只改绑定而刷新。
15. **一个迁移，没有新的设置项、能力位、节点操作。** 迁移 `0145`：`chat_sessions.rebound_from`（JSONB，可空，只加一列）。审计 `bot.switch_relay` 的 `diff` 多一项 `rebind`，切换作业结果多一个键 `rebind`，自动切换记录的 `detail` 多一个键 `rebind`。回执里「原生带过去」的会话数是原样留着的会话数（其中没当场确认的要到各自的第一轮才见分晓）。
16. **预览不问镜像。** 弹框与命令行的预览只说「这次会不会只改绑定」，不问节点哪些会话能当场确认。

## 原来的切换在绑定前后做的事，只改绑定时逐项怎么办

| 原来的流程里的一步 | 只改绑定 |
|---|---|
| 把员工标成迁移中（隔离，不再认领新任务） | 不做 |
| 等手上这一轮结束（后台作业）或要求空闲（当场调用） | 不做 |
| 目标节点 `ping` 确认支持工作目录管理、`workspace-info` 看目标目录 | 不做：探测到是同一份目录，就是员工自己那个已经初始化过的目录 |
| 探测是不是共享目录，并记进 `runtime_node_links` | 做（每次都做） |
| 回收记忆（读原节点）、检查记忆布局、部署记忆（写目标节点） | 不做：记忆就在这份目录里 |
| 目标节点 `workspace-init`（指令文件、技能链接、`.gitignore`、归属标记、记忆布局） | 不做：前四样在目录里；记忆布局节点每轮开始前自己整理 |
| 复制文件 | 不做 |
| 问两头节点哪些会话的镜像可以直接用（`session-mirror-status`） | 改绑前对静止的会话做一次；其余的在各自的第一轮开轮前再问 |
| 逐个搬会话文件（`session-export` / `session-read` / `session-import`） | 切换时不做；镜像没被认可的会话，在它的第一轮开轮前搬这一个 |
| 占用目标目录（`reserve_workspace`：目录在目标节点的主目录之下、不与别的员工重叠） | 做，在同一个事务里 |
| 改 `working_dir`、`relay_server_id`、`model`，推理档位按新模型降档 | 做 |
| 清 `workspace_*` 那几列 | 不用：没有设过 |
| 个人助理登记旧目录待删 | 不涉及：个人助理不走只改绑定 |
| 关掉后台阶段并通知（`close_for_bot`） | 不做：留在原实例上跑完 |
| 会话键都保留，带不过去的换新（`carry_over`） | 做：这种 AI 的会话都留着（后台任务还在跑的除外），没当场确认的记下原生记录还在上一个实例上 |
| 目录不是原来那份时把已装技能标记失败并重装 | 不涉及：是同一份目录（与今天共享盘上的切换一样） |
| 审计、通知员工配置变了（`notify_bot_changed`） | 做 |

节点侧只跟「这台机器」有关、不在目录里的东西只有三样：会话的原生文件（上面的规则）、记忆目录的布局（节点每轮自己处理）和 MCP 的登录状态（今天换机也不处理，属于第 4 期）。

## 各种轮次遇到「原生记录还在上一个实例上」的会话时

| 轮次 | 怎么办 |
|---|---|
| 普通消息、额度打断后的续跑、调度与旁听、任务会话、平台轮次 | 开流时发现记号：接手一次，接到了原生续，接不到换新会话、文字续接 |
| 凭证续接、审批续接、协作续接（只进原会话的入口） | 同上；接不到时会话键换了新会话，它们按「会话已变」收场（与今天会话没带过去时一样） |
| 问卷答案提交（自己指定 relay 会话） | 认领时员工已不在快照里的实例上：现有逻辑按「配置已变」收场（与今天一样）。认领之后才被改绑：开流时现查一次记号，有就接手 |
| 本人写进后台阶段的轮次 | 后台任务还在上一个实例上写这个会话：不接手，换新会话 |
| 被后台阶段挡着排队的轮次 | 照旧等后台阶段结束，再认领时按第一行办 |
| 定时任务 | 每次执行用新的 relay 会话，不涉及；它的续跑回到原执行的会话，那个会话不在 `chat_sessions` 里，今天换运行时也不带它 |
| 个人助理的各种轮次 | 不涉及：个人助理不走只改绑定，会话上不会有记号 |

## Global Constraints

- 这是公开仓库。代码、注释、测试、文档、提交信息里不出现任何公司名、内部域名、内部机器名或员工名、真实账号、IP 地址、本机绝对路径；示例一律用 `example.com`、`demo-bot`、`node-1`。
- 只做本计划列出的改动，不顺手改相邻代码、注释、格式。
- 注释与给人看的文案用中文，风格跟周围代码一致；CHANGELOG 的 `[Unreleased]` 条目用英文。本计划没有新的服务端文案键；前端新文案加在 `web/src/i18n/workspaceFiles.ts` 的中、英两份里（这个文件只有这两份，日文界面用英文那份）。
- 名字不要改：模块 `coreman/core/bots/rebind.py`；`rebind.ready` / `qualifies` / `matches` / `confirm` / `carry_sessions` / `catch_up` / `Ready` / `BACKENDS` / `PROBE_SECONDS` / `CONFIRM_SECONDS` / `CONFIRM_MAX` / `CATCH_UP_SECONDS`；`workspace_transfer.planned_path` / `mirrored_on_both`，`copy_sessions` 的 `only`、`budget`；`state_mirror.node_capable`；`tasks.active_session_keys`；`chat_logs.running_on`；`sessions.Rebound` / `rebound_of` / `rebound_for` / `mark_rebound` / `settle_rebound` / `detach`，`SessionInfo.rebound_from`；列 `chat_sessions.rebound_from`；`ReboundPending`、`OpenStage._settle_rebound`、`ChatTaskHandler._open_turn`、`TaskContext.rebound_result` / `rebound_tried`；`switch_relay.rebind_bound`、`SwitchResult.rebind`；`Candidate.rebind`；`Act` 的 `"rebound"`；`_try_rebind`；预览返回值与作业结果里的键 `rebind`；前端文案键 `workspaceFiles.rebind`。第 3a 期的名字照用：设置项 `session_state_mirror`（`off` | `on`，默认 `off`）、能力位 `state_mirror_v1`、`chat_sessions.mirrored_session_id`、节点操作 `session-mirror-status`。
- **开关关着（默认）、或任意一头的节点没声明能力时零变化：** 换运行时发给节点的命令序列、隔离与等待、会话的处理都和今天一样；自动切换照旧排切换作业；会话上没有记号的轮次开流时不多一次查询、不连节点。任务 3、4、6 里各有测试钉住这一点，不能删。平台这边只多读一行设置（`switch_relay` 每次一行；`plan_switch` 只在遇到「另一台节点上同一份目录、同一种 AI、两头都声明了能力」的候选时读一次；预览只在探测出共享目录时读一次）。
- **只改绑定要么整个改成，要么一点没改：** 绑定、会话、审计在同一个事务里提交；任何一步不成立都退回原来的流程。不把员工标成迁移中，不留任何中间状态。
- **凭镜像不搬文件，必须两头节点和平台自己的记号都认可**（ruling 4）；哪一头问不到、回得不像样，就照原来的方式搬这个会话的文件；搬不成就文字续接。不允许出现「留着会话、没有原生状态、也没把原对话交给驱动」的情况：留着的会话一律让 `inherited_from` 指向自己。
- **第 2b 期定下的规则原样保留：** 加锁顺序是「节点锁（`validate_switch` 里取）→ 员工行 → 目标节点的目录锁（`reserve_workspace` 里取）」；全平台档位 `auto_switch_mode` 在动手前再读；排不了计划的员工得到 `Act("off")`；每个结论各记一条 `auto_switch_events`；出错或超时都退回今天的行为；持有行锁时不连节点、连节点时不另占数据库连接。
- **节点调用：** 只用已登记的操作（`coreman/core/relay/agent_client.py` 的 `OPERATIONS`）。测试里扮演节点的假对象都断言「操作已登记」，不要去掉那一行断言，也不要用不做这项检查的假对象替换它。
- 不引用内容表的模型做新的整行查询或内容列引用：`tests/unit/test_assistant_sealed_ledger.py` 按语法树扫描 `coreman/` 下对 `Task`、`ChatLog`、`OutboxItem` 等模型的整行 `select`、内容列（如 `Task.payload`）引用与写入，新增一处就会失败。本计划新增的查询只取 `Task.session_key`、`ChatLog.id` 这样的非内容列，不需要改台账；你的实现要是让这个测试失败，改实现，不要改台账里的数字。
- 跑 pytest 前先 export 任务派发里说明的三个变量（`TEST_DATABASE_URL`、`PYTEST_XDIST_WORKER`、`COREMAN_CONFIG_DIR`）。不要加 `-n`，不要跑全量测试，只跑每个任务列出的文件（任务 8 另外跑整个 `tests/unit` 目录）。
- 检查命令：`uv run pytest <文件> -q`、`uv run ruff check <改过的文件>`、`uv run ruff format --check <改过的文件>`、`uv run mypy coreman`。ruff 把中文字符按两格宽计行长（上限 100），照抄本计划的代码不会超。前端：`cd web && npx vitest run <用例文件> && npx vue-tsc --noEmit && npx eslint <改过的文件>`，做完 `cd` 回来；`web/node_modules` 不存在时先 `npm ci` 一次。
- 提交：只 `git add` 自己改过的文件（按路径逐个写，不用 `-A` 或 `.`）。提交信息写进一个新文件，第一行是任务给的标题，空一行，再写**你自己这次会话规定的** `Co-Authored-By:` 行（不要照抄别的提交或本计划），然后 `git commit -F <那个文件>`。不 push，不开 PR。
- 计划里引用现有代码用的是原文，没有行号：按引用的文字定位。「把 … 改成 …」里的前一段在文件里恰好出现一次（本计划的每一段都在基线代码上逐段核对过；后面任务引用的是前面任务改完之后的文本）。代码块首尾的空行省略了：定位时不用管它们，替换后保持原有的空行不变。实际代码里引用的那几行要是多了或少了别的期加的内容，按意思定位——新加的字段、参数、import 一律放在同类的**最后一个**之后，不插在中间，也不动别人的行——并在汇报里说明。行为本身做不到时停下来汇报 BLOCKED。
- 「追加到 … 末尾」的代码与文件里原有的最后一段之间空两行（文档是空一行）。追加的用例里，凡是用到的名字在那个文件开头没有导入的，本计划都在函数里局部导入了，或明确写了要补哪一行 import。已有用例只因为断言了本任务有意改掉的行为而失败时，改那一处断言并在汇报里列出；其它失败要查原因，不改断言。本计划预期只改一处已有断言（任务 7 的命令行预览）。

## File Structure

| 文件 | 任务 | 改什么 |
|---|---|---|
| `migrations/versions/0145_chat_session_rebound_from.py`（新） | 1 | `chat_sessions.rebound_from` |
| `coreman/core/db/models/bus.py` | 1 | `ChatSession.rebound_from` |
| `coreman/core/chat/sessions.py` | 1 | `Rebound`、`SessionInfo.rebound_from`、`rebound_of`、`rebound_for`、`mark_rebound`、`settle_rebound`、`detach` |
| `coreman/core/bots/rebind.py`（新） | 2、3、4 | 条件、现场确认、改绑前的当场确认；`catch_up`（任务 3）；`carry_sessions`（任务 4） |
| `coreman/core/runtime_nodes/state_mirror.py` | 2 | `node_capable` |
| `coreman/core/bots/workspace_transfer.py` | 2、3 | 从 `target_path` 拆出 `planned_path`，`mirrored_on_both`；`copy_sessions` 的 `only`、`budget`（任务 3） |
| `coreman/core/bus/tasks.py` | 2 | `active_session_keys` |
| `coreman/core/chat/chat_logs.py` | 2 | `running_on` |
| `coreman/runtime/worker/context.py` | 3 | `TaskContext.rebound_result`、`rebound_tried` |
| `coreman/runtime/worker/chat/opening.py` | 3 | `ReboundPending`、`_settle_rebound`，开流时用上 |
| `coreman/runtime/worker/chat/handler.py` | 3 | `_open_turn` |
| `coreman/core/bots/switch_relay.py` | 4 | `rebind_bound`；`switch_relay` 先试只改绑定；`SwitchResult.rebind` |
| `coreman/runtime/worker/relay_switch.py` | 4、6 | 作业结果里的 `rebind`；把它交给 `relay_done` |
| `coreman/core/bots/auto_switch.py` | 5 | `Candidate.rebind`，`plan_switch` 打标记 |
| `coreman/core/bots/auto_switch_act.py` | 6 | `Act("rebound")`、`_try_rebind`、`ensure_capacity` 接上、`relay_done` 记上 `rebind` |
| `coreman/runtime/worker/chat/capacity.py` | 6 | 开轮前对 `rebound` 的处理 |
| `coreman/api/routers/bots_extra.py`、`coreman/admin_cli/bot_extras.py` | 7 | 预览里的 `rebind` |
| `web/src/api/workspace.ts`、`web/src/views/SwitchRelayDialog.vue`、`web/src/i18n/workspaceFiles.ts` | 7 | 弹框里的一行提示 |
| `tests/integration/test_rebind.py`（新）、`tests/integration/test_rebind_turns.py`（新） | 2、3 | 条件与现场确认、接手；接手之后的第一轮 |
| `tests/integration/test_chat_sessions.py`、`tests/integration/test_background_runs.py`、`tests/integration/test_bot_collaboration.py`、`tests/api/test_workspace_migration.py`、`tests/integration/test_auto_switch_plan.py`、`tests/integration/test_auto_switch_act.py`、`tests/integration/auto_switch_helpers.py`、`tests/integration/test_auto_switch_turns.py`、`tests/integration/test_cron_handler.py`、`tests/api/test_admin_cli_bot_extras.py`、`web/tests/SwitchRelayDialog.spec.ts` | 1～7 | 各任务追加 |
| `docs/features/runtime-auto-switch.md`、`CHANGELOG.md` | 8 | 说明与更新日志 |

---

### Task 1: 平台——会话上的记号「原生记录还在上一个实例上」

这个任务只加数据与几个小函数，不改任何流程：`chat_sessions` 多一列 `rebound_from`，记下一个 relay 会话
的原生记录还留在哪个实例、那个实例上的哪个目录；`sessions` 模块多几个读写它的函数，以及让一个会话键
「换新会话、退回文字续接」的 `detach`。做完这个任务还没有任何地方写这个记号。

记号是一个 JSON：`{"session": <relay 会话 id>, "relay": <上一个实例 id>, "dir": <那个实例上的工作目录>}`。
`session` 与这一行现在的 `relay_session_id` 对不上（会话过期换新、被切到别的历史会话）时记号就是过期的，
不算数——所以别处换会话时不用专门清它。

**Files:**
- Create: `migrations/versions/0145_chat_session_rebound_from.py`
- Modify: `coreman/core/db/models/bus.py`（`ChatSession`）
- Modify: `coreman/core/chat/sessions.py`
- Test: `tests/integration/test_chat_sessions.py`（追加）

**Interfaces:**
- Consumes（已有）：`sessions.get_or_create(...)`、`sessions.carry_over(...)`（本任务不动它，`detach` 对一个会话键做同样的事）、`sessions.LINEAGE_MAX`、`sessions.list_for_bot`。
- Produces: 列 `chat_sessions.rebound_from`（JSONB，可空）；`ChatSession.rebound_from`。
- Produces: `sessions.Rebound(relay_id: uuid.UUID, directory: str)`（冻结的 dataclass）；`SessionInfo.rebound_from: Rebound | None = None`（最后一个字段；`get_or_create` 续用旧会话时按这一行的记号填，换新会话时为 `None`）。
- Produces: `sessions.rebound_of(row: ChatSession | None) -> Rebound | None`（同步；没有记号、记的不是这一行现在的 relay 会话、记得不像样都返回 `None`）。
- Produces: `sessions.rebound_for(session, bot_id, session_key, relay_session_id) -> Rebound | None`（按会话键现查；会话键现在指的不是这个 relay 会话时 `None`）。
- Produces: `sessions.mark_rebound(session, bot_id, *, relay_sessions: set[uuid.UUID], relay_id, directory) -> None`（已有有效记号的行不改）。
- Produces: `sessions.settle_rebound(session, *, bot_id, session_key, relay_session_id) -> None`（去掉记号）。
- Produces: `sessions.detach(session, *, bot_id, session_key, info: SessionInfo) -> SessionInfo`（会话键换新会话、原会话进沿革、`inherited_from` 指向原会话；会话键已不指向 `info` 里的会话时原样返回 `info`）。

- [ ] **Step 1: 写失败的测试**

`_bot` 是这个文件里已有的助手；`uuid`、`datetime`、`timedelta`、`UTC`、`sessions`、`Bot`、`ChatSession` 已在文件开头导入。

追加到 `tests/integration/test_chat_sessions.py` 末尾：

```python
# ---- 只改绑定之后：原生记录还在上一个实例上的记号 ----


async def _session(session: AsyncSession, bot: Bot, key: str = "g1") -> sessions.SessionInfo:
    return await sessions.get_or_create(
        session,
        bot_id=bot.id,
        session_key=key,
        backend="claude",
        ttl_hours=72,
        speaker_user_id=None,
    )


async def test_rebound_note_belongs_to_the_relay_session_it_was_written_for(
    db_session: AsyncSession,
) -> None:
    bot = await _bot(db_session)
    first = await _session(db_session, bot)
    assert first.rebound_from is None
    previous = uuid.uuid4()
    await sessions.mark_rebound(
        db_session,
        bot.id,
        relay_sessions={first.relay_session_id},
        relay_id=previous,
        directory="/data/old",
    )
    await db_session.commit()

    again = await _session(db_session, bot)
    assert again.rebound_from == sessions.Rebound(previous, "/data/old")
    found = await sessions.rebound_for(db_session, bot.id, "g1", first.relay_session_id)
    assert found == again.rebound_from
    # 会话键现在指的不是这个 relay 会话、或根本没有这个会话键：不算。
    assert await sessions.rebound_for(db_session, bot.id, "g1", uuid.uuid4()) is None
    assert await sessions.rebound_for(db_session, bot.id, "nobody", first.relay_session_id) is None
    # 会话过期换新之后，旧记号自然作废（列里的值不用清）。
    row = await db_session.get(ChatSession, (bot.id, "g1"), populate_existing=True)
    assert row is not None
    row.last_active_at = datetime.now(UTC) - timedelta(hours=100)
    await db_session.commit()
    renewed = await _session(db_session, bot)
    await db_session.commit()
    assert renewed.is_new and renewed.rebound_from is None
    await db_session.refresh(row)
    assert row.rebound_from is not None and sessions.rebound_of(row) is None


async def test_malformed_rebound_note_counts_as_none(db_session: AsyncSession) -> None:
    bot = await _bot(db_session)
    info = await _session(db_session, bot)
    row = await db_session.get(ChatSession, (bot.id, "g1"), populate_existing=True)
    assert row is not None
    sid = str(info.relay_session_id)
    notes: list[object] = [
        {"session": sid, "relay": "not-a-uuid", "dir": "/d"},
        {"session": sid, "dir": "/d"},
        {"session": sid, "relay": str(uuid.uuid4())},
        {"relay": str(uuid.uuid4()), "dir": "/d"},
        ["not", "an", "object"],
        "text",
    ]
    for note in notes:
        row.rebound_from = note  # type: ignore[assignment]
        await db_session.commit()
        assert sessions.rebound_of(row) is None, note
        assert (await _session(db_session, bot)).rebound_from is None, note
    assert sessions.rebound_of(None) is None


async def test_mark_rebound_keeps_an_earlier_note_and_touches_only_the_named_sessions(
    db_session: AsyncSession,
) -> None:
    bot = await _bot(db_session)
    a, b, c = [await _session(db_session, bot, key) for key in ("g1", "g2", "g3")]
    first, second = uuid.uuid4(), uuid.uuid4()
    await sessions.mark_rebound(
        db_session,
        bot.id,
        relay_sessions={a.relay_session_id},
        relay_id=first,
        directory="/data/one",
    )
    # 又改绑了一次：g1 中间没聊过，原生记录仍在最初那个实例上；g2 这次才记上；g3 没点名。
    await sessions.mark_rebound(
        db_session,
        bot.id,
        relay_sessions={a.relay_session_id, b.relay_session_id},
        relay_id=second,
        directory="/data/two",
    )
    await db_session.commit()

    assert (await _session(db_session, bot, "g1")).rebound_from == sessions.Rebound(
        first, "/data/one"
    )
    assert (await _session(db_session, bot, "g2")).rebound_from == sessions.Rebound(
        second, "/data/two"
    )
    assert (await _session(db_session, bot, "g3")).rebound_from is None
    assert c.rebound_from is None


async def test_settle_rebound_clears_only_the_relay_session_it_names(
    db_session: AsyncSession,
) -> None:
    bot = await _bot(db_session)
    a, b = [await _session(db_session, bot, key) for key in ("g1", "g2")]
    await sessions.mark_rebound(
        db_session,
        bot.id,
        relay_sessions={a.relay_session_id, b.relay_session_id},
        relay_id=uuid.uuid4(),
        directory="/data/old",
    )
    # 点的不是会话键现在这个 relay 会话：不动。
    await sessions.settle_rebound(
        db_session, bot_id=bot.id, session_key="g1", relay_session_id=uuid.uuid4()
    )
    await db_session.commit()
    assert (await _session(db_session, bot, "g1")).rebound_from is not None

    await sessions.settle_rebound(
        db_session, bot_id=bot.id, session_key="g1", relay_session_id=a.relay_session_id
    )
    await db_session.commit()
    assert (await _session(db_session, bot, "g1")).rebound_from is None
    assert (await _session(db_session, bot, "g2")).rebound_from is not None


async def test_detach_gives_the_key_a_new_session_and_keeps_the_old_one_in_the_lineage(
    db_session: AsyncSession,
) -> None:
    bot = await _bot(db_session)
    info = await _session(db_session, bot)
    old = info.relay_session_id
    await sessions.mark_rebound(
        db_session, bot.id, relay_sessions={old}, relay_id=uuid.uuid4(), directory="/data/old"
    )
    await db_session.commit()
    info = await _session(db_session, bot)
    assert info.rebound_from is not None

    detached = await sessions.detach(db_session, bot_id=bot.id, session_key="g1", info=info)
    await db_session.commit()

    # 换了新会话：原会话进沿革，首轮带上原对话；新会话没有「还在上一个实例上」的记号。
    assert detached.relay_session_id != old and detached.inherited_from == old
    assert detached.lineage == (old,) and detached.rebound_from is None
    assert not detached.state_mirrored
    row = await db_session.get(ChatSession, (bot.id, "g1"), populate_existing=True)
    assert row is not None and row.relay_session_id == detached.relay_session_id
    assert row.lineage == [{"id": str(old), "backend": "claude"}]
    again = await _session(db_session, bot)
    assert again.relay_session_id == detached.relay_session_id
    assert again.inherited_from == old and again.rebound_from is None
    # 会话键已经不指向 info 里那个会话：什么都不做，原样返回。
    assert await sessions.detach(db_session, bot_id=bot.id, session_key="g1", info=info) is info
    await db_session.refresh(row)
    assert row.relay_session_id == detached.relay_session_id
    assert row.lineage == [{"id": str(old), "backend": "claude"}]
```

- [ ] **Step 2: 跑测试确认失败**

Run: `uv run pytest tests/integration/test_chat_sessions.py -q`
Expected: 新加的 5 个 FAIL，都是 `AttributeError`（`'SessionInfo' object has no attribute 'rebound_from'`、`module 'coreman.core.chat.sessions' has no attribute 'mark_rebound'` / `'rebound_of'`）；文件里原有的 5 个 PASS。

- [ ] **Step 3: 迁移与模型**

先确认迁移编号没被占用：`ls migrations/versions | tail -3`，以及 `git ls-tree --name-only origin/main migrations/versions/ | tail -3`。本计划写的是 `0145`（接在 `0144_chat_session_state_mirror.py` 之后）；要是已被占用，取下一个空号，同时改文件名、`revision`、`down_revision`，并在汇报里说明（任务 8 的文档里也要跟着改）。

新建 `migrations/versions/0145_chat_session_rebound_from.py`：

```python
"""`chat_sessions.rebound_from`: where a session's native files still live after a rebind-only
runtime switch.

A rebind-only switch (the employee is re-bound to another instance that sees the same working
directory, without fencing, draining or copying anything) leaves this note on every session it
could not confirm on the spot: `{"session": <relay session id>, "relay": <previous instance>,
"dir": <working directory on that instance>}`. The session's first turn on the new instance
brings the native state over (or falls back to the text continuation) and clears it. A value
whose `session` differs from `relay_session_id` is stale and ignored. Additive only: the
previous version never reads or writes the column.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0145"
down_revision = "0144"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.add_column("chat_sessions", sa.Column("rebound_from", postgresql.JSONB(), nullable=True))


def downgrade() -> None:
    op.drop_column("chat_sessions", "rebound_from")
```

`coreman/core/db/models/bus.py`，把

```python
    # 为空或与 relay_session_id 不同，都表示「不确定有镜像」；会话换新后自然对不上，不用另外清。
    mirrored_session_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
```

改成：

```python
    # 为空或与 relay_session_id 不同，都表示「不确定有镜像」；会话换新后自然对不上，不用另外清。
    mirrored_session_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    # 只改绑定的切换（见 core/bots/rebind.py）之后，这个 relay 会话的原生记录还在上一个实例上：
    # {"session": relay 会话, "relay": 上一个实例, "dir": 那个实例上的工作目录}。这个会话在新实例
    # 上的第一轮开轮前把它接过来（或退回文字续接）并清空；"session" 与 relay_session_id 对不上
    # 的就是过期的，不算数。
    rebound_from: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
```

- [ ] **Step 4: 读写记号的函数与 `detach`**

五处，都在 `coreman/core/chat/sessions.py`。import：

`coreman/core/chat/sessions.py`，把

```python
import uuid
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
```

改成：

```python
import uuid
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
```

`Rebound` 放在 `SessionInfo` 之前：

`coreman/core/chat/sessions.py`，把

```python
from coreman.core.db.models import ChatSession
```

改成：

```python
from coreman.core.db.models import ChatSession


@dataclass(frozen=True)
class Rebound:
    """只改绑定之后，一个 relay 会话的原生记录还留在哪：上一个实例，和它那边的工作目录。"""

    relay_id: uuid.UUID
    directory: str
```

`SessionInfo` 的新字段加在最后（后面要是已经有别的期加的字段，就加在它们之后）：

`coreman/core/chat/sessions.py`，把

```python
    # 这个 relay 会话的上一轮由节点确认做了状态镜像（见 note_state_mirror）。
    state_mirrored: bool = False
```

改成：

```python
    # 这个 relay 会话的上一轮由节点确认做了状态镜像（见 note_state_mirror）。
    state_mirrored: bool = False
    # 只改绑定之后还没接过来：原生记录还在这个实例上（见 mark_rebound），开轮前要先接过来。
    rebound_from: Rebound | None = None
```

`get_or_create` 末尾构造返回值的地方：

`coreman/core/chat/sessions.py`，把

```python
        notice,
        state_mirrored=bool(fresh and row is not None and row.mirrored_session_id == sid),
    )
```

改成：

```python
        notice,
        state_mirrored=bool(fresh and row is not None and row.mirrored_session_id == sid),
        rebound_from=rebound_of(row) if fresh else None,
    )
```

在 `list_for_bot` 之前加五个函数：

`coreman/core/chat/sessions.py`，把

```python
async def list_for_bot(session: AsyncSession, bot_id: uuid.UUID) -> list[ChatSession]:
```

改成：

```python
def rebound_of(row: ChatSession | None) -> Rebound | None:
    """这一行会话「原生记录还在上一个实例上」的记号。没有记、记的不是它现在这个 relay 会话
    （会话换新之后旧记号自然对不上）、或记得不像样，都返回 None。"""
    note = row.rebound_from if row is not None else None
    if row is None or not isinstance(note, dict):
        return None
    if note.get("session") != str(row.relay_session_id):
        return None
    try:
        return Rebound(uuid.UUID(str(note["relay"])), str(note["dir"]))
    except (KeyError, ValueError):
        return None


async def rebound_for(
    session: AsyncSession, bot_id: uuid.UUID, session_key: str, relay_session_id: uuid.UUID
) -> Rebound | None:
    """同 `rebound_of`，按会话键现查一次：给不经 `get_or_create`、自己指定 relay 会话的入口用。
    会话键现在指的不是这个 relay 会话时返回 None。"""
    row = await session.get(ChatSession, (bot_id, session_key), populate_existing=True)
    if row is None or row.relay_session_id != relay_session_id:
        return None
    return rebound_of(row)


async def mark_rebound(
    session: AsyncSession,
    bot_id: uuid.UUID,
    *,
    relay_sessions: set[uuid.UUID],
    relay_id: uuid.UUID,
    directory: str,
) -> None:
    """只改绑定之后：这些 relay 会话的原生记录还在 `relay_id` 那个实例上（它那边的工作目录是
    `directory`），各自在新实例上的第一轮开轮前再接过来。

    已经记着更早一个实例的不改：连着改绑两次、中间没聊过的会话，原生记录仍在最初那个实例上。
    """
    for row in await list_for_bot(session, bot_id):
        if row.relay_session_id in relay_sessions and rebound_of(row) is None:
            row.rebound_from = {
                "session": str(row.relay_session_id),
                "relay": str(relay_id),
                "dir": directory,
            }
    await session.flush()


async def settle_rebound(
    session: AsyncSession, *, bot_id: uuid.UUID, session_key: str, relay_session_id: uuid.UUID
) -> None:
    """这个 relay 会话的原生记录已经在员工现在的实例上了：去掉「还在上一个实例上」的记号。"""
    await session.execute(
        update(ChatSession)
        .where(
            ChatSession.bot_id == bot_id,
            ChatSession.session_key == session_key,
            ChatSession.relay_session_id == relay_session_id,
        )
        .values(rebound_from=None)
    )


async def detach(
    session: AsyncSession, *, bot_id: uuid.UUID, session_key: str, info: SessionInfo
) -> SessionInfo:
    """这个会话键离开 `info` 里的 relay 会话、换一个新的：原会话记进沿革，首轮带上原对话。
    与 `carry_over` 对带不过去的会话做的一样，只动这一个会话键。

    只改绑定之后原生记录接不过来时用（上一个实例连不上、它的后台任务还在写这个会话）：现在的
    实例不能续同一个会话，退回文字续接。会话键已经不指向 `info` 里那个会话时什么都不做。
    """
    row = await session.get(ChatSession, (bot_id, session_key), populate_existing=True)
    if row is None or row.relay_session_id != info.relay_session_id:
        return info
    row.inherited_from = row.inherited_from or row.relay_session_id
    entry = {"id": str(row.relay_session_id), "backend": row.backend}
    earlier = [item for item in (row.lineage or []) if item.get("id") != entry["id"]]
    row.lineage = [*earlier, entry][-LINEAGE_MAX:]
    row.relay_session_id = uuid.uuid4()
    await session.flush()
    return replace(
        info,
        relay_session_id=row.relay_session_id,
        inherited_from=row.inherited_from,
        lineage=tuple(uuid.UUID(item["id"]) for item in row.lineage),
        state_mirrored=False,
        rebound_from=None,
    )


async def list_for_bot(session: AsyncSession, bot_id: uuid.UUID) -> list[ChatSession]:
```

几处容易写错的地方：

- `get_or_create` 的 upsert 不要把 `rebound_from` 写进 `set_`：续用旧会话时它原样留着；换了新会话时旧值留在列里也没关系，`rebound_of` 认得出它对不上。
- `detach` 里换会话的那几行与 `carry_over` 对带不过去的会话做的一样（`carry_over` 本身不要动）。`carry_over` 里那几行要是已经被别的期加了内容，`detach` 里对这一行会话做同样的处理，并在汇报里说明。
- `mark_rebound` 不覆盖已有的有效记号：连着改绑两次、中间没聊过的会话，原生记录仍在最初那个实例上。

- [ ] **Step 5: 跑测试确认通过**

Run: `uv run pytest tests/integration/test_chat_sessions.py -q`
Expected: 全部 PASS（10 个）。

- [ ] **Step 6: 回归**

Run: `uv run pytest tests/integration/test_migrations.py tests/unit/test_migration_rules.py tests/integration/test_state_mirror_platform.py tests/integration/test_chat_handler.py tests/unit/test_assistant_sealed_ledger.py -q`
Expected: 全部 PASS，不需要改任何已有断言。

- [ ] **Step 7: 静态检查**

Run: `uv run ruff check coreman migrations tests/integration/test_chat_sessions.py && uv run ruff format --check coreman migrations tests/integration/test_chat_sessions.py && uv run mypy coreman`

- [ ] **Step 8: Commit**

```bash
git add migrations/versions/0145_chat_session_rebound_from.py coreman/core/db/models/bus.py coreman/core/chat/sessions.py tests/integration/test_chat_sessions.py
# 标题：feat(runtime): 会话上记下只改绑定之后原生记录还留在哪个实例
git commit -F <提交信息文件>
```

---

### Task 2: 平台——只改绑定的条件、目录确认与改绑前能确认的会话

这个任务只加判断，不改任何切换流程：新模块 `coreman/core/bots/rebind.py` 回答「这次切换能不能只改绑定」，
以及「哪些会话的镜像在改绑之前就能由两头节点确认」。条件见模块开头的说明。「目标看得到同一份目录」要
现场探测，问镜像也要连节点，所以这一步必须在不持有任何锁的时候做；为此把 `target_path` 里「算出目录」
和「占用目录（取节点的目录锁）」拆开。做完这个任务还没有任何地方调用新模块。

**Files:**
- Create: `coreman/core/bots/rebind.py`
- Modify: `coreman/core/runtime_nodes/state_mirror.py`（文件末尾追加）
- Modify: `coreman/core/bots/workspace_transfer.py`（`target_path`；`copy_session_files` 之前加 `mirrored_on_both`）
- Modify: `coreman/core/bus/tasks.py`（`open_for_session` 之前加 `active_session_keys`）
- Modify: `coreman/core/chat/chat_logs.py`（`finish_turn` 之前加 `running_on`）
- Create: `tests/integration/test_rebind.py`

**Interfaces:**
- Consumes（第 3a 期，已建成）：`coreman.core.runtime_nodes.state_mirror` 的 `SETTING_KEY`、`RUNTIME_CAPABILITY`、`enabled(session) -> bool`、`mirrored_sessions(session, bot_id, backend) -> set[uuid.UUID]`（只是平台自己的记号，不是事实）；`sessions.note_state_mirror(...)`；节点操作 `session-mirror-status`（参数 `working_dir`、`bot_id`、`sessions`；回答 `current`、`available` 两个列表；节点答之前要等这个目录空闲，最多 30 秒）。
- Consumes（任务 1）：`sessions.rebound_of(row)`、`sessions.mark_rebound(...)`（测试用）。
- Consumes（已有）：`workspace_transfer.shared_directory(bot, source, target, directory, cipher) -> bool`（现场探测：两台节点各 `ping` 一次，再在源目录建、在目标目录查、在源目录删一个探测文件）；`workspace_transfer.call_agent`；`node_links.record(session, one, other, shared, now)`。
- Produces: `state_mirror.node_capable(node: RuntimeNode | None, backend: str) -> bool`。
- Produces: `workspace_transfer.planned_path(session, bot, target, requested=None) -> str`（只算路径并做格式校验，不占用、不取锁）；`target_path` 的行为不变。
- Produces: `workspace_transfer.mirrored_on_both(bot, source, target, source_dir, target_dir, wanted: set[uuid.UUID], cipher) -> set[uuid.UUID]`（源节点报 `current` 且目标节点报 `available` 的；哪一头回得不像样返回空集；连不上抛 `AgentError`）。
- Produces: `tasks.active_session_keys(session, bot_id) -> set[str]`；`chat_logs.running_on(session, bot_id, relay_id) -> bool`。
- Produces（`coreman/core/bots/rebind.py`）：`PROBE_SECONDS = 20.0`、`CONFIRM_SECONDS = 10.0`、`CONFIRM_MAX = 500`、`BACKENDS = ("claude", "codex")`；`@dataclass(frozen=True) class Ready(source_relay_id: uuid.UUID, source_dir: str, directory: str, confirmed: dict[uuid.UUID, datetime] = {})`；`matches(bot, old, here, target, there) -> bool`（同步，不读库）；`async qualifies(session, bot, old, target) -> bool`（读库，不连节点）；`async confirm(session, bot, old, target, directory, cipher) -> dict[uuid.UUID, datetime]`；`async ready(session, *, bot, target, requested, cipher) -> Ready | None`（不取锁，要连节点，从不抛切换相关的错）。
- Produces（测试助手，任务 3、6 还要用）：`tests/integration/test_rebind.py` 里的 `Nodes`、`scene`、`chat`、`PROBE`、`STATUS`。

- [ ] **Step 1: 写失败的测试**

`Nodes` 扮演节点：它断言每个操作都在平台登记过（`agent_client.OPERATIONS`），这一行不能去掉。它现在就带上了
逐个搬会话用的三个操作（`session-export` / `session-read` / `session-import`），任务 3 的用例要用。
`rebind` 在各个用例里局部导入：这样新模块还不存在时，失败的是用例本身，而不是整个文件收集不了。

新建 `tests/integration/test_rebind.py`：

```python
"""只改绑定的切换：什么时候可以只改绑定（条件），动手前对目录的现场确认，以及哪些会话的镜像
在改绑之前就由两头节点确认过。"""

from __future__ import annotations

import base64
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bots import workspace_transfer
from coreman.core.chat import sessions
from coreman.core.db.models import (
    Bot,
    ChatLog,
    ChatSession,
    RelayServer,
    RuntimeNode,
    Setting,
    Task,
)
from coreman.core.db.session import make_session_factory
from coreman.core.relay import agent_client, node_links
from coreman.core.relay.agent_client import AgentError
from coreman.core.runtime_nodes import state_mirror
from tests.fakes.runtime_node import add_node_relay
from tests.integration.worker_helpers import seed_bot

PROBE = ["ping", "ping", "workspace-probe", "workspace-probe", "workspace-probe"]
STATUS = "session-mirror-status"


class Nodes:
    """假的节点：记下收到的操作与参数。平台没登记的操作一律不接。

    - `found`：目录探测的回答；`fail` 给了就让探测报这个错。
    - `current`、`available`：节点对镜像的回答（None 表示问到的都算）；`status` 给了就原样当作
      镜像查询的回答（是异常就抛出）。
    - `files`：源节点上各会话的原生文件内容（逐个搬会话时导出的就是它们）。
    - `down`：这些实例连不上。
    """

    def __init__(
        self,
        *,
        found: bool = True,
        fail: Exception | None = None,
        current: set[uuid.UUID] | None = None,
        available: set[uuid.UUID] | None = None,
        status: Any = None,
        files: dict[uuid.UUID, bytes] | None = None,
        down: set[uuid.UUID] | None = None,
    ) -> None:
        self.found, self.fail = found, fail
        self.current, self.available, self.status = current, available, status
        self.files, self.down = files or {}, down or set()
        self.calls: list[str] = []
        self.asked: list[tuple[uuid.UUID, dict[str, Any]]] = []
        self.imported: list[tuple[uuid.UUID, str]] = []

    async def __call__(
        self, relay: RelayServer, cipher: object, operation: str, payload: dict | None = None
    ) -> dict[str, Any]:
        assert operation in agent_client.OPERATIONS, operation
        self.calls.append(operation)
        payload = payload or {}
        if relay.id in self.down:
            raise AgentError("Agent 连接失败（ConnectError）")
        if operation == "ping":
            return {"success": True, "workspace_probe": 1, "session_transfer": 1}
        if operation == STATUS:
            self.asked.append((relay.id, payload))
            if isinstance(self.status, Exception):
                raise self.status
            if self.status is not None:
                return {"success": True, **self.status}

            def pick(allowed: set[uuid.UUID] | None) -> list[str]:
                return [
                    s for s in payload["sessions"] if allowed is None or uuid.UUID(s) in allowed
                ]

            return {
                "success": True,
                "current": pick(self.current),
                "available": pick(self.available),
            }
        if operation == "session-export":
            listed = [
                {"session": str(sid), "area": "project", "path": f"{sid}.jsonl", "size": len(data)}
                for sid, data in self.files.items()
                if str(sid) in payload["sessions"]
            ]
            return {"success": True, "files": [{**item, "hash": "h"} for item in listed]}
        if operation == "session-read":
            data = self.files[uuid.UUID(payload["path"].removesuffix(".jsonl"))]
            return {"success": True, "data": base64.b64encode(data).decode(), "hash": "h"}
        if operation == "session-import":
            self.imported.append((relay.id, payload["path"]))
            return {"success": True}
        if self.fail is not None:
            raise self.fail
        return {"success": True, "found": self.found}


async def declare(session: AsyncSession, relay: RelayServer, backend: str = "claude") -> None:
    node = await session.get(RuntimeNode, relay.runtime_node_id)
    assert node is not None
    declared = {"installed": True, "login": "ready", **(node.capabilities.get(backend) or {})}
    node.capabilities = {
        **node.capabilities,
        backend: {**declared, state_mirror.RUNTIME_CAPABILITY: True},
    }


async def scene(  # type: ignore[no-untyped-def]
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, *, provider: str = "claude", **agent
):
    """员工在 node-1 的 Claude 上；另一台节点上有一个 `provider` 的实例。开关开着，两头的节点都
    声明了能镜像会话状态。返回（员工，当前实例，目标实例，假节点）。"""
    bot, old, _ = await seed_bot(session)
    target = await add_node_relay(session, name="node-2", provider=provider)
    await declare(session, old)
    await declare(session, target, provider)
    session.add(Setting(key=state_mirror.SETTING_KEY, value="on"))
    await session.commit()
    nodes = Nodes(**agent)
    monkeypatch.setattr(workspace_transfer, "call_agent", nodes)
    return bot, old, target, nodes


async def ready(session: AsyncSession, bot: Bot, target: RelayServer | None, **kw: Any):  # type: ignore[no-untyped-def]
    from coreman.core.bots import rebind

    return await rebind.ready(
        session, bot=bot, target=target, requested=kw.get("requested"), cipher=None
    )


async def chat(
    session: AsyncSession, bot: Bot, key: str, *, backend: str = "claude", mirrored: bool = True
) -> uuid.UUID:
    """一个会话；`mirrored` 时平台记着它最近一轮由节点确认做了状态镜像。"""
    info = await sessions.get_or_create(
        session,
        bot_id=bot.id,
        session_key=key,
        backend=backend,
        ttl_hours=72,
        speaker_user_id=None,
    )
    if mirrored:
        await sessions.note_state_mirror(
            session,
            bot_id=bot.id,
            session_key=key,
            relay_session_id=info.relay_session_id,
            mirrored=True,
        )
    await session.commit()
    return info.relay_session_id


async def test_ready_when_the_other_node_sees_the_same_directory(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coreman.core.bots import rebind

    bot, old, target, nodes = await scene(db_session, monkeypatch)

    found = await ready(db_session, bot, target)

    assert found == rebind.Ready(old.id, bot.working_dir, bot.working_dir)
    # 现场探测了一次，结论记了下来（排候选时据此分层）。没有会话可问，就不问节点镜像的事。
    assert nodes.calls == PROBE
    await db_session.commit()
    assert await node_links.shared_with(db_session, old.runtime_node_id) == {target.runtime_node_id}


async def test_recorded_link_is_never_trusted_the_directory_is_probed_every_time(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, old, target, nodes = await scene(db_session, monkeypatch, found=False)
    assert old.runtime_node_id is not None and target.runtime_node_id is not None
    await node_links.record(
        db_session, old.runtime_node_id, target.runtime_node_id, True, datetime.now(UTC)
    )
    await chat(db_session, bot, "u1")

    assert await ready(db_session, bot, target) is None

    # 记录里说是同一份，现场探测说不是：以探测为准，把记录改过来，也不再问镜像的事。
    assert nodes.calls == PROBE
    await db_session.commit()
    assert await node_links.shared_with(db_session, old.runtime_node_id) == set()


@pytest.mark.parametrize("problem", ["error", "old-node"])
async def test_probe_that_cannot_answer_means_no_rebind(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, problem: str
) -> None:
    bot, _, target, nodes = await scene(
        db_session, monkeypatch, fail=AgentError("Agent 未完成操作", code="operation_failed")
    )
    if problem == "old-node":

        async def legacy(relay, cipher, operation, payload=None):  # type: ignore[no-untyped-def]
            nodes.calls.append(operation)
            return {"success": True}

        monkeypatch.setattr(workspace_transfer, "call_agent", legacy)

    # 不抛错：调用方照原来的流程换，那边会自己再探测并报出原因。
    assert await ready(db_session, bot, target) is None
    assert nodes.calls == (["ping"] if problem == "old-node" else [*PROBE[:3]])


@pytest.mark.parametrize(
    "case", ["setting", "source", "target", "assistant", "busy", "unbound", "same", "none"]
)
async def test_no_rebind_and_no_node_call_when_a_condition_is_missing(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    from coreman.core.bots import rebind

    bot, old, target, nodes = await scene(db_session, monkeypatch)
    aim: RelayServer | None = target
    if case == "setting":
        row = await db_session.get(Setting, state_mirror.SETTING_KEY)
        assert row is not None
        row.value = "off"
    elif case in ("source", "target"):
        node = await db_session.get(
            RuntimeNode, (old if case == "source" else target).runtime_node_id
        )
        assert node is not None
        node.capabilities = {
            **node.capabilities,
            "claude": {"installed": True, "login": "ready"},
        }
    elif case == "assistant":
        # 个人助理的目录在沙箱里，不做状态镜像。
        monkeypatch.setattr(rebind, "is_assistant", lambda _bot: True)
    elif case == "busy":
        # 已经有工作目录操作在进行：交给原来的流程去拒绝或接手。
        bot.workspace_state = "migrating"
    elif case == "unbound":
        bot.relay_server_id = None
    elif case == "same":
        # 换到当前这台（只换模型）：不是换运行时。
        aim = old
    else:
        aim = None
    await db_session.flush()

    assert await ready(db_session, bot, aim) is None
    assert nodes.calls == []


@pytest.mark.parametrize("pair", ["claude-codex", "opencode", "antigravity"])
async def test_only_claude_to_claude_and_codex_to_codex_qualify(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, pair: str
) -> None:
    provider = "codex" if pair == "claude-codex" else pair
    bot, old, target, nodes = await scene(db_session, monkeypatch, provider=provider)
    if pair != "claude-codex":
        # 两头是同一种 AI，节点（不该、但假设）也都为它报了能力位：OpenCode 的镜像比不出是不是
        # 最新的，Antigravity 不镜像，平台都不认。
        bot.model = f"{provider}/demo-model"
        old.model_provider = provider
        await declare(db_session, old, provider)
    await db_session.commit()

    assert await ready(db_session, bot, target) is None
    assert nodes.calls == []


async def test_another_instance_on_the_same_node_is_not_a_rebind(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, old, _, nodes = await scene(db_session, monkeypatch)
    node = await db_session.get(RuntimeNode, old.runtime_node_id)
    assert node is not None
    # 同一台节点上同一种 AI 的两个实例用的是同一份原生会话：没有「接过来」可言，照原来的流程。
    twin = await add_node_relay(db_session, name="twin", node=node)
    await db_session.commit()

    assert await ready(db_session, bot, twin) is None
    assert nodes.calls == []


async def test_planned_path_computes_the_directory_without_taking_the_workspace_lock(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, _, target, _ = await scene(db_session, monkeypatch)
    node = await db_session.get(RuntimeNode, target.runtime_node_id)
    assert node is not None
    key = f"workspace:{node.id}"
    lock = text("SELECT pg_try_advisory_xact_lock(hashtextextended(:key, 0))")

    async def free() -> bool:
        async with make_session_factory(db_engine)() as other:
            return bool(await other.scalar(lock, {"key": key}))

    path = await workspace_transfer.planned_path(db_session, bot, target)
    assert path == bot.working_dir and await free()
    # 格式不对的目录照旧被拒。
    with pytest.raises(workspace_transfer.ApiError):
        await workspace_transfer.planned_path(db_session, bot, target, "relative/path")
    # target_path 照旧：同一个路径，并且占住目标节点的目录锁直到事务结束。
    assert await workspace_transfer.target_path(db_session, bot, target) == path
    assert not await free()


async def test_sessions_both_nodes_vouch_for_are_confirmed_before_the_rebind(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, old, target, nodes = await scene(db_session, monkeypatch)
    kept = await chat(db_session, bot, "kept")
    await chat(db_session, bot, "plain", mirrored=False)
    working = await chat(db_session, bot, "working")
    waiting = await chat(db_session, bot, "waiting")
    await chat(db_session, bot, "other-backend", backend="codex")
    # working：这个会话此刻有任务在手上。waiting：原生记录还在更早的一个实例上，没接过来。
    db_session.add(
        Task(bot_id=bot.id, kind="chat", status="running", session_key="working", payload={})
    )
    await sessions.mark_rebound(
        db_session, bot.id, relay_sessions={waiting}, relay_id=uuid.uuid4(), directory="/data/x"
    )
    await db_session.commit()
    row = await db_session.get(ChatSession, (bot.id, "kept"), populate_existing=True)
    assert row is not None

    found = await ready(db_session, bot, target)

    # 只问了一个：平台记着做过镜像、此刻闲着、原生记录就在当前实例上的那个。两头各问一次，
    # 各自按自己那边的目录问。
    assert nodes.calls == [*PROBE, STATUS, STATUS]
    assert nodes.asked == [
        (old.id, {"working_dir": bot.working_dir, "bot_id": str(bot.id), "sessions": [str(kept)]}),
        (
            target.id,
            {"working_dir": bot.working_dir, "bot_id": str(bot.id), "sessions": [str(kept)]},
        ),
    ]
    assert found is not None and found.confirmed == {kept: row.last_active_at}
    assert working not in found.confirmed


@pytest.mark.parametrize("doubt", ["source", "target"])
async def test_a_session_is_confirmed_only_when_both_nodes_agree(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, doubt: str
) -> None:
    bot, _, target, nodes = await scene(db_session, monkeypatch)
    one, two = await chat(db_session, bot, "u1"), await chat(db_session, bot, "u2")
    # 源节点说 u2 的镜像与它的原生文件不一致，或目标节点说 u2 的镜像它打不开。
    if doubt == "source":
        nodes.current = {one}
    else:
        nodes.available = {one}

    found = await ready(db_session, bot, target)

    assert found is not None and set(found.confirmed) == {one}
    # 目标节点只被问到源节点认可的那些。
    asked = [payload["sessions"] for _, payload in nodes.asked]
    assert asked[0] == sorted([str(one), str(two)])
    assert asked[1] == ([str(one)] if doubt == "source" else sorted([str(one), str(two)]))


async def test_only_the_most_recently_active_sessions_are_asked_when_there_are_too_many(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coreman.core.bots import rebind

    bot, _, target, nodes = await scene(db_session, monkeypatch)
    older, newer = await chat(db_session, bot, "u1"), await chat(db_session, bot, "u2")
    row = await db_session.get(ChatSession, (bot.id, "u1"), populate_existing=True)
    assert row is not None
    row.last_active_at = datetime.now(UTC) - timedelta(hours=1)
    await db_session.commit()
    # 节点一次只答有限个会话：超出的不问，留到各自的第一轮再接。
    monkeypatch.setattr(rebind, "CONFIRM_MAX", 1)

    found = await ready(db_session, bot, target)

    assert found is not None and set(found.confirmed) == {newer}
    assert [payload["sessions"] for _, payload in nodes.asked] == [[str(newer)]] * 2
    assert older not in found.confirmed


async def test_nodes_are_not_asked_while_a_turn_is_running_on_the_old_instance(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, old, target, nodes = await scene(db_session, monkeypatch)
    await chat(db_session, bot, "idle")
    # 别的会话有一轮正在原实例上跑：节点要等这个目录空闲才答，会占住它的操作锁，所以不问。
    db_session.add(
        ChatLog(
            bot_id=bot.id,
            bot_key=bot.bot_key,
            platform=bot.platform,
            chat_type="single",
            session_key="elsewhere",
            relay_session_id=uuid.uuid4(),
            relay_server_id=old.id,
            message_type="text",
            status="running",
            request_at=datetime.now(UTC),
        )
    )
    await db_session.commit()

    found = await ready(db_session, bot, target)

    # 照样可以只改绑定，只是一个会话都没有事先确认：留到各自的第一轮再接。
    assert found is not None and found.confirmed == {}
    assert nodes.calls == PROBE


@pytest.mark.parametrize("problem", ["error", "timeout", "malformed", "none-current"])
async def test_status_that_cannot_answer_leaves_every_session_unconfirmed(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, problem: str
) -> None:
    answers: dict[str, Any] = {
        "error": AgentError("Agent 未完成操作", code="operation_failed"),
        "timeout": TimeoutError(),
        "malformed": {"current": "all of them", "available": None},
        "none-current": {"current": [], "available": []},
    }
    bot, _, target, nodes = await scene(db_session, monkeypatch, status=answers[problem])
    await chat(db_session, bot, "u1")

    found = await ready(db_session, bot, target)

    # 问不到不影响「能不能只改绑定」的结论，只是没有会话算确认过；源节点答不上就不再问目标。
    assert found is not None and found.confirmed == {}
    assert nodes.calls == [*PROBE, STATUS]


async def test_readiness_check_holds_no_lock_on_the_employee(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, _, target, nodes = await scene(db_session, monkeypatch)
    await chat(db_session, bot, "u1")
    locked: list[bool] = []

    async def watching(relay, cipher, operation, payload=None):  # type: ignore[no-untyped-def]
        # 连节点的这段时间里，员工这一行必须没被锁住（别的轮次照常开）。
        async with make_session_factory(db_engine)() as other:
            try:
                await other.execute(
                    text("SELECT id FROM bots WHERE id = :id FOR UPDATE NOWAIT"), {"id": bot.id}
                )
                locked.append(False)
            except DBAPIError:
                locked.append(True)
        return await nodes(relay, cipher, operation, payload)

    monkeypatch.setattr(workspace_transfer, "call_agent", watching)
    assert await ready(db_session, bot, target) is not None
    assert locked == [False] * 7
```

- [ ] **Step 2: 跑测试确认失败**

Run: `uv run pytest tests/integration/test_rebind.py -q`
Expected: 27 个全部 FAIL，失败在用例里面：`ImportError: cannot import name 'rebind' from 'coreman.core.bots'`，以及 `test_planned_path_…` 的 `AttributeError: module 'coreman.core.bots.workspace_transfer' has no attribute 'planned_path'`。（不是收集阶段报错：文件本身能导入。）

- [ ] **Step 3: 节点有没有声明能力**

`request_field` 里那段相同的判断是第 3a 期写的，不要动它。

追加到 `coreman/core/runtime_nodes/state_mirror.py` 末尾：

```python
def node_capable(node: RuntimeNode | None, backend: str) -> bool:
    """这台节点上的这种后端有没有声明能镜像会话状态（心跳里的 `state_mirror_v1`）。"""
    capability = ((node.capabilities if node else None) or {}).get(backend) or {}
    return isinstance(capability, dict) and capability.get(RUNTIME_CAPABILITY) is True
```

- [ ] **Step 4: 把「算出目录」从「占用目录」里拆出来**

`reserve_workspace` 会取目标节点的目录锁并一直持有到事务结束，连节点之前不能取它。`planned_path` 的函数体就是原来的前半段，一字未改；`target_path` 的结果和以前一样。

`coreman/core/bots/workspace_transfer.py`，把

```python
async def target_path(
    session: AsyncSession,
    bot: Bot,
    target: RelayServer,
    requested: str | None = None,
) -> str:
    node = await session.get(RuntimeNode, target.runtime_node_id)
    if node is None:
        raise ApiError(422, 422, "目标运行时未注册")
    relative = PurePosixPath(bot.bot_key)
    old = await session.get(RelayServer, bot.relay_server_id) if bot.relay_server_id else None
    source = await session.get(RuntimeNode, old.runtime_node_id) if old else None
    if source and PurePosixPath(bot.working_dir).is_relative_to(source.workspace_root):
        relative = PurePosixPath(bot.working_dir).relative_to(source.workspace_root)
    value = requested or str(PurePosixPath(node.workspace_root) / relative)
    path = PurePosixPath(value)
    if not path.is_absolute() or ".." in path.parts or "\x00" in value:
        raise ApiError(422, 422, "目标目录须为无上级跳转的绝对路径")
    await reserve_workspace(session, target.id, str(path), bot_id=bot.id)
    return str(path)
```

改成：

```python
async def planned_path(
    session: AsyncSession,
    bot: Bot,
    target: RelayServer,
    requested: str | None = None,
) -> str:
    """换到 `target` 时落在哪个目录：只算路径、做格式校验，不占用目录，也不取任何锁。"""
    node = await session.get(RuntimeNode, target.runtime_node_id)
    if node is None:
        raise ApiError(422, 422, "目标运行时未注册")
    relative = PurePosixPath(bot.bot_key)
    old = await session.get(RelayServer, bot.relay_server_id) if bot.relay_server_id else None
    source = await session.get(RuntimeNode, old.runtime_node_id) if old else None
    if source and PurePosixPath(bot.working_dir).is_relative_to(source.workspace_root):
        relative = PurePosixPath(bot.working_dir).relative_to(source.workspace_root)
    value = requested or str(PurePosixPath(node.workspace_root) / relative)
    path = PurePosixPath(value)
    if not path.is_absolute() or ".." in path.parts or "\x00" in value:
        raise ApiError(422, 422, "目标目录须为无上级跳转的绝对路径")
    return str(path)


async def target_path(
    session: AsyncSession,
    bot: Bot,
    target: RelayServer,
    requested: str | None = None,
) -> str:
    path = await planned_path(session, bot, target, requested)
    await reserve_workspace(session, target.id, path, bot_id=bot.id)
    return path
```

- [ ] **Step 5: 问两头节点、哪些会话键有任务在手上、有没有轮次正在某个实例上跑**

`mirrored_on_both` 与 `copy_sessions` 里「不用逐个搬」用的是同一条判断（源节点 `current`、目标节点 `available`），放在同一个文件里、用同一个 `call_agent`（测试替换的就是它）。`copy_sessions` 本身这个任务不动。

在 `copy_session_files` 之前加：

`coreman/core/bots/workspace_transfer.py`，把

```python
async def copy_session_files(
```

改成：

```python
async def mirrored_on_both(
    bot: Bot,
    source: RelayServer,
    target: RelayServer,
    source_dir: str,
    target_dir: str,
    wanted: set[uuid.UUID],
    cipher: Cipher | None,
) -> set[uuid.UUID]:
    """`wanted` 里两头节点都认可镜像的会话：源节点说镜像与它的原生文件一致、镜像本身完好
    （current），目标节点说这份镜像它打得开、恢复不会被拒（available）。与换机时「不用逐个搬」
    用的是同一条判断。哪一头回得不像样都算一个也没有；连不上抛 `AgentError`。"""
    ids = sorted(str(sid) for sid in wanted)
    if not ids:
        return set()
    status = await call_agent(
        source,
        cipher,
        "session-mirror-status",
        {"working_dir": source_dir, "bot_id": str(bot.id), "sessions": ids},
    )
    current = status.get("current")
    if not isinstance(current, list):
        return set()
    candidates = [sid for sid in ids if sid in current]
    if not candidates:
        return set()
    answer = await call_agent(
        target,
        cipher,
        "session-mirror-status",
        {"working_dir": target_dir, "bot_id": str(bot.id), "sessions": candidates},
    )
    readable = answer.get("available")
    if not isinstance(readable, list):
        return set()
    return {uuid.UUID(sid) for sid in candidates if sid in readable}


async def copy_session_files(
```

在 `open_for_session` 之前加：

`coreman/core/bus/tasks.py`，把

```python
async def open_for_session(
```

改成：

```python
async def active_session_keys(session: AsyncSession, bot_id: uuid.UUID) -> set[str]:
    """这位员工此刻有任务在手上（已认领或执行中）的会话键。只取会话键，不碰任务内容。"""
    rows = await session.scalars(
        select(Task.session_key)
        .where(Task.bot_id == bot_id, Task.status.in_(ACTIVE), Task.session_key.is_not(None))
        .distinct()
    )
    return {key for key in rows if key is not None}


async def open_for_session(
```

在 `finish_turn` 之前加：

`coreman/core/chat/chat_logs.py`，把

```python
async def finish_turn(session: AsyncSession, entry: ChatLogEntry) -> bool:
```

改成：

```python
async def running_on(session: AsyncSession, bot_id: uuid.UUID, relay_id: uuid.UUID) -> bool:
    """这位员工有没有哪一轮此刻正在这个实例上跑（开流时写下的进行中记录）。只是提示：开流时
    记录没写成的轮次看不到。"""
    found = await session.scalar(
        select(ChatLog.id)
        .where(
            ChatLog.bot_id == bot_id,
            ChatLog.relay_server_id == relay_id,
            ChatLog.status == CHAT_LOG_RUNNING,
        )
        .limit(1)
    )
    return found is not None


async def finish_turn(session: AsyncSession, entry: ChatLogEntry) -> bool:
```

这两个查询只取 `Task.session_key`、`ChatLog.id`，不是内容列，也不是整行：`tests/unit/test_assistant_sealed_ledger.py` 的台账不用改。

- [ ] **Step 6: 条件、现场确认、改绑前的当场确认**

模块开头的说明讲的是整个设计，其中 `catch_up`、`sessions.mark_rebound` 的用法由任务 3、4 加上；这个任务只写到 `ready`。

新建 `coreman/core/bots/rebind.py`：

```python
"""只改绑定的切换：目标实例看得到员工的同一份工作目录、会话状态又镜像在这份目录里时，换运行时
不隔离、不等手上这一轮、不搬文件，只把员工改绑到目标实例。

条件（缺一条就照原来的流程换，见 `switch_relay`）：

- 设置项 `session_state_mirror` 为 `on`；
- 不是个人助理（它的目录在沙箱里，不做状态镜像）；
- 目标与当前实例是同一种 AI，而且是节点能把原生会话换到另一台上续的那两种（Claude、Codex）。
  OpenCode 的镜像比不出是不是最新的、Antigravity 不镜像，它们都照原来的流程换；
- 目标在另一台节点上，两头的节点都对这种 AI 声明了 `state_mirror_v1`；
- 目标看得到同一份目录：每次都现场探测。`runtime_node_links` 里记的只用来排候选的先后。

会话怎么带过去（规则与原来的流程在同一份目录上换时一样，只是不靠隔离来保证会话是静止的）：

- 改绑之前，平台记着最近一轮做过镜像、此刻又没有任务在手上的会话，问两头节点：源节点说镜像与
  它的原生文件一致，目标节点说它打得开，这样的会话直接续用（`Ready.confirmed`），目标实例开轮前
  从镜像恢复。带锁改绑时再核对一遍：确认之后又开过轮的不算。
- 其余的会话也原样留着，但记下「原生记录还在上一个实例上」（`sessions.mark_rebound`）。它在新
  实例上的第一轮开轮前（这时平台按会话串行，没有别的轮次在写它）再接过来，见 `catch_up`。
- 接不过来的（上一个实例连不上、太大、它的后台任务还在写这个会话）换新会话、首轮带上原对话。

手上还在跑的轮次留在原实例上跑完；还在后台阶段的会话不关。
"""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.assistants.records import is_assistant
from coreman.core.bots import workspace_transfer
from coreman.core.bus import tasks
from coreman.core.chat import chat_logs, sessions
from coreman.core.crypto import Cipher
from coreman.core.db.models import Bot, ChatSession, RelayServer, RuntimeNode
from coreman.core.errors import ApiError
from coreman.core.logging import get_logger
from coreman.core.relay import node_links
from coreman.core.relay.agent_client import AgentError
from coreman.core.runtime_nodes import state_mirror
from coreman.core.timeutils import utcnow

log = get_logger(__name__)

# 现场探测「是不是同一份目录」最多等这么久；等不到就照原来的流程换。
PROBE_SECONDS = 20.0
# 改绑之前问两头节点「镜像能不能直接用」最多等这么久；等不到就一个都不算确认过，各会话留到
# 自己的第一轮再接。
CONFIRM_SECONDS = 10.0
# 一次最多问这么多个会话（节点一次最多答 500 个），按最近活跃的取。
CONFIRM_MAX = 500
# 只对这两种 AI 只改绑定：节点比得出它们的镜像是不是与原生文件一致。OpenCode 比不出（从不报
# current），Antigravity 不镜像；即使哪台节点为它们报了能力位也不认。
BACKENDS = ("claude", "codex")


@dataclass(frozen=True)
class Ready:
    """动手之前（不持有任何锁时）确认过的事实：从哪个实例、哪个目录换，换过去落在哪个目录；
    `confirmed` 是两头节点都认可镜像的 relay 会话，值是确认之前各自的活跃时间（带锁改绑时
    核对：之后又开过轮的不算）。"""

    source_relay_id: uuid.UUID
    source_dir: str
    directory: str
    confirmed: dict[uuid.UUID, datetime] = field(default_factory=dict)


def matches(
    bot: Bot,
    old: RelayServer,
    here: RuntimeNode | None,
    target: RelayServer,
    there: RuntimeNode | None,
) -> bool:
    """不看开关、不看目录的那几条：不是个人助理，同一种 AI 且在 `BACKENDS` 里，在另一台节点上，
    两头节点都声明了状态镜像。排候选时用它做「只改绑定」的提示，动手前还会带锁再看一遍。"""
    if is_assistant(bot) or old.id == target.id:
        return False
    provider = old.model_provider
    if provider not in BACKENDS or target.model_provider != provider:
        return False
    if here is None or there is None or here.id == there.id:
        return False
    return state_mirror.node_capable(here, provider) and state_mirror.node_capable(there, provider)


async def qualifies(session: AsyncSession, bot: Bot, old: RelayServer, target: RelayServer) -> bool:
    """只改绑定的条件里不用连节点的那几条，读的都是库里此刻的值。开关关着时只读一行设置。"""
    if not await state_mirror.enabled(session):
        return False
    if old.runtime_node_id is None or target.runtime_node_id is None:
        return False
    here = await session.get(RuntimeNode, old.runtime_node_id, populate_existing=True)
    there = await session.get(RuntimeNode, target.runtime_node_id, populate_existing=True)
    return matches(bot, old, here, target, there)


async def confirm(
    session: AsyncSession,
    bot: Bot,
    old: RelayServer,
    target: RelayServer,
    directory: str,
    cipher: Cipher | None,
) -> dict[uuid.UUID, datetime]:
    """改绑之前就能确认「目标实例开轮前从镜像恢复得出来」的会话，以及确认之前各自的活跃时间。

    只问这样的会话：平台记着它最近一轮由节点确认做了镜像；此刻没有任务在手上；没有记着原生
    记录还在更早一个实例上。员工有轮次正在原实例上跑时不问（节点要等这个目录空闲才答，会占住
    它的操作锁半分钟）。问不到、超时都当作一个也没确认：这些会话留到各自的第一轮再接。
    """
    provider = old.model_provider
    acknowledged = await state_mirror.mirrored_sessions(session, bot.id, provider)
    if not acknowledged:
        return {}
    busy = await tasks.active_session_keys(session, bot.id)
    rows = await session.scalars(
        select(ChatSession)
        .where(ChatSession.bot_id == bot.id, ChatSession.backend == provider)
        .order_by(ChatSession.last_active_at.desc())
        .execution_options(populate_existing=True)
    )
    stamps = {
        row.relay_session_id: row.last_active_at
        for row in rows
        if row.relay_session_id in acknowledged
        and row.session_key not in busy
        and sessions.rebound_of(row) is None
    }
    stamps = dict(list(stamps.items())[:CONFIRM_MAX])
    if not stamps or await chat_logs.running_on(session, bot.id, old.id):
        return {}
    try:
        async with asyncio.timeout(CONFIRM_SECONDS):
            both = await workspace_transfer.mirrored_on_both(
                bot, old, target, bot.working_dir, directory, set(stamps), cipher
            )
    except (AgentError, ApiError, TimeoutError, ValueError) as exc:
        log.info("rebind_confirm_failed", bot_id=str(bot.id), error=type(exc).__name__)
        return {}
    return {sid: stamps[sid] for sid in both}


async def ready(
    session: AsyncSession,
    *,
    bot: Bot,
    target: RelayServer | None,
    requested: str | None,
    cipher: Cipher | None,
) -> Ready | None:
    """这次切换能不能只改绑定。能就返回确认过的事实；不能返回 None，调用方照原来的流程换。

    不取任何锁。现场探测一次是不是同一份目录（两台节点各一次 ping，再建、查、删一个探测文件）；
    探测出错、超时、节点太旧都按「不能」算，原来的流程会自己再探测并报错。是同一份目录时再问
    两头节点哪些会话的镜像可以直接用（见 `confirm`；问不到不影响结论）。对节点只读、只动探测
    文件：这一步在切换的权限校验之前，不能往目标节点上写员工的东西。
    """
    if (
        target is None
        or bot.relay_server_id is None
        or target.id == bot.relay_server_id
        or bot.workspace_state != "ready"
    ):
        return None
    old = await session.get(RelayServer, bot.relay_server_id)
    if old is None or not await qualifies(session, bot, old, target):
        return None
    try:
        directory = await workspace_transfer.planned_path(session, bot, target, requested)
    except ApiError:
        return None
    try:
        async with asyncio.timeout(PROBE_SECONDS):
            same = await workspace_transfer.shared_directory(bot, old, target, directory, cipher)
    except (AgentError, ApiError, TimeoutError) as exc:
        log.info("rebind_probe_failed", bot_id=str(bot.id), error=type(exc).__name__)
        return None
    assert old.runtime_node_id is not None and target.runtime_node_id is not None
    try:
        # 记下这两台节点是不是同一份目录：自动切换排候选时据此分层。
        async with session.begin_nested():
            await node_links.record(
                session, old.runtime_node_id, target.runtime_node_id, same, utcnow()
            )
    except Exception:  # noqa: BLE001 记不上不影响这次切换
        log.warning("runtime_node_link_not_recorded", exc_info=True)
    if not same:
        return None
    confirmed = await confirm(session, bot, old, target, directory, cipher)
    return Ready(old.id, bot.working_dir, directory, confirmed)
```

几处容易写错的地方：

- `qualifies` 先读开关：开关关着时只多读一行设置，别的什么都不查。读节点用 `populate_existing=True`，因为调用方会在锁住员工之后再调一次，要读到库里此刻的能力位。
- `ready` 里所有「不行」都返回 `None`，不抛错：调用方接着走原来的切换流程，那边会自己校验、探测并报出原因。
- `confirm` 的顺序不能换：**先**读「哪些会话键有任务在手上」和各会话的活跃时间，**再**问节点。返回值里带的是问之前的活跃时间；任务 4 带锁改绑时拿它核对「确认之后有没有再开过轮」。先问节点再读时间，就核对不出问的过程中开的那一轮了。
- `confirm` 问不到（节点报错、超时、回得不像样）只是返回空：不影响「能不能只改绑定」，那些会话留到各自的第一轮再接（任务 3）。数据库出错照常往上抛。
- 探测结论记进 `runtime_node_links` 用保存点（`begin_nested`）：记不上不影响这次切换。提交由调用方做。
- 这个文件里不要引用 `Task`、`ChatLog`、`OutboxItem` 这些内容表的模型；要查它们就用上面加的两个小函数。

- [ ] **Step 7: 跑测试确认通过**

Run: `uv run pytest tests/integration/test_rebind.py -q`
Expected: 全部 PASS（27 个）。

- [ ] **Step 8: 回归**

Run: `uv run pytest tests/unit/test_assistant_sealed_ledger.py tests/integration/test_state_mirror_platform.py tests/api/test_workspace_migration.py tests/api/test_bots_extra.py tests/integration/test_switch_jobs.py -q`
Expected: 全部 PASS，不需要改任何已有断言（`target_path` 的行为没有变）。

- [ ] **Step 9: 静态检查**

Run: `uv run ruff check coreman tests/integration/test_rebind.py && uv run ruff format --check coreman tests/integration/test_rebind.py && uv run mypy coreman`

- [ ] **Step 10: Commit**

```bash
git add coreman/core/bots/rebind.py coreman/core/runtime_nodes/state_mirror.py coreman/core/bots/workspace_transfer.py coreman/core/bus/tasks.py coreman/core/chat/chat_logs.py tests/integration/test_rebind.py
# 标题：feat(runtime): 判断一次切换能不能只改绑定，动手前现场确认目录和哪些会话的镜像可以直接用
git commit -F <提交信息文件>
```

---

### Task 3: 平台——改绑之后的第一轮，把会话的原生记录接过来

只改绑定不搬会话，也不等手上的轮次，所以改绑之后有些会话的原生记录还在上一个实例上（任务 1 的记号；
任务 4 才开始写它）。这个任务让这样的会话在新实例上的**第一轮开轮前**被接过来，接不过来就退回文字续接。
它先落地，下一个任务再让只改绑定生效；在那之前记号只出现在测试里。

三块：

1. `rebind.catch_up`：不持锁，把一个会话接过来。平台记着它做过镜像、开关开着、原实例上又没有这位员工的
   轮次在跑时，问两头节点，都认可镜像就不用搬；否则用 `copy_sessions` 照原来的方式搬这一个会话的文件
   （给 `copy_sessions` 加 `only`、`budget` 两个参数）。最多 45 秒。
2. 开流（`OpenStage`）：`_settle_rebound` 在拿到这一轮的会话之后看有没有记号。没有就直接返回（不查库、不连
   节点）。有的话——员工又换回了那个实例就去掉记号；后台任务还在那个实例上写这个会话就换新会话；否则
   第一次抛 `ReboundPending`（这里持有员工行锁，不能连节点），第二次按接手的结果办。
3. 处理器：`_open_turn` 接住 `ReboundPending`——这时开流的事务已经回滚——调 `catch_up`，把结果记在
   `TaskContext` 上，再开一次。一轮最多重开一次。

后台阶段：只改绑定不关后台阶段（Claude 的后台任务），那个进程留在原实例上跑完，观察与控制本来就按那一段
自己记的实例走（`BackgroundRun.relay_server_id`，本任务有一个用例钉住这一点）。但那个进程还在写它的原生
会话，本人的下一条消息不能在新实例上续这个会话，也不能把它「接过来」——所以这种情况直接换新会话。

**Files:**
- Modify: `coreman/core/bots/workspace_transfer.py`（`copy_sessions`）
- Modify: `coreman/core/bots/rebind.py`（import、常量、文件末尾加 `catch_up`）
- Modify: `coreman/runtime/worker/context.py`（`TaskContext` 两个字段）
- Modify: `coreman/runtime/worker/chat/opening.py`（`ReboundPending`、`_open` 里两处、`_settle_rebound`、`_session_info` 里两处）
- Modify: `coreman/runtime/worker/chat/handler.py`（import、`_prepare` 里一处、新增 `_open_turn`）
- Test: `tests/integration/test_rebind.py`（追加）、`tests/integration/test_rebind_turns.py`（新）、`tests/integration/test_background_runs.py`（追加）、`tests/integration/test_bot_collaboration.py`（追加）、`tests/api/test_workspace_migration.py`（追加）

**Interfaces:**
- Consumes（任务 1）：`sessions.Rebound`、`SessionInfo.rebound_from`、`sessions.rebound_of` / `rebound_for` / `mark_rebound` / `settle_rebound` / `detach`。
- Consumes（任务 2）：`workspace_transfer.mirrored_on_both(...)`、`chat_logs.running_on(...)`、`rebind.BACKENDS`；`tests/integration/test_rebind.py` 的 `Nodes`、`scene`、`chat`、`STATUS`。
- Consumes（已有）：`workspace_transfer.copy_sessions(session, bot, source, target, source_dir, target_dir, cipher, progress=None, *, mirror_visible=False, carried=None) -> set[uuid.UUID]`（内部吞掉节点错误与超时，返回搬成的会话）；`background_runs.running_for(session, bot_id, session_key)`；`OpenStage._open` 开头对员工行的 `FOR UPDATE`；`state_mirror.enabled` / `mirrored_sessions`。
- Consumes（第 3a 期测试助手）：`tests/api/test_workspace_migration.py` 的 `_real_agents(db_session, tmp_path, monkeypatch, shared=True)`（两台节点的项目主目录是同一个目录，平台对节点的调用直接落到两个真实的节点 Agent 上，`seen` 记下每次调用，并断言操作已登记）、`_mirrored_claude_session(db_session, bot, agent, key="u1", *, mirror=True)`、`_turn_on_state_mirror(db_session)`；`tests/integration/test_state_mirror_platform.py` 的 `mirrored_scenario(monkeypatch, acknowledged=...)`。
- Produces: `copy_sessions(..., only: set[uuid.UUID] | None = None, budget: float = SESSION_COPY_TIMEOUT)`——`only` 给了就只搬这几个 relay 会话、不读库；不给时行为与以前逐字相同。
- Produces: `rebind.CATCH_UP_SECONDS = 45.0`；`async rebind.catch_up(factory, cipher, *, bot_id, relay_session_id, origin: sessions.Rebound, target_relay_id) -> bool`（接到了返回 True；不抛节点错误）。
- Produces: `TaskContext.rebound_result: tuple[uuid.UUID, uuid.UUID, uuid.UUID, bool] | None = None`（relay 会话、原实例、接到的实例、接没接到）；`TaskContext.rebound_tried: bool = False`。
- Produces: `opening.ReboundPending(relay_session_id, origin, relay_id)`；`OpenStage._settle_rebound(session, ctx, intake, info, session_key=None) -> SessionInfo`；`ChatTaskHandler._open_turn(ctx, intake, relay, started) -> Prepared`。
- Produces（测试助手，任务 4、6、7 还要用）：`tests/integration/test_rebind.py` 的 `rebound`、`COPY`；`tests/api/test_workspace_migration.py` 的 `_declare_state_mirror`、`_acknowledged`、`_rebind_scene`、`_catch_up`、`COPY_ONE_SESSION`。

- [ ] **Step 1: 写失败的测试**

五个文件。第一个接在任务 2 的文件后面（`scene`、`chat`、`Nodes`、`STATUS` 等都是那个文件里已有的）：

追加到 `tests/integration/test_rebind.py` 末尾：

```python
# ---- 改绑之后：会话在新实例上的第一轮开轮前，把它的原生记录接过来 ----

COPY = ["ping", "ping", "session-export", "session-read", "session-import"]


async def rebound(
    session: AsyncSession, bot: Bot, old: RelayServer, target: RelayServer, *sids: uuid.UUID
) -> sessions.Rebound:
    """员工已被只改绑定到 `target`；这些会话的原生记录还在 `old` 上。"""
    origin = sessions.Rebound(old.id, bot.working_dir)
    bot.relay_server_id = target.id
    await sessions.mark_rebound(
        session, bot.id, relay_sessions=set(sids), relay_id=old.id, directory=bot.working_dir
    )
    await session.commit()
    return origin


async def catch_up(
    engine: AsyncEngine, bot: Bot, target: RelayServer, sid: uuid.UUID, origin: sessions.Rebound
) -> bool:
    from coreman.core.bots import rebind

    return await rebind.catch_up(
        make_session_factory(engine),
        None,
        bot_id=bot.id,
        relay_session_id=sid,
        origin=origin,
        target_relay_id=target.id,
    )


async def test_catch_up_copies_nothing_when_both_nodes_vouch_for_the_mirror(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, old, target, nodes = await scene(db_session, monkeypatch)
    sid = await chat(db_session, bot, "u1")
    origin = await rebound(db_session, bot, old, target, sid)

    assert await catch_up(db_engine, bot, target, sid, origin) is True

    # 源节点按它那边的目录问，目标节点按员工现在的目录问；没有搬任何文件。
    assert nodes.calls == [STATUS, STATUS] and nodes.imported == []
    assert [relay_id for relay_id, _ in nodes.asked] == [old.id, target.id]
    assert all(payload["sessions"] == [str(sid)] for _, payload in nodes.asked)


@pytest.mark.parametrize(
    "why", ["unacknowledged", "not-current", "not-available", "running", "setting-off", "no-answer"]
)
async def test_catch_up_copies_the_session_the_old_way_when_the_mirror_is_not_vouched_for(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, why: str
) -> None:
    bot, old, target, nodes = await scene(db_session, monkeypatch)
    sid = await chat(db_session, bot, "u1", mirrored=why != "unacknowledged")
    nodes.files = {sid: b'{"type":"user"}\n'}
    asked = [STATUS, STATUS]
    if why == "not-current":
        nodes.current, asked = set(), [STATUS]
    elif why == "not-available":
        nodes.available = set()
    elif why == "no-answer":
        # 镜像问不到（比如节点回了错）：不凭镜像，照原来的方式搬。
        nodes.status, asked = AgentError("Agent 未完成操作", code="operation_failed"), [STATUS]
    elif why == "running":
        # 原实例上还有这位员工别的轮次在跑：节点要等目录空闲才答镜像的事，不问，直接搬。
        db_session.add(
            ChatLog(
                bot_id=bot.id,
                bot_key=bot.bot_key,
                platform=bot.platform,
                chat_type="single",
                session_key="elsewhere",
                relay_session_id=uuid.uuid4(),
                relay_server_id=old.id,
                message_type="text",
                status="running",
                request_at=datetime.now(UTC),
            )
        )
    elif why == "setting-off":
        # 改绑之后开关被关掉：照样接过来，只是不再凭镜像省掉搬文件。
        row = await db_session.get(Setting, state_mirror.SETTING_KEY)
        assert row is not None
        row.value = "off"
    if why in ("unacknowledged", "running", "setting-off"):
        asked = []
    origin = await rebound(db_session, bot, old, target, sid)

    assert await catch_up(db_engine, bot, target, sid, origin) is True

    assert nodes.calls == [*asked, *COPY]
    assert nodes.imported == [(target.id, f"{sid}.jsonl")]


@pytest.mark.parametrize(
    "why", ["no-files", "unreachable", "timeout", "instance-gone", "other-ai", "moved-on"]
)
async def test_catch_up_reports_failure_and_never_raises(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, why: str
) -> None:
    bot, old, target, nodes = await scene(db_session, monkeypatch)
    sid = await chat(db_session, bot, "u1", mirrored=False)
    nodes.files = {sid: b'{"type":"user"}\n'}
    origin = await rebound(db_session, bot, old, target, sid)
    calls: list[str] = COPY[:3]
    if why == "no-files":
        # 原实例上没有这个会话的文件（早被清理了）。
        nodes.files = {}
    elif why == "unreachable":
        nodes.down, calls = {old.id}, ["ping"]
    elif why == "timeout":

        async def slow(relay, cipher, operation, payload=None):  # type: ignore[no-untyped-def]
            if operation == "session-export":
                nodes.calls.append(operation)
                raise TimeoutError
            return await nodes(relay, cipher, operation, payload)

        monkeypatch.setattr(workspace_transfer, "call_agent", slow)
    elif why == "instance-gone":
        origin, calls = sessions.Rebound(uuid.uuid4(), bot.working_dir), []
    elif why == "other-ai":
        codex = await add_node_relay(db_session, name="node-3", provider="codex")
        await db_session.commit()
        origin, calls = sessions.Rebound(codex.id, bot.working_dir), []
    else:
        # 接手之前员工又被换走了：不替一个已经不是目标的实例搬东西。
        bot.relay_server_id = old.id
        await db_session.commit()
        calls = []

    assert await catch_up(db_engine, bot, target, sid, origin) is False

    assert nodes.calls == calls and nodes.imported == []
```

第二个是新文件，看一整轮对话（`chat_task`、`run` 来自 `tests/integration/test_chat_handler.py`）：

新建 `tests/integration/test_rebind_turns.py`：

```python
"""只改绑定之后的第一轮：开轮前把会话的原生记录从上一个实例接过来；接不过来就换新会话、退回
文字续接。会话上没有「还在上一个实例上」的记号时，开轮与以前完全一样。"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.chat import sessions
from coreman.core.db.models import Bot, ChatLog, ChatSession
from coreman.runtime.worker.chat_handler import ChatTaskHandler
from tests.fakes.fake_relay import FakeRelay
from tests.integration.test_chat_handler import chat_task, run
from tests.integration.test_rebind import COPY, STATUS, rebound, scene
from tests.integration.test_state_mirror_platform import mirrored_scenario
from tests.integration.worker_helpers import build_ctx, turn_block


async def talked(  # type: ignore[no-untyped-def]
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    *,
    move: bool = True,
    **agent: Any,
):
    """员工在 node-1 上聊过一轮（节点确认做了镜像），然后被只改绑定到 node-2：会话原样留着、
    首轮把原对话交给驱动备用，并记着原生记录还在 node-1 上。`move=False` 时只聊过、还没改绑。
    返回（员工，原实例，目标实例，假节点，那个 relay 会话）。"""
    bot, old, target, nodes = await scene(db_session, monkeypatch, **agent)
    mirrored_scenario(monkeypatch, acknowledged=True)
    await run(db_engine, await chat_task(db_session, bot, "先问一句"), FakeRelay("observed"))
    row = await session_row(db_session, bot)
    sid = row.relay_session_id
    assert row.mirrored_session_id == sid
    if move:
        row.inherited_from = sid
        await rebound(db_session, bot, old, target, sid)
    return bot, old, target, nodes, sid


async def session_row(db_session: AsyncSession, bot: Bot) -> ChatSession:
    row = await db_session.get(ChatSession, (bot.id, "zs"), populate_existing=True)
    assert row is not None
    return row


async def served_on(db_session: AsyncSession, task_id: int) -> uuid.UUID | None:
    log = await db_session.scalar(select(ChatLog).where(ChatLog.task_id == task_id))
    assert log is not None and log.status == "success"
    return log.relay_server_id


async def test_first_turn_after_a_rebind_brings_the_session_over_and_resumes_it(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, old, target, nodes, sid = await talked(db_engine, db_session, monkeypatch)
    fake = FakeRelay("normal")
    t = await chat_task(db_session, bot, "接着说")

    await run(db_engine, t, fake)

    # 开轮前问了两头节点（都认可镜像，不用搬文件），然后在新实例上续同一个原生会话；原对话只
    # 交给驱动备用，不进本轮说明。只发了一次请求。
    assert nodes.calls == [STATUS, STATUS]
    (body,) = fake.requests
    assert body["session_id"] == str(sid)
    assert "先问一句" in body["resume_fallback"] and "先问一句" not in turn_block(body)
    assert await served_on(db_session, t.id) == target.id
    row = await session_row(db_session, bot)
    assert row.relay_session_id == sid and row.rebound_from is None and row.lineage == []
    # 之后的轮次不再问节点。
    await run(db_engine, await chat_task(db_session, bot, "再来一句"), fake)
    assert nodes.calls == [STATUS, STATUS]
    assert fake.requests[1]["session_id"] == str(sid)


async def test_session_is_copied_the_old_way_when_the_mirror_is_not_vouched_for(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, _, target, nodes, sid = await talked(db_engine, db_session, monkeypatch, current=set())
    nodes.files = {sid: b'{"type":"user"}\n'}
    fake = FakeRelay("normal")

    await run(db_engine, await chat_task(db_session, bot, "接着说"), fake)

    assert nodes.calls == [STATUS, *COPY] and nodes.imported == [(target.id, f"{sid}.jsonl")]
    assert fake.requests[0]["session_id"] == str(sid)
    assert (await session_row(db_session, bot)).rebound_from is None


@pytest.mark.parametrize("problem", ["unreachable", "no-files", "crash"])
async def test_session_falls_back_to_the_text_carry_when_it_cannot_be_brought_over(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    problem: str,
) -> None:
    bot, old, target, nodes, sid = await talked(db_engine, db_session, monkeypatch, current=set())
    if problem == "unreachable":
        nodes.down = {old.id}
    elif problem == "crash":
        from coreman.core.bots import rebind

        async def boom(*_args: object, **_kwargs: object) -> bool:
            raise RuntimeError("boom")

        monkeypatch.setattr(rebind, "catch_up", boom)
    fake = FakeRelay("normal")
    t = await chat_task(db_session, bot, "接着说")

    await run(db_engine, t, fake)

    # 换了新会话，首轮把原对话写进本轮说明；原会话记进沿革。这一轮照常答完。
    (body,) = fake.requests
    assert body["session_id"] != str(sid)
    assert "先问一句" in turn_block(body) and not body.get("resume_fallback")
    assert await served_on(db_session, t.id) == target.id
    row = await session_row(db_session, bot)
    assert row.lineage == [{"id": str(sid), "backend": "claude"}]
    assert sessions.rebound_of(row) is None
    assert nodes.imported == []


async def test_session_without_the_note_opens_exactly_as_before(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, old, _, nodes, sid = await talked(db_engine, db_session, monkeypatch, move=False)
    fake = FakeRelay("normal")
    t = await chat_task(db_session, bot, "接着说")
    looked: list[object] = []

    async def spy(*args: object, **_kwargs: object) -> None:
        looked.append(args)

    monkeypatch.setattr(sessions, "rebound_for", spy)

    ctx = await run(db_engine, t, fake)

    # 没有记号：不问任何节点，不为此多查一次库，不重开，照旧续同一个会话。
    assert nodes.calls == [] and looked == [] and getattr(ctx, "rebound_result", None) is None
    assert fake.requests[0]["session_id"] == str(sid)
    assert not fake.requests[0].get("resume_fallback")
    assert await served_on(db_session, t.id) == old.id


async def test_back_on_the_instance_that_holds_the_session_nothing_is_fetched(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, old, _, nodes, sid = await talked(db_engine, db_session, monkeypatch)
    # 还没聊过一轮，员工又被换回了原来的实例：原生记录本来就在那里。
    bot.relay_server_id = old.id
    await db_session.commit()
    fake = FakeRelay("normal")

    await run(db_engine, await chat_task(db_session, bot, "接着说"), fake)

    assert nodes.calls == []
    assert fake.requests[0]["session_id"] == str(sid)
    assert (await session_row(db_session, bot)).rebound_from is None


async def test_a_second_rebind_while_fetching_ends_in_the_text_carry_not_in_a_loop(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coreman.core.bots import rebind
    from coreman.core.db.session import make_session_factory
    from tests.fakes.runtime_node import add_node_relay

    bot, _, _, nodes, sid = await talked(db_engine, db_session, monkeypatch)
    third = await add_node_relay(db_session, name="node-3")
    await db_session.commit()
    fetched: list[uuid.UUID] = []

    async def meanwhile(factory, cipher, **kwargs):  # type: ignore[no-untyped-def]
        # 接手的这段时间里（不持锁），员工又被改绑到了第三个实例。
        fetched.append(kwargs["target_relay_id"])
        async with make_session_factory(db_engine)() as other:
            moved = await other.get(Bot, bot.id)
            assert moved is not None
            moved.relay_server_id = third.id
            await other.commit()
        return True

    monkeypatch.setattr(rebind, "catch_up", meanwhile)
    fake = FakeRelay("normal")
    t = await chat_task(db_session, bot, "接着说")

    await run(db_engine, t, fake)

    # 接到的是上一个目标，不是现在这个实例：只接一次，这一轮退回文字续接，不再重开。
    assert len(fetched) == 1 and len(fake.requests) == 1
    assert fake.requests[0]["session_id"] != str(sid)
    assert "先问一句" in turn_block(fake.requests[0])
    assert await served_on(db_session, t.id) == third.id


class Pinned(ChatTaskHandler):
    """自己指定 relay 会话、不经 get_or_create 的入口（问卷答案提交就是这样）。"""

    pinned: uuid.UUID

    async def _session_info(self, session, ctx, intake, backend):  # type: ignore[no-untyped-def]
        return sessions.SessionInfo(self.pinned, False, False)


@pytest.mark.parametrize("rebind_after_claim", [True, False])
async def test_entry_that_names_its_own_session_fetches_it_when_rebound_after_it_was_claimed(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    rebind_after_claim: bool,
) -> None:
    bot, old, target, nodes, sid = await talked(db_engine, db_session, monkeypatch, move=False)
    handler = Pinned()
    handler.pinned = sid
    t = await chat_task(db_session, bot, "提交答案")
    original = handler._read_group_cards

    async def then_rebind(ctx, intake):  # type: ignore[no-untyped-def]
        # 这一步在认领、定下实例之后，开流之前。
        if rebind_after_claim:
            await db_session.refresh(bot)
            row = await session_row(db_session, bot)
            row.inherited_from = sid
            await rebound(db_session, bot, old, target, sid)
        await original(ctx, intake)

    monkeypatch.setattr(handler, "_read_group_cards", then_rebind)
    fake = FakeRelay("normal")

    await handler.run(build_ctx(db_engine, t, relay_client_factory=lambda _r: fake.client()))

    assert fake.requests[0]["session_id"] == str(sid)
    # 认领之后被改绑：现查到记号，先接过来。没被改绑：一次都不多查，也不问节点。
    assert nodes.calls == ([STATUS, STATUS] if rebind_after_claim else [])
    if rebind_after_claim:
        assert (await session_row(db_session, bot)).rebound_from is None
```

第三个，后台阶段。先在文件开头补一行 import：

`tests/integration/test_background_runs.py`，把

```python
import httpx
from sqlalchemy import func, select
```

改成：

```python
import httpx
import pytest
from sqlalchemy import func, select
```

`feishu_bot`、`feishu_task`、`run_chat`、`LiveRelay`、`main_turn_with_background`、`plain_turn`、`runtime`、`bg_task`、`make_run`、`system_task` 都是这个文件里已有的助手：

追加到 `tests/integration/test_background_runs.py` 末尾：

```python
# ---- 只改绑定之后：后台阶段留在原实例上 -----------------------------------------------


async def rebound(session: AsyncSession, bot: Bot, old: RelayServer) -> RelayServer:
    """员工被只改绑定到另一台节点上的 Claude 实例：后台阶段没有关，会话原样留着，并记着它的
    原生记录还在原实例上（改绑时那一轮还在跑，没法当场确认）。"""
    from coreman.core.chat import sessions
    from coreman.core.db.models import ChatSession
    from tests.fakes.runtime_node import add_node_relay

    target = await add_node_relay(session, name="node-2")
    node = await session.get(RuntimeNode, target.runtime_node_id)
    assert node is not None
    node.capabilities = {
        "claude": {"installed": True, "login": "ready", background_runs.CAPABILITY: True}
    }
    node.heartbeat_at = datetime.now(UTC)
    bot.relay_server_id = target.id
    for row in await session.scalars(select(ChatSession).where(ChatSession.bot_id == bot.id)):
        row.inherited_from = row.relay_session_id
        await sessions.mark_rebound(
            session,
            bot.id,
            relay_sessions={row.relay_session_id},
            relay_id=old.id,
            directory=bot.working_dir,
        )
    await session.commit()
    return target


async def test_owner_message_does_not_resume_a_session_still_working_on_the_previous_runtime(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coreman.core.bots import rebind
    from coreman.core.db.models import ChatSession
    from tests.integration.worker_helpers import turn_block

    bot, relay_row = await feishu_bot(db_session)
    first = LiveRelay(chats=[main_turn_with_background()])
    await run_chat(db_engine, await feishu_task(db_session, bot, "开工"), first)
    run = await db_session.scalar(select(BackgroundRun))
    assert run is not None and run.state == "running"
    native = run.relay_session_id
    # 那一轮在跑的时候员工被改绑到了看得见同一份目录的另一个实例，之后它进了后台阶段。
    await rebound(db_session, bot, relay_row)
    fetched: list[object] = []

    async def never(*args: object, **kwargs: object) -> bool:
        fetched.append(kwargs)
        return True

    monkeypatch.setattr(rebind, "catch_up", never)

    later = LiveRelay(chats=[plain_turn("新会话里的回答")])
    t = await feishu_task(db_session, bot, "顺便问一下")
    await run_chat(db_engine, t, later)

    # 没有去接那个进程，没有把原生记录接过来，也没有在新实例上续同一个原生会话：换了新会话，
    # 首轮带上原对话。
    [body] = later.bodies("/v1/chat/completions")
    assert not body.get("live_join") and body["session_id"] != str(native)
    assert "开工" in turn_block(body) and fetched == []
    row = await db_session.get(ChatSession, (bot.id, "oc_chat"), populate_existing=True)
    assert row is not None and str(row.relay_session_id) == body["session_id"]
    assert row.lineage == [{"id": str(native), "backend": "claude"}]
    # 原来那段后台阶段原样留着：还在跑，还记着原实例。
    await db_session.refresh(run)
    assert run.state == "running" and run.close_requested_at is None
    assert (run.relay_server_id, run.relay_session_id) == (relay_row.id, native)
    current = await tasks.get(db_session, t.id)
    assert current is not None and current.status == "succeeded"


async def test_owner_message_still_joins_when_the_background_work_is_on_the_current_runtime(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """对照：没有改绑时，本人的消息照旧写进那个进程，会话不换。"""
    from coreman.core.db.models import ChatSession

    bot, _ = await feishu_bot(db_session)
    first = LiveRelay(chats=[main_turn_with_background()])
    await run_chat(db_engine, await feishu_task(db_session, bot, "开工"), first)
    run = await db_session.scalar(select(BackgroundRun))
    assert run is not None
    joined = LiveRelay(
        chats=[[runtime({"live_joined": {"tasks": [bg_task("a")]}}), *plain_turn("还在跑")]]
    )
    await run_chat(db_engine, await feishu_task(db_session, bot, "现在什么进展"), joined)
    [body] = joined.bodies("/v1/chat/completions")
    assert body["live_join"] is True and body["session_id"] == str(run.relay_session_id)
    row = await db_session.get(ChatSession, (bot.id, "oc_chat"), populate_existing=True)
    assert row is not None and row.relay_session_id == run.relay_session_id and row.lineage == []


async def test_control_and_watch_go_to_the_runtime_the_background_work_started_on(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, relay_row = await feishu_bot(db_session)
    run = await make_run(db_session, bot, relay_row)
    await rebound(db_session, bot, relay_row)
    relay = LiveRelay(
        attaches=[[runtime({"background_finished": {"tasks": [bg_task("a", "completed")]}}), DONE]]
    )
    asked: list[uuid.UUID] = []

    def factory(target: RelayServer) -> RelayClient:
        asked.append(target.id)
        return relay.client()

    payload = {"run_id": run.id, "action": "stop_task", "task_id": "a"}
    t = await system_task(db_session, bot, background_runs.CONTROL_KIND, payload)
    await BackgroundControlHandler().run(build_ctx(db_engine, t, relay_client_factory=factory))
    watch = await system_task(db_session, bot, background_runs.WATCH_KIND, {"run_id": run.id})
    await BackgroundWatchHandler(reconnect=()).run(
        build_ctx(db_engine, watch, relay_client_factory=factory)
    )
    # 两样都发给了那段后台阶段自己记的实例，不是员工现在绑定的实例。
    assert asked and set(asked) == {relay_row.id}
    assert ("/live/stop_task", {"session_id": str(run.relay_session_id), "task_id": "a"}) in (
        relay.requests
    )
```

第四个，协作的续接（`setup` 是这个文件里已有的助手）：

追加到 `tests/integration/test_bot_collaboration.py` 末尾：

```python
async def test_resume_after_a_rebind_first_brings_the_source_session_over(db_engine, db_session):
    """只改绑定之后协作的续接：原会话的原生记录还在上一个实例上时先接过来；接不过来就和换
    运行时没带走它一样，协作续不上，不会在一个新会话里续。"""
    from dataclasses import replace

    from coreman.runtime.worker.chat.collaboration import resolve
    from coreman.runtime.worker.chat.opening import OpenStage, ReboundPending
    from tests.integration.worker_helpers import build_ctx

    a, b, actor, route, task, row = await setup(db_session)
    row.status = "resuming"
    resume = await tasks.enqueue(
        db_session,
        tasks.NewTask(
            bot_id=a.id,
            kind="chat",
            inbound_event_id=task.inbound_event_id,
            session_key=task.session_key,
            payload={"collaboration_id": str(row.id), "collaboration_phase": "resume"},
        ),
    )
    row.resume_task_id = resume.id
    row.response = "feedback"
    await db_session.flush()
    ctx = build_ctx(db_engine, resume)
    intake, relay, parts = await resolve(db_session, ctx)
    source, previous, here = row.source_relay_session_id, uuid.uuid4(), uuid.uuid4()
    intake = replace(intake, relay=SimpleNamespace(id=here))

    async def left_behind() -> None:
        await sessions.mark_rebound(
            db_session, a.id, relay_sessions={source}, relay_id=previous, directory="/data/old"
        )

    await left_behind()
    # 第一次开流：要先让出锁去接，带着接什么、从哪接、接到哪。
    with pytest.raises(ReboundPending) as pending:
        await OpenStage()._session_info(db_session, ctx, intake, "claude")
    asked = pending.value
    assert (asked.relay_session_id, asked.origin.relay_id, asked.relay_id) == (
        source,
        previous,
        here,
    )
    assert asked.origin.directory == "/data/old"
    # 接到了：照常续原会话，记号去掉。
    ctx.rebound_tried, ctx.rebound_result = True, (source, previous, here, True)
    info = await OpenStage()._session_info(db_session, ctx, intake, "claude")
    assert info.relay_session_id == source and info.rebound_from is None
    assert await sessions.rebound_for(db_session, a.id, row.source_session_key, source) is None
    # 没接到：原会话续不上。
    await left_behind()
    ctx.rebound_result = (source, previous, here, False)
    with pytest.raises(ValueError, match="source session changed"):
        await OpenStage()._session_info(db_session, ctx, intake, "claude")
```

第五个，在两个真实的节点 Agent 上接手（`agent_client`、`uuid`、`pytest` 已在文件开头导入）：

追加到 `tests/api/test_workspace_migration.py` 末尾：

```python
# ---- 只改绑定：两台真实节点 Agent 上，把一个会话的原生记录接过来 ----


async def _declare_state_mirror(db_session, *relays, backend="claude"):
    """这些实例所在的节点声明能镜像会话状态（心跳里的 state_mirror_v1）。"""
    from coreman.core.db.models import RuntimeNode

    for relay in relays:
        node = await db_session.get(RuntimeNode, relay.runtime_node_id)
        node.capabilities = {
            **node.capabilities,
            backend: {**node.capabilities[backend], "state_mirror_v1": True},
        }
    await db_session.commit()


async def _acknowledged(db_session, bot, key="u1"):
    """节点确认过这个会话最近一轮做了状态镜像（平台记在 chat_sessions.mirrored_session_id）。"""
    from coreman.core.db.models import ChatSession

    row = await db_session.get(ChatSession, (bot.id, key), populate_existing=True)
    row.mirrored_session_id = row.relay_session_id
    await db_session.commit()


async def _rebind_scene(db_session, tmp_path, monkeypatch):
    """共享盘上的两台节点，开关开着、两头都声明了能力；u1 有镜像且节点确认过，u2 没镜像。"""
    from coreman.core.bots import workspace_transfer

    bot, old, target, agents, seen = await _real_agents(
        db_session, tmp_path, monkeypatch, shared=True
    )
    # 预览接口直接用 agent_client 里的那一个：也接到这两个真实 Agent 上。
    monkeypatch.setattr(agent_client, "call_agent", workspace_transfer.call_agent)
    mirrored = await _mirrored_claude_session(db_session, bot, agents[old.id], "u1")
    plain = await _mirrored_claude_session(db_session, bot, agents[old.id], "u2", mirror=False)
    await _acknowledged(db_session, bot, "u1")
    await _turn_on_state_mirror(db_session)
    await _declare_state_mirror(db_session, old, target)
    seen.clear()
    return bot, old, target, agents, seen, mirrored, plain


async def _catch_up(db_engine, db_session, bot, old, target, sid):
    """员工已被只改绑定到 target、这个会话的原生记录还在 old 上：它的第一轮开轮前接过来。"""
    from coreman.core.bots import rebind
    from coreman.core.chat import sessions
    from coreman.core.db.session import make_session_factory

    bot.relay_server_id = target.id
    await db_session.commit()
    return await rebind.catch_up(
        make_session_factory(db_engine),
        None,
        bot_id=bot.id,
        relay_session_id=uuid.UUID(sid),
        origin=sessions.Rebound(old.id, bot.working_dir),
        target_relay_id=target.id,
    )


COPY_ONE_SESSION = ["ping", "ping", "session-export", "session-read", "session-import"]


async def test_catch_up_takes_the_mirror_when_both_real_nodes_vouch_for_it(
    db_engine, db_session, monkeypatch, tmp_path
):
    from runtime_daemon import state_mirror as node_mirror

    bot, old, target, agents, seen, mirrored, _ = await _rebind_scene(
        db_session, tmp_path, monkeypatch
    )

    assert await _catch_up(db_engine, db_session, bot, old, target, mirrored) is True

    # 只问了两头节点，没有搬文件；目标节点开轮前从同一份目录里的镜像恢复。
    assert [op for op, _ in seen] == ["session-mirror-status", "session-mirror-status"]
    assert node_mirror.restore(agents[target.id], bot.working_dir, mirrored) == "restored"


async def test_catch_up_copies_a_session_that_has_no_mirror_the_old_way(
    db_engine, db_session, monkeypatch, tmp_path
):
    bot, old, target, agents, seen, _, plain = await _rebind_scene(
        db_session, tmp_path, monkeypatch
    )

    assert await _catch_up(db_engine, db_session, bot, old, target, plain) is True

    assert [op for op, _ in seen] == COPY_ONE_SESSION
    assert seen[2][1]["sessions"] == [plain]
    copied = agents[target.id].claude_project_dir(bot.working_dir) / f"{plain}.jsonl"
    assert copied.read_text() == '{"type":"user"}\n' * 20


async def test_catch_up_never_resumes_from_a_mirror_older_than_the_native_session(
    db_engine, db_session, monkeypatch, tmp_path
):
    """镜像之后原实例上又聊了几轮、没镜像成：源节点说镜像不是最新的，照原来的方式搬全。"""
    bot, old, target, agents, seen, mirrored, _ = await _rebind_scene(
        db_session, tmp_path, monkeypatch
    )
    native = agents[old.id].claude_project_dir(bot.working_dir) / f"{mirrored}.jsonl"
    native.write_text(native.read_text() + '{"type":"assistant"}\n')

    assert await _catch_up(db_engine, db_session, bot, old, target, mirrored) is True

    assert [op for op, _ in seen] == ["session-mirror-status", *COPY_ONE_SESSION]
    copied = agents[target.id].claude_project_dir(bot.working_dir) / f"{mirrored}.jsonl"
    assert copied.read_text() == native.read_text()


@pytest.mark.parametrize("acknowledged", [True, False])
async def test_an_intact_mirror_is_trusted_only_with_the_platforms_own_record(
    db_engine, db_session, monkeypatch, tmp_path, acknowledged
):
    """原实例上已经没有这个会话的原生文件，目录里还留着一份完好的镜像。平台记着它最近一轮做了
    镜像时，这份镜像就是最新的；平台没记着（开关关过、中间有过没镜像的轮次）时不能凭它续，
    原实例又搬不出文件，就算没接到——由调用方退回文字续接。"""
    from coreman.core.db.models import ChatSession

    bot, old, target, agents, seen, mirrored, _ = await _rebind_scene(
        db_session, tmp_path, monkeypatch
    )
    (agents[old.id].claude_project_dir(bot.working_dir) / f"{mirrored}.jsonl").unlink()
    if not acknowledged:
        row = await db_session.get(ChatSession, (bot.id, "u1"), populate_existing=True)
        row.mirrored_session_id = None
        await db_session.commit()

    caught = await _catch_up(db_engine, db_session, bot, old, target, mirrored)

    assert caught is acknowledged
    operations = [op for op, _ in seen]
    if acknowledged:
        assert operations == ["session-mirror-status", "session-mirror-status"]
    else:
        assert operations == COPY_ONE_SESSION[:3]
```

- [ ] **Step 2: 跑测试确认失败**

Run: `uv run pytest tests/integration/test_rebind.py tests/integration/test_rebind_turns.py tests/integration/test_background_runs.py tests/integration/test_bot_collaboration.py tests/api/test_workspace_migration.py -q -k "catch_up or intact_mirror or test_rebind_turns or previous_runtime or current_runtime or started_on or brings_the_source"`
Expected: 28 个 FAIL、4 个 PASS。
- FAIL 的 28 个：`test_rebind.py` 里 13 个 `test_catch_up_…`、`test_workspace_migration.py` 里 5 个（`AttributeError: module 'coreman.core.bots.rebind' has no attribute 'catch_up'`）；`test_rebind_turns.py` 里 8 个（没人去接：记号还在、节点一次都没被问到）；`test_owner_message_does_not_resume_a_session_still_working_on_the_previous_runtime`（请求里 `live_join` 为真：消息被当成写进后台进程，发到了新实例）；`test_resume_after_a_rebind_first_brings_the_source_session_over`（`ImportError: cannot import name 'ReboundPending'`，在用例里面）。
- 这时就是 PASS 的 4 个：`test_session_without_the_note_opens_exactly_as_before`（钉住没有记号的会话开流与以前一样：不问节点、不多查库，改完之后必须仍然 PASS）；`test_entry_that_names_its_own_session_fetches_it_when_rebound_after_it_was_claimed[False]`（同上，自己指定会话的入口）；`test_owner_message_still_joins_when_the_background_work_is_on_the_current_runtime`（对照：没有改绑时照旧写进那个进程）；`test_control_and_watch_go_to_the_runtime_the_background_work_started_on`（钉住现状：观察与控制按后台阶段自己记的实例走，只改绑定就靠它）。

- [ ] **Step 3: `copy_sessions` 可以只搬点名的会话**

四处，都在 `copy_sessions` 里。`only` 不给时每一步都与以前相同（`ids` 就是原来从库里读的那些会话）。签名：

`coreman/core/bots/workspace_transfer.py`，把

```python
    mirror_visible: bool = False,
    carried: set[tuple[str, str]] | None = None,
) -> set[uuid.UUID]:
```

改成：

```python
    mirror_visible: bool = False,
    carried: set[tuple[str, str]] | None = None,
    only: set[uuid.UUID] | None = None,
    budget: float = SESSION_COPY_TIMEOUT,
) -> set[uuid.UUID]:
```

说明的末尾：

`coreman/core/bots/workspace_transfer.py`，把

```python
    两端都要报对应能力位，老节点不报就全部文本续接。
    尽力而为，失败不影响换机。`progress(已完成, 总数)` 在每个会话搬完后调用。
    """
```

改成：

```python
    两端都要报对应能力位，老节点不报就全部文本续接。
    尽力而为，失败不影响换机。`progress(已完成, 总数)` 在每个会话搬完后调用。
    only：只搬这几个 relay 会话（只改绑定之后接手单个会话时用）；给了就不读库，`session` 用不到。
    budget：整个过程的时限（秒）。
    """
```

要搬哪些会话：

`coreman/core/bots/workspace_transfer.py`，把

```python
    if provider not in SESSION_CAPABILITY or target.model_provider != provider:
        return set()
    rows = [row for row in await sessions.list_for_bot(session, bot.id) if row.backend == provider]
    if not rows:
        return set()
```

改成：

```python
    if provider not in SESSION_CAPABILITY or target.model_provider != provider:
        return set()
    if only is None:
        rows = [
            row for row in await sessions.list_for_bot(session, bot.id) if row.backend == provider
        ]
        ids = [row.relay_session_id for row in rows]
    else:
        ids = sorted(only)
    if not ids:
        return set()
```

时限与会话列表：

`coreman/core/bots/workspace_transfer.py`，把

```python
    transfer_id = str(uuid.uuid4())
    try:
        async with asyncio.timeout(SESSION_COPY_TIMEOUT):
            pings = [await call_agent(relay, cipher, "ping") for relay in (source, target)]
            wanted = [str(row.relay_session_id) for row in rows]
            if mirror_visible and all(
```

改成：

```python
    transfer_id = str(uuid.uuid4())
    try:
        async with asyncio.timeout(budget):
            pings = [await call_agent(relay, cipher, "ping") for relay in (source, target)]
            wanted = [str(sid) for sid in ids]
            if mirror_visible and all(
```

- [ ] **Step 4: 接手一个会话（`rebind.catch_up`）**

import：

`coreman/core/bots/rebind.py`，把

```python
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
```

改成：

```python
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
```

常量，放在 `BACKENDS` 之前：

`coreman/core/bots/rebind.py`，把

```python
# 一次最多问这么多个会话（节点一次最多答 500 个），按最近活跃的取。
CONFIRM_MAX = 500
# 只对这两种 AI 只改绑定：节点比得出它们的镜像是不是与原生文件一致。OpenCode 比不出（从不报
```

改成：

```python
# 一次最多问这么多个会话（节点一次最多答 500 个），按最近活跃的取。
CONFIRM_MAX = 500
# 改绑之后一个会话在新实例上的第一轮开轮前，把它的原生记录接过来最多用这么久；超过就退回
# 文字续接。
CATCH_UP_SECONDS = 45.0
# 只对这两种 AI 只改绑定：节点比得出它们的镜像是不是与原生文件一致。OpenCode 比不出（从不报
```

函数放在文件末尾（与上面的 `ready` 之间空两行）：

追加到 `coreman/core/bots/rebind.py` 末尾：

```python
async def catch_up(
    factory: async_sessionmaker[AsyncSession],
    cipher: Cipher | None,
    *,
    bot_id: uuid.UUID,
    relay_session_id: uuid.UUID,
    origin: sessions.Rebound,
    target_relay_id: uuid.UUID,
) -> bool:
    """只改绑定之后，一个会话在新实例上的第一轮开轮前：把它的原生记录从上一个实例接过来。
    返回接没接到；没接到的由调用方让这个会话换新、退回文字续接。

    调用时平台已经按会话串行（同会话更早的任务都结束了），这个会话在哪个实例上都没有轮次在
    写——原来的流程靠隔离和等待保证的就是这一点，所以这里用同一套办法，只是推迟到用到它的时候：

    - 平台记着它最近一轮做过镜像、原实例上此刻又没有这位员工的轮次在跑（节点要等目录空闲才答）：
      问两头节点，都认可镜像就不用搬，目标节点开轮前从镜像恢复；
    - 否则照原来的方式把这个会话的文件从原实例搬到目标实例（`copy_sessions`）。

    不持有任何锁，连节点时不占数据库连接。实例没了、连不上、超过 `CATCH_UP_SECONDS` 都算没接到。
    开关此刻关着也照搬：只是不再凭镜像省掉这一步。
    """
    try:
        async with factory() as session:
            bot = await session.get(Bot, bot_id)
            source = await session.get(RelayServer, origin.relay_id)
            target = await session.get(RelayServer, target_relay_id)
            if bot is None or source is None or target is None:
                return False
            provider = target.model_provider
            if bot.relay_server_id != target.id or source.model_provider != provider:
                return False
            mirrored = (
                await state_mirror.enabled(session)
                and relay_session_id
                in await state_mirror.mirrored_sessions(session, bot.id, provider)
                and not await chat_logs.running_on(session, bot.id, source.id)
            )
            # 读完就把连接还回去：下面连节点可能要几十秒。
            await session.commit()
            async with asyncio.timeout(CATCH_UP_SECONDS):
                if mirrored:
                    try:
                        if await workspace_transfer.mirrored_on_both(
                            bot,
                            source,
                            target,
                            origin.directory,
                            bot.working_dir,
                            {relay_session_id},
                            cipher,
                        ):
                            return True
                    except AgentError:
                        # 镜像问不到：不凭镜像，照原来的方式搬。
                        pass
                carried = await workspace_transfer.copy_sessions(
                    session,
                    bot,
                    source,
                    target,
                    origin.directory,
                    bot.working_dir,
                    cipher,
                    only={relay_session_id},
                    budget=CATCH_UP_SECONDS,
                )
            return relay_session_id in carried
    except (AgentError, ApiError, TimeoutError, ValueError, KeyError) as exc:
        log.info(
            "rebind_catch_up_failed",
            bot_id=str(bot_id),
            session=str(relay_session_id),
            error=type(exc).__name__,
        )
        return False
```

这个函数里每一处的理由：

- 开头的几条检查（员工、两个实例都还在；员工此刻确实绑在 `target_relay_id` 上；两头是同一种 AI）不成立就返回 False，不连节点：不替一个已经不是目标的实例搬东西。
- `mirrored` 三样缺一不可：开关此刻开着（关了就不再凭镜像）、平台记着这个会话最近一轮做了镜像（ruling 4）、原实例上此刻没有这位员工的轮次在跑（ruling 6）。
- 读完之后先 `commit`：把数据库连接还回去，下面连节点可能要几十秒。`copy_sessions` 带了 `only` 就不读库，传进去的 `session` 不会再取连接。
- 镜像问不到（`AgentError`）不算失败：照原来的方式搬。`copy_sessions` 自己吞掉节点错误和超时，返回搬成的会话；这个会话不在里面就是没接到。
- 整个连节点的部分有 `CATCH_UP_SECONDS` 的时限；超时、节点错误都返回 False，从不往外抛。

- [ ] **Step 5: 任务上下文里记下接手的结果**

import：

`coreman/runtime/worker/context.py`，把

```python
import asyncio
import time
from collections.abc import Callable
```

改成：

```python
import asyncio
import time
import uuid
from collections.abc import Callable
```

`TaskContext` 的两个新字段，加在 `dispatch_referenced` 之后（`log` 之前）：

`coreman/runtime/worker/context.py`，把

```python
    # 消息提到、不在本群最近任务里的任务编号：adopt 只能接手这些。
    dispatch_referenced: set[str] = field(default_factory=set)
    # init=False：由 __post_init__ 绑好任务字段再交出去，调用方不该也不能自己传。
```

改成：

```python
    # 消息提到、不在本群最近任务里的任务编号：adopt 只能接手这些。
    dispatch_referenced: set[str] = field(default_factory=set)
    # 只改绑定之后接手会话原生记录的结果：（relay 会话，原实例，接到的实例，接没接到）。
    # `rebound_tried` 为真表示这一轮已经过了「先接过来再重开一次」的机会，之后不再重开。
    rebound_result: tuple[uuid.UUID, uuid.UUID, uuid.UUID, bool] | None = None
    rebound_tried: bool = False
    # init=False：由 __post_init__ 绑好任务字段再交出去，调用方不该也不能自己传。
```

- [ ] **Step 6: 开流时处理记号**

六处，都在 `coreman/runtime/worker/chat/opening.py`。异常类放在 `OpenStage` 之前：

`coreman/runtime/worker/chat/opening.py`，把

```python
    "- 提问人这条消息是在手机上发的：结论放最前，段落短，表格不超过 3 列，长内容放进可折叠段落。"
)
```

改成：

```python
    "- 提问人这条消息是在手机上发的：结论放最前，段落短，表格不超过 3 列，长内容放进可折叠段落。"
)


class ReboundPending(Exception):
    """只改绑定之后，这个会话的原生记录还在上一个实例上：开流的事务回滚，调用方不持锁把它接
    过来，再开一次（见 `OpenStage._settle_rebound`）。"""

    def __init__(
        self, relay_session_id: uuid.UUID, origin: sessions.Rebound, relay_id: uuid.UUID
    ) -> None:
        super().__init__("rebound session pending")
        self.relay_session_id, self.origin, self.relay_id = relay_session_id, origin, relay_id
```

`_open` 里，把员工此刻绑定的实例换进来之前，记下它是不是和认领时不一样了：

`coreman/runtime/worker/chat/opening.py`，把

```python
            if asked is None or asked.status != "resuming" or asked.resume_task_id != ctx.task.id:
                raise ValueError("collaboration cancelled before dispatch")
        relay = current_relay
```

改成：

```python
            if asked is None or asked.status != "resuming" or asked.resume_task_id != ctx.task.id:
                raise ValueError("collaboration cancelled before dispatch")
        # 认领之后员工被换到了别的实例（只改绑定不等手上的任务）。
        moved = relay.id != current_relay.id
        relay = current_relay
```

`_open` 里拿到会话之后。`_session_info` 的默认实现已经处理了记号（见下面第六处）；这里只管自己指定 relay 会话、不经 `get_or_create` 的入口（问卷答案提交），并且只在员工被换了实例时才多查这一次：

`coreman/runtime/worker/chat/opening.py`，把

```python
        backend = backend_of(bot.model, relay.model_provider)
        info = await self._session_info(session, ctx, intake, backend)
        transcript = None
```

改成：

```python
        backend = backend_of(bot.model, relay.model_provider)
        info = await self._session_info(session, ctx, intake, backend)
        if moved and info.rebound_from is None:
            # 自己指定 relay 会话的入口（如问卷答案提交）不经 get_or_create：现查一次它的原生
            # 记录是不是还在上一个实例上。
            origin = await sessions.rebound_for(
                session, bot.id, intake.session_key, info.relay_session_id
            )
            if origin is not None:
                info = await self._settle_rebound(
                    session, ctx, intake, replace(info, rebound_from=origin)
                )
        transcript = None
```

在 `_live_mode` 之前加 `_settle_rebound`：

`coreman/runtime/worker/chat/opening.py`，把

```python
        )

    async def _live_mode(
```

改成：

```python
        )

    async def _settle_rebound(
        self,
        session: AsyncSession,
        ctx: TaskContext,
        intake: Intake,
        info: sessions.SessionInfo,
        session_key: str | None = None,
    ) -> sessions.SessionInfo:
        """只改绑定之后，这个会话在新实例上的第一轮：它的原生记录还在上一个实例上
        （`info.rebound_from`）。没有这个记号时什么都不查，直接返回。

        - 员工又换回了那个实例：记录本来就在这里，去掉记号。
        - 它的后台任务还在那个实例上跑：那个进程还在写这个原生会话，不能在现在的实例上再续它，
          否则同一段历史分叉成两份。会话键换一个新会话、首轮带上原对话；那段后台阶段不动，
          结果照常通知。
        - 其余：这里持有 bot 行锁，不能连节点。第一次抛 `ReboundPending`，调用方回滚开流的事务、
          不持锁把记录接过来（`rebind.catch_up`），再开一次；第二次按接的结果办：接到了就去掉
          记号照常续，没接到就换新会话、退回文字续接。

        换新会话的效果与原来的流程里「这个会话没带过去」相同：续接只进原会话的入口（凭证、审批
        的续接）会因此按「会话已变」收场。
        """
        origin, relay = info.rebound_from, intake.relay
        if origin is None or relay is None:
            return info
        key = session_key or intake.session_key

        async def text_carry(reason: str) -> sessions.SessionInfo:
            ctx.log.info("rebound_session_detached", reason=reason)
            return await sessions.detach(session, bot_id=intake.bot.id, session_key=key, info=info)

        if origin.relay_id != relay.id:
            from coreman.core.chat import background_runs

            run = await background_runs.running_for(session, intake.bot.id, key)
            if (
                run is not None
                and run.relay_session_id == info.relay_session_id
                and run.relay_server_id not in (None, relay.id)
            ):
                return await text_carry("background")
            done = ctx.rebound_result
            if done is None or done[:3] != (info.relay_session_id, origin.relay_id, relay.id):
                if ctx.rebound_tried:
                    return await text_carry("changed")
                raise ReboundPending(info.relay_session_id, origin, relay.id)
            if not done[3]:
                return await text_carry("not_caught_up")
        await sessions.settle_rebound(
            session,
            bot_id=intake.bot.id,
            session_key=key,
            relay_session_id=info.relay_session_id,
        )
        return replace(info, rebound_from=None)

    async def _live_mode(
```

`_session_info` 里协作续接的那个分支（它不经 `get_or_create`，但已经读了那一行会话）：

`coreman/runtime/worker/chat/opening.py`，把

```python
            current.last_active_at = datetime.now(UTC)
            current.last_speaker_user_id = intake.speaker.user_id
            return sessions.SessionInfo(row.source_relay_session_id, False, False)
        ttl = int(await ctx.settings_store.get("session_ttl_hours", default=72))
```

改成：

```python
            current.last_active_at = datetime.now(UTC)
            current.last_speaker_user_id = intake.speaker.user_id
            resumed = await self._settle_rebound(
                session,
                ctx,
                intake,
                sessions.SessionInfo(
                    row.source_relay_session_id,
                    False,
                    False,
                    rebound_from=sessions.rebound_of(current),
                ),
                session_key=row.source_session_key,
            )
            if resumed.relay_session_id != row.source_relay_session_id:
                # 只改绑定之后原会话的记录没接过来：与换运行时没带走它一样，协作续不上。
                raise ValueError("collaboration source session changed or expired")
            return resumed
        ttl = int(await ctx.settings_store.get("session_ttl_hours", default=72))
```

`_session_info` 的默认分支，`get_or_create` 之后：

`coreman/runtime/worker/chat/opening.py`，把

```python
            speaker_user_id=intake.speaker.user_id,
        )
        if self.DAILY_SESSIONS and is_assistant(intake.bot):
```

改成：

```python
            speaker_user_id=intake.speaker.user_id,
        )
        info = await self._settle_rebound(session, ctx, intake, info)
        if self.DAILY_SESSIONS and is_assistant(intake.bot):
```

说明：

- `_settle_rebound` 放在 `_session_info` 的默认实现里，而不是 `_open` 里 `_session_info` 之后：凭证续接、审批续接的子类先调 `super()._session_info()` 再核对「拿到的是不是提问的那个 relay 会话」，接不过来、会话键换了新会话时，它们就按现有的「会话已变」收场，不会在一个新会话里续。
- 没有记号（`info.rebound_from is None`）时 `_settle_rebound` 第一行就返回：不查后台阶段，不查别的。
- 判断后台任务的三个条件缺一不可：有一段还在跑、它写的正是会话键现在指的这个 relay 会话、它记着的实例不是员工现在绑定的实例。普通切换会先把后台阶段关掉（`close_for_bot`），不会走到这里。换新之后，后面的 `_live_mode` 看到会话对不上，自然按新进程开，不会去接那个进程。
- `ReboundPending` 只在这一轮第一次开流时抛（`ctx.rebound_tried` 为假）。它抛出时这个事务里只做过读和 `get_or_create` 的 upsert，随事务一起回滚，没有任何东西留下。
- 第二次开流：`ctx.rebound_result` 的前三项（relay 会话、原实例、接到的实例）要和此刻的情况完全对得上才算数；对不上（接手期间员工又被改绑了）就直接换新会话，不再重开。

- [ ] **Step 7: 处理器：先接过来再重开一次**

四处，都在 `coreman/runtime/worker/chat/handler.py`。import 两处：

`coreman/runtime/worker/chat/handler.py`，把

```python
from coreman.core.assistants.records import is_assistant
from coreman.core.bus import tasks
from coreman.core.db.models import Task
from coreman.core.i18n.messages import msg
```

改成：

```python
from coreman.core.assistants.records import is_assistant
from coreman.core.bus import tasks
from coreman.core.db.models import RelayServer, Task
from coreman.core.i18n.messages import msg
```

`coreman/runtime/worker/chat/handler.py`，把

```python
from coreman.runtime.worker.chat.intake import IntakeStage
from coreman.runtime.worker.chat.models import Intake, Prepared
from coreman.runtime.worker.chat.opening import OpenStage
from coreman.runtime.worker.chat.session_switch import SessionSwitchStage
```

改成：

```python
from coreman.runtime.worker.chat.intake import IntakeStage
from coreman.runtime.worker.chat.models import Intake, Prepared
from coreman.runtime.worker.chat.opening import OpenStage, ReboundPending
from coreman.runtime.worker.chat.session_switch import SessionSwitchStage
```

`_prepare` 里开流的那几行换成一次调用：

`coreman/runtime/worker/chat/handler.py`，把

```python
            return None
        await self._read_group_cards(ctx, intake)
        async with ctx.session_factory() as session:
            pre = await self._open(session, ctx, intake, relay, started)
            await session.commit()
        # 首帧必须等流建好并提交之后再写：flush 走的是另一个事务，看不见未提交的那一行。
```

改成：

```python
            return None
        await self._read_group_cards(ctx, intake)
        pre = await self._open_turn(ctx, intake, relay, started)
        # 首帧必须等流建好并提交之后再写：flush 走的是另一个事务，看不见未提交的那一行。
```

在 `_take_session` 之前加 `_open_turn`（`_prepare` 的最后三行是定位用的，不改）：

`coreman/runtime/worker/chat/handler.py`，把

```python
            )
        ctx.log.info("task_started", bot_key=intake.bot.bot_key, chat_type=intake.chat_type)
        return pre
```

改成：

```python
            )
        ctx.log.info("task_started", bot_key=intake.bot.bot_key, chat_type=intake.chat_type)
        return pre

    async def _open_turn(
        self, ctx: TaskContext, intake: Intake, relay: RelayServer, started: float
    ) -> Prepared:
        """开流。只改绑定之后这个会话的第一轮：原生记录还在上一个实例上时，开流的事务先回滚，
        不持锁把记录接过来，再开一次（重开时按接的结果办，见 `_settle_rebound`）。一轮最多重开
        一次；接手出任何错都按没接到算，这个会话退回文字续接。"""
        try:
            async with ctx.session_factory() as session:
                pre = await self._open(session, ctx, intake, relay, started)
                await session.commit()
        except ReboundPending as pending:
            from coreman.core.bots import rebind

            try:
                caught = await rebind.catch_up(
                    ctx.session_factory,
                    ctx.cipher,
                    bot_id=intake.bot.id,
                    relay_session_id=pending.relay_session_id,
                    origin=pending.origin,
                    target_relay_id=pending.relay_id,
                )
            except Exception:  # noqa: BLE001 接不过来只是退回文字续接，不能拦住这一轮
                ctx.log.warning("rebound_catch_up_failed", exc_info=True)
                caught = False
            ctx.log.info("rebound_catch_up", caught=caught)
            ctx.rebound_result = (
                pending.relay_session_id,
                pending.origin.relay_id,
                pending.relay_id,
                caught,
            )
        else:
            return pre
        finally:
            # 之后再开流（包括驱动拒收后的重发）不再为此重开：还接不上的直接退回文字续接。
            ctx.rebound_tried = True
        async with ctx.session_factory() as session:
            pre = await self._open(session, ctx, intake, relay, started)
            await session.commit()
        return pre
```

说明：

- `ReboundPending` 从 `async with ctx.session_factory() as session:` 里抛出来，会话随之关闭、事务回滚、员工行锁放掉；接手是在这之后、不持有任何锁的时候做的。
- `finally` 里把 `ctx.rebound_tried` 置真，不管第一次开流成没成：之后 `_resend_live`（驱动拒收后的重发）再调 `_open` 时不会再抛 `ReboundPending`——那里没有人接它。
- `catch_up` 出任何意外都按没接到算：这一轮照常开，只是这个会话退回文字续接。

- [ ] **Step 8: 跑测试确认通过**

Run: `uv run pytest tests/integration/test_rebind.py tests/integration/test_rebind_turns.py tests/integration/test_background_runs.py tests/integration/test_bot_collaboration.py tests/api/test_workspace_migration.py -q`
Expected: 全部 PASS。

- [ ] **Step 9: 回归**

Run: `uv run pytest tests/unit/test_assistant_sealed_ledger.py tests/integration/test_chat_handler.py tests/integration/test_chat_sessions.py tests/integration/test_state_mirror_platform.py tests/integration/test_background_push.py tests/integration/test_auto_switch_turns.py tests/integration/test_approval_resume.py tests/integration/test_credential_resume.py tests/integration/test_choice_submit.py tests/integration/test_human_collaboration.py tests/integration/test_session_switch.py tests/integration/test_cron_handler.py -q`
Expected: 全部 PASS，不需要改任何已有断言。

- [ ] **Step 10: 静态检查**

Run: `uv run ruff check coreman tests/integration/test_rebind.py tests/integration/test_rebind_turns.py tests/integration/test_background_runs.py tests/integration/test_bot_collaboration.py tests/api/test_workspace_migration.py && uv run ruff format --check coreman tests/integration/test_rebind.py tests/integration/test_rebind_turns.py tests/integration/test_background_runs.py tests/integration/test_bot_collaboration.py tests/api/test_workspace_migration.py && uv run mypy coreman`

- [ ] **Step 11: Commit**

```bash
git add coreman/core/bots/workspace_transfer.py coreman/core/bots/rebind.py coreman/runtime/worker/context.py coreman/runtime/worker/chat/opening.py coreman/runtime/worker/chat/handler.py tests/integration/test_rebind.py tests/integration/test_rebind_turns.py tests/integration/test_background_runs.py tests/integration/test_bot_collaboration.py tests/api/test_workspace_migration.py
# 标题：feat(worker): 只改绑定之后会话的第一轮开轮前把原生记录接过来，接不过来退回文字续接
git commit -F <提交信息文件>
```

---

### Task 4: 平台——`switch_relay` 在条件成立时只改绑定

`switch_relay` 是所有切换的入口：管理台与命令行的后台切换作业、限流切换卡片排的作业、不带 `background`
的旧调用方、自动切换排的作业，都调它。在它开头先确认能不能只改绑定（`rebind.ready`，这时还没取任何锁），
过完原有的校验、锁住员工、核对版本之后，条件仍成立就在同一个事务里改绑定并返回；否则一行不改地走原来的
流程。所以这个任务之后，手动切换在条件成立时就已经是只改绑定了，调用方一处都不用改。

会话在这里的处理（`rebind.carry_sessions`，持有员工行锁、不连节点）：这种 AI 的会话都原样留着，并让
`inherited_from` 指向自己（首轮把原对话交给驱动备用）；`ready.confirmed` 里确认过、确认之后活跃时间没变的
直接续用；其余记下原生记录还在原实例上（任务 3 会在它们的第一轮接过来）；后台任务还在跑的会话换新。

**Files:**
- Modify: `coreman/core/bots/rebind.py`（import、`catch_up` 之前加 `carry_sessions`）
- Modify: `coreman/core/bots/switch_relay.py`（import、`SwitchResult`、新增 `rebind_bound`、`switch_relay`）
- Modify: `coreman/runtime/worker/relay_switch.py`（作业结果里带上 `rebind`）
- Test: `tests/api/test_workspace_migration.py`（追加）

**Interfaces:**
- Consumes（任务 1）：`sessions.mark_rebound(...)`、`sessions.rebound_of(row)`、`sessions.Rebound`。
- Consumes（任务 2）：`rebind.Ready`（`confirmed` 是确认过的 relay 会话 → 确认之前的活跃时间）、`rebind.ready(session, *, bot, target, requested, cipher) -> Ready | None`、`rebind.qualifies(session, bot, old, target) -> bool`。
- Consumes（任务 3）：`rebind.catch_up(...)`（测试里用它验证留了记号的会话接得过来）；`tests/api/test_workspace_migration.py` 里的 `_rebind_scene`、`_catch_up`、`COPY_ONE_SESSION`。
- Consumes（已有）：`reserve_workspace(session, relay_id, directory, *, bot_id)`；`sessions.carry_over(session, bot_id, *, backend, keep)`（`keep` 里的会话原样续用并记下 `inherited_from == relay_session_id`，其余换新并进沿革）；`can_switch_relay`、`visible_to`（`switch_relay.py` 里已导入）；`record_audit`、`diff_dict`、`notify_bot_changed`、`fit_effort`、`load_catalog`。
- Produces: `async rebind.carry_sessions(session, bot, backend, ready) -> tuple[int, int]`（会话总数，原样留着的个数）。
- Produces: `SwitchResult.rebind: bool = False`（最后一个字段）。
- Produces: `switch_relay.rebind_bound(session, *, bot, target, ready, new_model, actor, ip, automatic=False) -> SwitchResult | None`——调用方必须已经过了 `validate_switch` 并锁住员工行；返回 `None` 表示条件不再成立、什么都没改；不提交。
- Produces: 切换作业的 `result` 在只改绑定时多一个键 `"rebind": true`（别的时候没有这个键）；审计 `bot.switch_relay` 的 `diff` 多一项 `"rebind": [null, true]`。
- Produces（测试助手，任务 7 还要用）：`tests/api/test_workspace_migration.py` 里的 `REBIND_OPERATIONS`、`_sessions_by_key`。

- [ ] **Step 1: 写失败的测试**

`_rebind_scene`、`_catch_up`、`COPY_ONE_SESSION` 是任务 3 在这个文件里加的；`_claim`、`login_existing`、`tasks`、`utcnow`、`timedelta`、`select`、`User`、`uuid`、`pytest` 都已在文件开头导入或定义：

追加到 `tests/api/test_workspace_migration.py` 末尾：

```python
# ---- 只改绑定：switch_relay 在条件成立时不隔离、不等、不搬 ----

# 只改绑定时平台对节点的全部调用：两台各 ping 一次，建、查、删一个探测文件，再各问一次镜像。
REBIND_OPERATIONS = [
    "ping",
    "ping",
    "workspace-probe",
    "workspace-probe",
    "workspace-probe",
    "session-mirror-status",
    "session-mirror-status",
]


async def _sessions_by_key(db_session, bot):
    from coreman.core.chat import sessions

    rows = {row.session_key: row for row in await sessions.list_for_bot(db_session, bot.id)}
    for row in rows.values():
        await db_session.refresh(row)
    return rows


async def test_shared_storage_switch_only_rebinds_and_does_not_wait_for_the_running_turn(
    client, db_engine, db_session, monkeypatch, tmp_path
):
    """开关开着、两头都能镜像、目标看得到同一份目录：不隔离、不等手上这一轮、不搬任何东西。"""
    from coreman.core.chat import sessions
    from coreman.core.db.models import AuditLog
    from runtime_daemon import state_mirror as node_mirror

    bot, old, target, agents, seen, mirrored, plain = await _rebind_scene(
        db_session, tmp_path, monkeypatch
    )
    directory = bot.working_dir
    # 手上有一轮在跑：原来的流程会因此拒绝（或在后台作业里等它跑完）。
    running = await tasks.enqueue(db_session, tasks.NewTask(bot_id=bot.id, kind="chat"))
    running.status = "running"
    await db_session.commit()
    await login_existing(client, db_session, await db_session.get(User, bot.created_by))

    response = await client.post(
        f"/api/admin/bots/{bot.id}/switch-relay",
        json={"relay_server_id": str(target.id), "workspace_mode": "copy"},
        headers={"If-Match": str(bot.version)},
    )

    assert response.status_code == 200, response.text
    assert response.json()["data"]["memory_status"] == "unchanged"
    assert [op for op, _ in seen] == REBIND_OPERATIONS
    await db_session.refresh(bot)
    assert bot.relay_server_id == target.id and bot.working_dir == directory
    # 从头到尾没有进过迁移隔离。
    assert bot.workspace_state == "ready" and bot.workspace_operation_id is None
    assert bot.workspace_phase is None and bot.workspace_target_relay_id is None
    rows = await _sessions_by_key(db_session, bot)
    # 两个会话都原样留着，并把续接文本留给驱动备用（inherited_from 指向自己）。
    assert str(rows["u1"].relay_session_id) == mirrored and rows["u1"].lineage == []
    assert str(rows["u2"].relay_session_id) == plain and rows["u2"].lineage == []
    assert str(rows["u1"].inherited_from) == mirrored and str(rows["u2"].inherited_from) == plain
    # u1：两头节点当场确认过镜像，直接续用——目标实例开轮前从同一份目录里的镜像恢复。
    assert sessions.rebound_of(rows["u1"]) is None
    assert node_mirror.restore(agents[target.id], directory, mirrored) == "restored"
    # u2：没有镜像，记下原生记录还在原实例上；它的第一轮开轮前照原来的方式搬过来。
    assert sessions.rebound_of(rows["u2"]) == sessions.Rebound(old.id, directory)
    seen.clear()
    assert await _catch_up(db_engine, db_session, bot, old, target, plain) is True
    assert [op for op, _ in seen] == COPY_ONE_SESSION
    audit = (
        await db_session.execute(select(AuditLog).where(AuditLog.action == "bot.switch_relay"))
    ).scalar_one()
    assert audit.diff["rebind"] == [None, True]
    assert audit.diff["relay_server_id"] == [str(old.id), str(target.id)]
    assert "working_dir" not in audit.diff


@pytest.mark.parametrize("missing", ["setting", "source", "target"])
async def test_shared_storage_switch_is_unchanged_without_the_setting_or_a_capability(
    client, db_session, monkeypatch, tmp_path, missing
):
    """开关关着，或任意一头的节点没声明能力：走原来的流程，发给节点的命令和以前一样。"""
    from coreman.core.chat import sessions
    from coreman.core.db.models import RuntimeNode, Setting

    bot, old, target, agents, seen, mirrored, plain = await _rebind_scene(
        db_session, tmp_path, monkeypatch
    )
    if missing == "setting":
        row = await db_session.get(Setting, "session_state_mirror")
        await db_session.delete(row)
    else:
        relay = old if missing == "source" else target
        node = await db_session.get(RuntimeNode, relay.runtime_node_id)
        claude = {k: v for k, v in node.capabilities["claude"].items() if k != "state_mirror_v1"}
        node.capabilities = {**node.capabilities, "claude": claude}
    await db_session.commit()
    await login_existing(client, db_session, await db_session.get(User, bot.created_by))

    response = await client.post(
        f"/api/admin/bots/{bot.id}/switch-relay",
        json={"relay_server_id": str(target.id), "workspace_mode": "copy"},
        headers={"If-Match": str(bot.version)},
    )

    assert response.status_code == 200, response.text
    operations = [op for op, _ in seen]
    expected = [
        "ping",
        "workspace-info",
        "ping",
        "ping",
        "workspace-probe",
        "workspace-probe",
        "workspace-probe",
        "ping",
        "read-memory",
        "workspace-init",
        "ping",
        "ping",
        "ping",
    ]
    assert operations[: len(expected)] == expected
    # 之后是逐个搬会话的那一段：开关关着时两个会话都搬；开着时有镜像的那个由两头节点确认后不搬。
    tail = operations[len(expected) :]
    if missing == "setting":
        assert sorted(tail) == sorted(["session-export", *["session-read", "session-import"] * 2])
    else:
        assert tail == [
            "session-mirror-status",
            "session-mirror-status",
            "session-export",
            "session-read",
            "session-import",
        ]
    await db_session.refresh(bot)
    assert bot.relay_server_id == target.id and bot.workspace_state == "ready"
    # 原来的流程不留「原生记录还在原实例上」的记号：会话文件在切换里就搬完了。
    rows = await _sessions_by_key(db_session, bot)
    assert all(sessions.rebound_of(row) is None for row in rows.values())


async def test_rebind_leaves_background_work_running_and_does_not_keep_that_session(
    client, db_session, monkeypatch, tmp_path
):
    """还在后台阶段的会话：那一段留在原实例上跑完、不关；这个会话换新，不在目标实例上续同一个。"""
    from coreman.core.chat import sessions
    from coreman.core.db.models import BackgroundRun, OutboxItem, Task

    bot, old, target, agents, seen, mirrored, plain = await _rebind_scene(
        db_session, tmp_path, monkeypatch
    )
    run = BackgroundRun(
        bot_id=bot.id,
        session_key="u1",
        relay_session_id=uuid.UUID(mirrored),
        origin_task_id=1,
        owner_platform_user_id="ou_owner",
        node_id=old.runtime_node_id,
        relay_server_id=old.id,
        platform="feishu",
        chat_id="oc_chat",
        chat_type="single",
        tasks=[{"id": "a", "description": "任务a", "status": "running"}],
        deadline=utcnow() + timedelta(hours=1),
        card_ref={"task_id": 1},
    )
    db_session.add(run)
    await db_session.commit()
    await login_existing(client, db_session, await db_session.get(User, bot.created_by))

    response = await client.post(
        f"/api/admin/bots/{bot.id}/switch-relay",
        json={"relay_server_id": str(target.id), "workspace_mode": "copy"},
        headers={"If-Match": str(bot.version)},
    )

    assert response.status_code == 200, response.text
    assert [op for op, _ in seen] == REBIND_OPERATIONS
    await db_session.refresh(run)
    assert run.state == "running" and run.close_requested_at is None
    assert run.relay_server_id == old.id
    # 没有发关闭指令，也没有「后台任务已停止」的通知。
    assert (await db_session.execute(select(Task).where(Task.bot_id == bot.id))).all() == []
    assert (await db_session.execute(select(OutboxItem))).all() == []
    rows = await _sessions_by_key(db_session, bot)
    assert str(rows["u1"].relay_session_id) != mirrored
    assert rows["u1"].lineage == [{"id": mirrored, "backend": "claude"}]
    assert sessions.rebound_of(rows["u1"]) is None


async def test_session_that_opened_a_turn_after_it_was_confirmed_is_left_to_its_first_turn(
    db_engine, db_session, monkeypatch, tmp_path
):
    """两头节点确认镜像之后、锁住员工之前，这个会话又开了一轮（那一轮在原实例上跑）：当场的确认
    作废，记下原生记录还在原实例上，等它的下一轮再接。"""
    from coreman.core.bots import switch_relay as domain
    from coreman.core.chat import sessions
    from coreman.core.db.models import ChatSession
    from coreman.core.db.session import make_session_factory

    bot, old, target, agents, seen, mirrored, plain = await _rebind_scene(
        db_session, tmp_path, monkeypatch
    )
    directory = bot.working_dir
    original = domain.validate_switch

    async def a_turn_opens(session, **kwargs):
        # 校验在确认之后、锁员工之前：这时另一条连接上有一轮开了（开轮会刷新会话的活跃时间）。
        async with make_session_factory(db_engine)() as other:
            row = await other.get(ChatSession, (bot.id, "u1"))
            row.last_active_at = utcnow()
            await other.commit()
        return await original(session, **kwargs)

    monkeypatch.setattr(domain, "validate_switch", a_turn_opens)
    actor = await db_session.get(User, bot.created_by)

    result = await domain.switch_relay(
        db_session, bot=bot, target=target, model=None, actor=actor, member_ids=set(), ip=None
    )
    await db_session.commit()

    assert result.rebind is True and [op for op, _ in seen] == REBIND_OPERATIONS
    assert (result.sessions_total, result.sessions_native) == (2, 2)
    rows = await _sessions_by_key(db_session, bot)
    assert str(rows["u1"].relay_session_id) == mirrored
    assert sessions.rebound_of(rows["u1"]) == sessions.Rebound(old.id, directory)


@pytest.mark.parametrize("change", ["setting", "capability", "directory", "busy", "occupied"])
async def test_rebind_changes_nothing_when_a_condition_no_longer_holds_under_the_lock(
    db_session, monkeypatch, tmp_path, change
):
    """取锁之前确认过可以只改绑定，锁住员工时条件已经变了：返回 None，绑定与会话一点没动。"""
    from coreman.core.bots import rebind
    from coreman.core.bots import switch_relay as domain
    from coreman.core.chat import sessions
    from coreman.core.db.models import Bot, RuntimeNode, Setting

    bot, old, target, agents, seen, mirrored, plain = await _rebind_scene(
        db_session, tmp_path, monkeypatch
    )
    actor = await db_session.get(User, bot.created_by)
    ready = await rebind.ready(db_session, bot=bot, target=target, requested=None, cipher=None)
    assert ready is not None and set(ready.confirmed) == {uuid.UUID(mirrored)}
    if change == "setting":
        await db_session.delete(await db_session.get(Setting, "session_state_mirror"))
    elif change == "capability":
        node = await db_session.get(RuntimeNode, target.runtime_node_id)
        node.capabilities = {**node.capabilities, "claude": {"installed": True, "login": "ready"}}
    elif change == "directory":
        bot.working_dir = bot.working_dir + "-moved"
    elif change == "busy":
        bot.workspace_state = "busy"
    else:
        # 目标节点上的同一个目录被另一位员工占了。
        db_session.add(
            Bot(
                bot_key="demo-bot",
                platform="wecom",
                name="demo-bot",
                created_by=actor.id,
                relay_server_id=target.id,
                model=bot.model,
                working_dir=bot.working_dir,
                credentials_enc="enc:v1:x",
            )
        )
    await db_session.commit()
    await db_session.refresh(bot, with_for_update=True)

    rebound = await domain.rebind_bound(
        db_session, bot=bot, target=target, ready=ready, new_model=bot.model, actor=actor, ip=None
    )
    await db_session.commit()

    assert rebound is None
    await db_session.refresh(bot)
    assert bot.relay_server_id == old.id
    rows = await _sessions_by_key(db_session, bot)
    assert {str(row.relay_session_id) for row in rows.values()} == {mirrored, plain}
    assert all(sessions.rebound_of(row) is None for row in rows.values())
    assert all(row.inherited_from is None for row in rows.values())


async def test_switch_runs_the_ordinary_flow_when_the_rebind_is_called_off(
    db_engine, db_session, monkeypatch, tmp_path
):
    """锁住员工之后只改绑定不成立了：这次切换照原来的流程做完（隔离、初始化目录、搬会话）。"""
    from coreman.core.bots import switch_relay as domain
    from coreman.core.db.models import Setting
    from coreman.core.db.session import make_session_factory

    bot, old, target, agents, seen, mirrored, plain = await _rebind_scene(
        db_session, tmp_path, monkeypatch
    )
    original = domain.validate_switch

    async def setting_turned_off(session, **kwargs):
        async with make_session_factory(db_engine)() as other:
            await other.delete(await other.get(Setting, "session_state_mirror"))
            await other.commit()
        return await original(session, **kwargs)

    monkeypatch.setattr(domain, "validate_switch", setting_turned_off)
    actor = await db_session.get(User, bot.created_by)

    result = await domain.switch_relay(
        db_session, bot=bot, target=target, model=None, actor=actor, member_ids=set(), ip=None
    )
    await db_session.commit()

    operations = [op for op, _ in seen]
    assert result.rebind is False and operations[: len(REBIND_OPERATIONS)] == REBIND_OPERATIONS
    assert {"workspace-info", "workspace-init", "session-export"} <= set(operations)
    await db_session.refresh(bot)
    assert bot.relay_server_id == target.id and bot.workspace_state == "ready"


async def test_switch_does_not_call_any_node_for_someone_who_may_not_switch(
    db_session, monkeypatch, tmp_path
):
    from coreman.core.bots import switch_relay as domain

    bot, old, target, agents, seen, mirrored, plain = await _rebind_scene(
        db_session, tmp_path, monkeypatch
    )
    stranger = User(login_name="stranger", display_name="stranger")
    db_session.add(stranger)
    await db_session.commit()

    with pytest.raises(domain.SwitchError) as refused:
        await domain.switch_relay(
            db_session,
            bot=bot,
            target=target,
            model=None,
            actor=stranger,
            member_ids=set(),
            ip=None,
        )

    assert refused.value.status == 403 and seen == []


async def test_background_switch_job_only_rebinds_and_says_so(
    client, db_session, db_engine, monkeypatch, tmp_path
):
    """管理台、命令行走的后台切换作业：条件成立时作业里只改绑定，结果里带 rebind。"""
    from coreman.runtime.worker.relay_switch import RelaySwitchHandler
    from tests.integration.worker_helpers import build_ctx

    bot, old, target, agents, seen, mirrored, plain = await _rebind_scene(
        db_session, tmp_path, monkeypatch
    )
    await login_existing(client, db_session, await db_session.get(User, bot.created_by))
    response = await client.post(
        f"/api/admin/bots/{bot.id}/switch-relay?background=true",
        json={
            "relay_server_id": str(target.id),
            "workspace_mode": "copy",
            "target_directory": bot.working_dir,
        },
        headers={"If-Match": str(bot.version)},
    )
    assert response.status_code == 202, response.text
    claimed = await _claim(db_session)
    assert claimed is not None and claimed.id == response.json()["data"]["task_id"]

    await RelaySwitchHandler().run(build_ctx(db_engine, claimed))

    assert [op for op, _ in seen] == REBIND_OPERATIONS
    status = await client.get(f"/api/admin/bots/{bot.id}/switch-jobs/{claimed.id}")
    result = status.json()["data"]["result"]
    assert result["ok"] is True and result["rebind"] is True
    assert result["new_relay_id"] == str(target.id) and result["memory_status"] == "unchanged"
    await db_session.refresh(bot)
    assert bot.relay_server_id == target.id and bot.workspace_state == "ready"
```

- [ ] **Step 2: 跑测试确认失败**

Run: `uv run pytest tests/api/test_workspace_migration.py -q -k "only_rebinds or unchanged_without or leaves_background or after_it_was_confirmed or no_longer_holds or called_off or may_not_switch"`
Expected: 10 个 FAIL、4 个 PASS。
- FAIL：`test_shared_storage_switch_only_rebinds_and_does_not_wait_for_the_running_turn`（返回 409「机器人还有任务在执行」——原来的流程要求员工空闲）；`test_rebind_leaves_background_work_running_and_does_not_keep_that_session` 与 `test_background_switch_job_only_rebinds_and_says_so`（节点调用序列是原来那一长串，不是 `REBIND_OPERATIONS`）；`test_session_that_opened_a_turn_after_it_was_confirmed_is_left_to_its_first_turn` 与 `test_switch_runs_the_ordinary_flow_when_the_rebind_is_called_off`（`AttributeError: 'SwitchResult' object has no attribute 'rebind'`）；`test_rebind_changes_nothing_when_a_condition_no_longer_holds_under_the_lock` 的五组参数（`AttributeError: … has no attribute 'rebind_bound'`）。
- 这时就是 PASS 的 4 个：`test_shared_storage_switch_is_unchanged_without_the_setting_or_a_capability`（三组参数：它钉住的是原来的流程发给节点的命令序列，这三组是在没改过的代码上量出来的，改完之后必须仍然 PASS）；`test_switch_does_not_call_any_node_for_someone_who_may_not_switch`（没有权限的人今天也不会触发节点调用，改完之后必须仍然如此）。

- [ ] **Step 3: 带锁改绑时处理会话（`rebind.carry_sessions`）**

import：

`coreman/core/bots/rebind.py`，把

```python
from coreman.core.chat import chat_logs, sessions
from coreman.core.crypto import Cipher
from coreman.core.db.models import Bot, ChatSession, RelayServer, RuntimeNode
from coreman.core.errors import ApiError
```

改成：

```python
from coreman.core.chat import chat_logs, sessions
from coreman.core.crypto import Cipher
from coreman.core.db.models import BackgroundRun, Bot, ChatSession, RelayServer, RuntimeNode
from coreman.core.errors import ApiError
```

在 `catch_up` 之前加：

`coreman/core/bots/rebind.py`，把

```python
async def catch_up(
```

改成：

```python
async def carry_sessions(
    session: AsyncSession, bot: Bot, backend: str, ready: Ready
) -> tuple[int, int]:
    """改绑时处理这位员工的会话（调用方持有员工行锁，不连节点）。返回（会话总数，原样留着的
    个数）。

    - 这种 AI（`backend`）的会话都原样留着、首轮把原对话交给驱动备用；只有后台任务还在跑的
      例外：那个进程留在原实例上接着写它，换新会话、首轮带上原对话。
    - 留着的里面，`ready.confirmed` 确认过、确认之后又没开过轮（活跃时间没变）的直接续用；其余
      记下原生记录还在原实例上，各自的第一轮开轮前再接（`catch_up`）。早先已经记着更早一个实例
      的不改。
    """
    rows = list(
        await session.scalars(
            select(ChatSession)
            .where(ChatSession.bot_id == bot.id)
            .execution_options(populate_existing=True)
        )
    )
    background = set(
        await session.scalars(
            select(BackgroundRun.relay_session_id).where(
                BackgroundRun.bot_id == bot.id, BackgroundRun.state == "running"
            )
        )
    )
    keep = {
        row.relay_session_id
        for row in rows
        if row.backend == backend and row.relay_session_id not in background
    }
    waiting = {
        row.relay_session_id
        for row in rows
        if row.relay_session_id in keep
        and ready.confirmed.get(row.relay_session_id) != row.last_active_at
    }
    await sessions.carry_over(session, bot.id, backend=backend, keep=keep)
    await sessions.mark_rebound(
        session,
        bot.id,
        relay_sessions=waiting,
        relay_id=ready.source_relay_id,
        directory=ready.source_dir,
    )
    return len(rows), len(keep)


async def catch_up(
```

说明：

- 读会话用 `populate_existing=True`：要的是此刻库里的活跃时间（调用方持有员工行锁，开轮的事务这时插不进来），不是这个数据库会话早先读到的旧值。
- `ready.confirmed.get(…) != row.last_active_at`：没确认过的（取不到）和确认之后又开过轮的（时间变了）都进 `waiting`。
- `mark_rebound` 不覆盖已有的有效记号（任务 1）：早先一次改绑留下、还没接过来的会话，原生记录仍在更早的那个实例上。

- [ ] **Step 4: import 与返回值**

`coreman/core/bots/switch_relay.py` 的 import 两处：

`coreman/core/bots/switch_relay.py`，把

```python
)
from coreman.core.audit import diff_dict, record_audit
from coreman.core.bots.events import notify_bot_changed
```

改成：

```python
)
from coreman.core.audit import diff_dict, record_audit
from coreman.core.bots import rebind
from coreman.core.bots.events import notify_bot_changed
```

`coreman/core/bots/switch_relay.py`，把

```python
    validate_model_for_relay,
)
from coreman.core.bots.workspace_transfer import (
```

改成：

```python
    validate_model_for_relay,
)
from coreman.core.bots.workspace import reserve_workspace
from coreman.core.bots.workspace_transfer import (
```

`SwitchResult` 的新字段加在最后（后面要是已经有别的期加的字段，就加在它们之后）：

`coreman/core/bots/switch_relay.py`，把

```python
    sessions_total: int = 0
    sessions_native: int = 0
```

改成：

```python
    sessions_total: int = 0
    sessions_native: int = 0
    # 这次是只改绑定（见 core/bots/rebind.py）：没有隔离、没有等待，也没有搬任何东西。
    rebind: bool = False
```

- [ ] **Step 5: 在一个事务里改绑定**

在 `switch_relay` 之前加一个函数：

`coreman/core/bots/switch_relay.py`，把

```python
async def switch_relay(
```

改成：

```python
async def rebind_bound(
    session: AsyncSession,
    *,
    bot: Bot,
    target: RelayServer,
    ready: rebind.Ready,
    new_model: str,
    actor: User,
    ip: str | None,
    automatic: bool = False,
) -> SwitchResult | None:
    """只改绑定（条件与效果见 core/bots/rebind.py）。

    调用方已经过了 `validate_switch`、锁住了员工这一行并做完自己的复查。这里在同一个事务里把
    `ready` 确认过的条件带锁再看一遍，然后改绑定、处理会话、记审计；不调任何节点，不改
    `workspace_state`。条件不再成立时返回 None，什么都没改，调用方照原来的流程换。提交由调用方做，
    所以要么整个改成，要么一点没改。
    """
    old = await session.get(RelayServer, ready.source_relay_id)
    if (
        old is None
        or bot.relay_server_id != ready.source_relay_id
        or bot.working_dir != ready.source_dir
        or bot.workspace_state != "ready"
        or not await rebind.qualifies(session, bot, old, target)
    ):
        return None
    try:
        await reserve_workspace(session, target.id, ready.directory, bot_id=bot.id)
    except ApiError:
        # 目录被别的员工占着、项目主目录正在改：原来的流程会报出同样的原因。
        return None
    catalog = await load_catalog(session)
    old_model, old_effort, old_directory = bot.model, bot.effort_level, bot.working_dir
    # 以下只改内存里的行，由调用方一次提交。
    bot.working_dir = ready.directory
    bot.relay_server_id, bot.model = target.id, new_model
    if bot.effort_level:
        bot.effort_level = fit_effort(new_model, bot.effort_level, catalog)
    # 还在后台阶段的会话不关：进程留在原实例上跑完，观察与控制按那一段自己记的实例走。
    total, kept = await rebind.carry_sessions(session, bot, old.model_provider, ready)
    await record_audit(
        session,
        action="bot.switch_relay",
        actor_id=None if automatic else actor.id,
        actor_login="auto-switch" if automatic else actor.login_name,
        target_type="bot",
        target_id=str(bot.id),
        diff=diff_dict(
            {
                "working_dir": old_directory,
                "relay_server_id": str(old.id),
                "model": old_model,
                "effort_level": old_effort,
                "rebind": None,
            },
            {
                "working_dir": ready.directory,
                "relay_server_id": str(target.id),
                "model": new_model,
                "effort_level": bot.effort_level,
                "rebind": True,
            },
        ),
        ip=ip,
    )
    await notify_bot_changed(session, bot.id)
    return SwitchResult(
        old.id,
        target.id,
        old_model,
        new_model,
        bot.effort_level,
        sessions_total=total,
        sessions_native=kept,
        rebind=True,
    )


async def switch_relay(
```

这个函数里每一处的理由：

- 开头那组判断是「带锁再看一遍」：员工还在 `ready` 确认时的那个实例和目录上、工作目录状态是 `ready`（没有别的迁移或初始化在进行）、开关和两头节点的能力此刻仍然成立。任何一条不成立都返回 `None`，调用方接着走原来的流程，由那边去拒绝或接手。
- `reserve_workspace` 取目标节点的目录锁并检查目录没有和别的员工重叠。它排在「节点锁（`validate_switch` 里）→ 员工行锁」之后，与原来的流程（`target_path`）同一个顺序。占不了就返回 `None`：原来的流程会报出同样的原因。
- 到 `reserve_workspace` 为止只读不写；之后才改内存里的行：中途不成立时没有任何半截改动。
- 不调 `background_runs.close_for_bot`、不调 `reinstall_after_switch`、不碰 `workspace_state` 与 `workspace_*` 那几列：还是同一份目录，技能代码与记忆都在目录里；后台阶段留在原实例上跑完。
- 同一种 AI，会话的后端不变（`old.model_provider`）；`validate_switch` 可能把模型换成目标实例提供的另一个模型，那不影响会话。
- 审计里多记一项 `rebind`，看得出这次没有搬东西。

- [ ] **Step 6: `switch_relay` 先试只改绑定**

`switch_relay` 的说明末尾与函数体开头：

`coreman/core/bots/switch_relay.py`，把

```python
    见 `validate_switch` 的 `unattended`），审计里的操作人记成平台（auto-switch），不记到创建人
    头上。
    """
    new_model = await validate_switch(
```

改成：

```python
    见 `validate_switch` 的 `unattended`），审计里的操作人记成平台（auto-switch），不记到创建人
    头上。

    目标看得到同一份工作目录、会话状态又镜像在目录里时只改绑定（见 core/bots/rebind.py）：
    不隔离、不等手上这一轮、不调 `prepare_switch`。条件在取锁之前确认一次（要探测节点），锁住
    员工之后再看一遍；任何一条不成立就照下面原来的流程换。
    """
    ready = None
    if can_switch_relay(actor, bot, member_ids) and visible_to(bot, actor):
        # 没有权限的人下面的校验会拒绝：不为他去连节点。
        ready = await rebind.ready(
            session, bot=bot, target=target, requested=target_directory, cipher=cipher
        )
    new_model = await validate_switch(
```

同一个函数里，核对版本之后：

`coreman/core/bots/switch_relay.py`，把

```python
    if bot.version != expected_version:
        raise SwitchError(409, "机器人已被其他操作修改，请刷新后重试", VERSION_CONFLICT)
    changing_directory = bool(target_directory and target_directory != bot.working_dir)
```

改成：

```python
    if bot.version != expected_version:
        raise SwitchError(409, "机器人已被其他操作修改，请刷新后重试", VERSION_CONFLICT)
    if ready is not None:
        rebound = await rebind_bound(
            session,
            bot=bot,
            target=target,
            ready=ready,
            new_model=new_model,
            actor=actor,
            ip=ip,
            automatic=automatic,
        )
        if rebound is not None:
            return rebound
    changing_directory = bool(target_directory and target_directory != bot.working_dir)
```

`rebind.ready` 放在 `validate_switch` 之前，是因为 `validate_switch` 会取目标节点的锁（事务级），连节点不能在持有它的时候做。正因为它在权限校验之前，先用两个不读库的判断挡掉没有权限的人（他们下面会被拒绝），并且 `ready` 对节点只读、只动探测文件。`ready` 对「目标为空」「换到当前这台（只换模型）」直接返回 `None`，不读库。开关关着时它只多读一行设置，之后的代码路径与原来逐行相同。

- [ ] **Step 7: 作业结果里说明这次是只改绑定**

`coreman/runtime/worker/relay_switch.py`，切换成功的那个分支里：

`coreman/runtime/worker/relay_switch.py`，把

```python
                    "memory_status": result.memory_status,
                }
                lost = result.sessions_total - result.sessions_native
```

改成：

```python
                    "memory_status": result.memory_status,
                }
                if result.rebind:
                    # 只改绑定：没有隔离、没有等待，管理台与命令行据此说明。
                    outcome["rebind"] = True
                lost = result.sessions_total - result.sessions_native
```

- [ ] **Step 8: 跑测试确认通过**

Run: `uv run pytest tests/api/test_workspace_migration.py -q`
Expected: 全部 PASS。

- [ ] **Step 9: 回归**

Run: `uv run pytest tests/integration/test_rebind.py tests/integration/test_rebind_turns.py tests/integration/test_switch_jobs.py tests/integration/test_rate_limit_switch.py tests/integration/test_auto_switch_act.py tests/integration/test_auto_switch_turns.py tests/integration/test_background_runs.py tests/api/test_bots_extra.py tests/api/test_switch_jobs_api.py tests/api/test_admin_cli_bot_extras.py tests/api/test_admin_cli_more.py tests/api/test_memory_transfer.py tests/unit/test_assistant_sealed_ledger.py -q`
Expected: 全部 PASS，不需要改任何已有断言。

- [ ] **Step 10: 静态检查**

Run: `uv run ruff check coreman tests/api/test_workspace_migration.py && uv run ruff format --check coreman tests/api/test_workspace_migration.py && uv run mypy coreman`

- [ ] **Step 11: Commit**

```bash
git add coreman/core/bots/rebind.py coreman/core/bots/switch_relay.py coreman/runtime/worker/relay_switch.py tests/api/test_workspace_migration.py
# 标题：feat(runtime): 目标在另一台节点上看得到同一份工作目录时，换运行时只改绑定
git commit -F <提交信息文件>
```

---

### Task 5: 平台——排方案时标出「只改绑定」的候选

`plan_switch` 排出的候选多一个提示 `rebind`：另一台节点上的同一份目录（`runtime_node_links` 里记着共享）、
同一种 AI（Claude 或 Codex）、两头节点都声明了状态镜像，而且开关开着。它只是提示——不改变排序，动手前
还要现场探测、带锁再判。实际上只有第 2 层里的一部分候选会被标上：第 4 层换了底座，带不走原生会话；
OpenCode 与同一台节点上的候选不走只改绑定（ruling 1）。

**Files:**
- Modify: `coreman/core/bots/auto_switch.py`（import、`Candidate`、`plan_switch`）
- Test: `tests/integration/test_auto_switch_plan.py`（追加）

**Interfaces:**
- Consumes（任务 2）：`rebind.matches(bot, old, here, target, there) -> bool`（同步、不读库）。
- Consumes（第 3a 期）：`state_mirror.enabled(session) -> bool`。
- Produces: `Candidate.rebind: bool = False`（最后一个字段；`as_json()` 里带这个键，`from_json()` 对没有这个键的旧载荷按 `False`）。`plan_switch` 的排序不变；开关只在遇到第一个「同一份目录且 `matches`」的候选时读一次，没有这样的候选就不读。

- [ ] **Step 1: 写失败的测试**

`home`、`brief`、`S1` 是这个文件里已有的；`backend`、`seat`、`other_relay`、`account_quota`、`node_links`、`RuntimeNode`、`seed_bot` 已在文件开头导入：

追加到 `tests/integration/test_auto_switch_plan.py` 末尾：

```python
async def test_only_same_ai_candidates_on_the_same_directory_are_marked_rebind_only(
    db_session: AsyncSession,
) -> None:
    from coreman.core.bots.auto_switch import Candidate
    from coreman.core.db.models import Setting

    mirror = {"state_mirror_v1": True}
    bot, _, _ = await seed_bot(db_session)
    node = await home(
        db_session,
        bot,
        claude=backend(
            seat("default", "a@example.com", active=True), seat(S1, "b@example.com"), **mirror
        ),
        codex=backend(**mirror),
    )
    await account_quota(db_session, "claude", "b@example.com", used=(20, 30))
    await other_relay(db_session, "node-1", "codex", node=node)
    both = {"claude": backend(**mirror), "codex": backend(**mirror)}
    far = await other_relay(db_session, "node-2", "claude", capabilities=both)
    far_node = await db_session.get(RuntimeNode, far.runtime_node_id)
    await other_relay(db_session, "node-2", "codex", node=far_node)
    near = await other_relay(db_session, "node-3", "claude", capabilities=both)
    near_node = await db_session.get(RuntimeNode, near.runtime_node_id)
    await other_relay(db_session, "node-3", "codex", node=near_node)
    old = await other_relay(db_session, "node-4", "claude")
    for shared in (near, old):
        await node_links.record(
            db_session, node.id, shared.runtime_node_id, True, datetime.now(UTC)
        )
    await db_session.commit()
    tiers = [
        (1, "seat", "node-1", "claude", S1),
        (2, "relay", "node-3", "claude", None),
        (2, "relay", "node-4", "claude", None),
        (3, "relay", "node-2", "claude", None),
        (4, "relay", "node-1", "codex", None),
        (4, "relay", "node-3", "codex", None),
        (5, "relay", "node-2", "codex", None),
    ]

    # 开关默认关：谁都不标，顺序照旧。
    plan = await plan_switch(db_session, bot, datetime.now(UTC))
    assert brief(plan) == tiers and [c.rebind for c in plan] == [False] * 7

    db_session.add(Setting(key="session_state_mirror", value="on"))
    await db_session.commit()
    plan = await plan_switch(db_session, bot, datetime.now(UTC))
    # 顺序不变。只有「另一台节点上的同一份目录 + 同一种 AI + 两头节点都能镜像」的那一个标上：
    # 换席位不用标；node-4 没升级；node-2 是另一份存储；换了 AI 的（第 4、5 层）带不走原生会话，
    # 哪怕是在同一份目录上。
    assert brief(plan) == tiers
    assert [c.rebind for c in plan] == [False, True, False, False, False, False, False]
    marked = plan[1]
    assert marked.relay_id == near.id and marked.as_json()["rebind"] is True
    assert Candidate.from_json(marked.as_json()) == marked
    # 切换作业的载荷可能是升级前排的，没有这个键：按不是算。
    legacy = {k: v for k, v in marked.as_json().items() if k != "rebind"}
    assert Candidate.from_json(legacy).rebind is False


async def test_opencode_candidates_are_never_marked_rebind_only(db_session: AsyncSession) -> None:
    from coreman.core.db.models import Setting

    mirror = {"state_mirror_v1": True}
    bot, relay, _ = await seed_bot(db_session, model="opencode/demo-model")
    relay.model_provider = "opencode"
    node = await home(db_session, bot, opencode=backend(**mirror))
    near = await other_relay(
        db_session, "node-2", "opencode", capabilities={"opencode": backend(**mirror)}
    )
    await node_links.record(db_session, node.id, near.runtime_node_id, True, datetime.now(UTC))
    db_session.add(Setting(key="session_state_mirror", value="on"))
    await db_session.commit()

    plan = await plan_switch(db_session, bot, datetime.now(UTC))

    # OpenCode 的镜像比不出是不是最新的：同一份目录上的同种 AI 也照原来的流程换。
    assert [(c.tier, c.kind, c.rebind) for c in plan] == [(2, "relay", False)]
```

- [ ] **Step 2: 跑测试确认失败**

Run: `uv run pytest tests/integration/test_auto_switch_plan.py -q -k rebind_only`
Expected: 2 个 FAIL，`AttributeError: 'Candidate' object has no attribute 'rebind'`。

- [ ] **Step 3: 候选上的提示**

七处，都在 `coreman/core/bots/auto_switch.py`。import 两处：

`coreman/core/bots/auto_switch.py`，把

```python
from coreman.core.assistants import runtime as assistant_runtime
from coreman.core.assistants.records import inactive_assistant, is_assistant
from coreman.core.bots.permissions import relay_allowed_for_bot
```

改成：

```python
from coreman.core.assistants import runtime as assistant_runtime
from coreman.core.assistants.records import inactive_assistant, is_assistant
from coreman.core.bots import rebind
from coreman.core.bots.permissions import relay_allowed_for_bot
```

`coreman/core/bots/auto_switch.py`，把

```python
from coreman.core.relay.labels import load_nodes
from coreman.core.relay.models import default_model, effective_models, load_catalog
from coreman.core.runtime_nodes.transport import online
```

改成：

```python
from coreman.core.relay.labels import load_nodes
from coreman.core.relay.models import default_model, effective_models, load_catalog
from coreman.core.runtime_nodes import state_mirror
from coreman.core.runtime_nodes.transport import online
```

`Candidate` 的说明末尾：

`coreman/core/bots/auto_switch.py`，把

```python
    `relay_id` 是目标实例。`account` 是给人看的账号。`capacity` 通常只会是 ok / tight / unknown：
    用完的不进候选（`plan_switch(exhausted=True)` 时才列出，`until` 是它预计恢复的时间）；
    unknown 的 `needs_probe` 为真，动手前要先读一次额度。
    """
```

改成：

```python
    `relay_id` 是目标实例。`account` 是给人看的账号。`capacity` 通常只会是 ok / tight / unknown：
    用完的不进候选（`plan_switch(exhausted=True)` 时才列出，`until` 是它预计恢复的时间）；
    unknown 的 `needs_probe` 为真，动手前要先读一次额度。`rebind` 为真表示排方案时看，换过去
    只用改绑定（见 core/bots/rebind.py）：只是提示，不影响排序，动手前还要现场确认。
    """
```

`Candidate` 的新字段加在最后一个字段之后（`until` 后面要是已经有别的期加的字段，就加在它们之后；必须带默认值，排队中的切换作业载荷里没有这个键）：

`coreman/core/bots/auto_switch.py`，把

```python
    bound: int = 0
    until: datetime | None = None
```

改成：

```python
    bound: int = 0
    until: datetime | None = None
    rebind: bool = False
```

`plan_switch` 里，遍历实例之前：

`coreman/core/bots/auto_switch.py`，把

```python
    }
    family = allowed_providers(provider)
    for relay in relays:
```

改成：

```python
    }
    family = allowed_providers(provider)
    # 会话状态镜像开着时，另一台节点上同一份目录、同一种 AI 的候选标成「只改绑定」（见
    # Candidate.rebind）。开关只在遇到第一个这样的候选时读一次。
    mirroring: bool | None = None
    for relay in relays:
```

同一个循环里算出层之后（`current`、`here`、`node`、`same_directory` 都是这个函数里已有的变量）：

`coreman/core/bots/auto_switch.py`，把

```python
        same_directory = node.id == current.runtime_node_id or node.id in shared
        tier = (2 if same_directory else 3) if same_backend else (4 if same_directory else 5)
        out.append(
```

改成：

```python
        same_directory = node.id == current.runtime_node_id or node.id in shared
        tier = (2 if same_directory else 3) if same_backend else (4 if same_directory else 5)
        rebind_only = same_directory and rebind.matches(bot, current, here, relay, node)
        if rebind_only and mirroring is None:
            mirroring = await state_mirror.enabled(session)
        out.append(
```

构造 `Candidate(...)` 的末尾：

`coreman/core/bots/auto_switch.py`，把

```python
                bound=bound.get(relay.id, 0),
                until=room.until,
            )
```

改成：

```python
                bound=bound.get(relay.id, 0),
                until=room.until,
                rebind=bool(rebind_only and mirroring),
            )
```

换席位的候选（第 1 层）不标：它本来就什么都不搬。`_order` 与 `spread` 不要动。

- [ ] **Step 4: 跑测试确认通过，并跑回归**

Run: `uv run pytest tests/integration/test_auto_switch_plan.py tests/integration/test_auto_switch_act.py tests/integration/test_auto_switch_observe.py tests/integration/test_alerts.py tests/api/test_auto_switch_events.py tests/integration/test_rate_limit_switch.py -q`
Expected: 全部 PASS，不需要改任何已有断言。

- [ ] **Step 5: 静态检查**

Run: `uv run ruff check coreman tests/integration/test_auto_switch_plan.py && uv run ruff format --check coreman tests/integration/test_auto_switch_plan.py && uv run mypy coreman`

- [ ] **Step 6: Commit**

```bash
git add coreman/core/bots/auto_switch.py tests/integration/test_auto_switch_plan.py
# 标题：feat(runtime): 排切换方案时标出换过去只用改绑定的候选
git commit -F <提交信息文件>
```

---

### Task 6: 平台——自动切换对标了「只改绑定」的候选当场改绑定

额度用完时，`ensure_capacity` 今天对「换到别的实例」的候选是排一个后台切换作业，这一轮放回队列等它。
对方案里标了 `rebind` 的候选改成当场做：现场确认条件、过校验、锁员工、改绑定、记一条记录，都在
`ensure_capacity` 里完成，返回新的 `Act("rebound")`。条件不成立（探测出来不是同一份目录、探测超时、
开关刚被关掉……）就照原来的方式给这个候选排作业。

`ensure_capacity` 有四个调用方（都经 `ensure_within`），逐个说清楚 `rebound` 之后怎么办：

- **对话开轮前**（`_capacity_before_turn`，所有种类的轮次都会走到）：和换席位一样——这一轮照常开，记一次切换次数。开轮时 `_open` 会重新按员工此刻绑定的实例派发，所以这一轮落在新实例上；会话上有记号时由任务 3 接手。**这是唯一要改代码的调用方**：不改的话，普通消息会掉进「放回队列」的分支，在那里断言失败、被当成自动切换出错处理（这一轮也能开，但次数没记、还多一条告警日志）。第 2b 期「只有普通消息才放回队列」的规则不动：`rebound` 不把任何轮次放回队列。
- **对话轮中撞限**（`_continue_after_limit`，只有普通消息会走到）：不用改。`rebound` 走的是默认分支——回复位置写「正在换一个运行时接着做」，续跑任务立即可认领（不像排了切换作业那样先等 15 秒）。续跑那一轮的本轮说明由开轮时会话的状态决定，也不用改：会话原样接过去了就是 `CONTINUE_NOTE`，并把原对话交给驱动备用；没接过去（换了新会话）就是 `INTERRUPTED_NOTE` 加原对话。
- **定时任务执行前**（`_wait_for_capacity`）：不用改。它只在 `relay` / `wait` 时把这次执行放回队列，`rebound` 和换席位一样直接执行；执行时才取员工绑定的实例。定时任务每次执行用新的 relay 会话，没有会话要接。
- **定时任务撞限之后**（`_after_limit_hit`）：不用改，它不看返回值。

后三处用测试钉住。另外加一个用例钉住只改绑定所依赖的一条已有保证：同一个会话的下一轮，开轮前要等这个会话
更早的任务全部结束（`_wait_superseded`，按员工与会话键、与员工绑定在哪个实例上无关）——改绑定不等手上
这一轮，但不会因此有两台实例同时写同一个原生会话，任务 3 的接手也正是靠它才是安全的。

第 2b 期定下的规则原样保留：加锁顺序是「节点锁（`validate_switch` 里）→ 员工行」；档位在动手前再读；
每个结论各记一条 `auto_switch_events`；持有行锁时不连节点；数据库报错只算这一个候选失败。

**Files:**
- Modify: `coreman/core/bots/auto_switch_act.py`（import、`Act`、新增 `_try_rebind`、`relay_done`、`ensure_capacity`）
- Modify: `coreman/runtime/worker/relay_switch.py`（把「这次是只改绑定」交给 `relay_done`）
- Modify: `coreman/runtime/worker/chat/capacity.py`（`_capacity_before_turn` 里一处）
- Modify: `tests/integration/auto_switch_helpers.py`（末尾追加一个助手）
- Test: `tests/integration/test_auto_switch_act.py`、`tests/integration/test_auto_switch_turns.py`、`tests/integration/test_cron_handler.py`（追加）

**Interfaces:**
- Consumes（任务 2）：`rebind.ready(session, *, bot, target, requested, cipher) -> Ready | None`；`tests/integration/test_rebind.py` 的 `Nodes`。
- Consumes（任务 3）：改绑之后留了记号的会话在第一轮开轮前被接过来（续跑的用例靠它）。
- Consumes（任务 4）：`switch_relay.rebind_bound(session, *, bot, target, ready, new_model, actor, ip, automatic) -> SwitchResult | None`；切换作业结果里的 `rebind`；`SwitchResult.rebind`。
- Consumes（任务 5）：`Candidate.rebind`。
- Consumes（已有，第 2b 期）：`_try_relay`、`_attempt_failed`、`_probe`、`_switch_in_flight`、`_Skip`、`auto_switch.plannable`、`auto_switch.mode(store)`、`auto_switch.record(...)`、`sessions.mark_switch_notice`。
- Produces: `Act.kind` 多一个取值 `"rebound"`（不带别的字段）：刚把员工改绑到看得见同一份目录的另一个实例，这一轮照常跑。
- Produces: `_try_rebind(factory, store, cipher, *, bot_id, trigger, origin, candidate, plan, now) -> Literal["rebound", "unavailable", "in_flight", "failed", "off"]`。
- Produces: 自动切换记录里，只改绑定的那条 `outcome == "switched"`、`kind == "relay"`、`detail.rebind is True`、`detail.model == [旧模型, 新模型]`——当场改的和切换作业里改的都一样。
- Produces: `relay_done(..., rebind: bool = False)`（最后一个参数）。
- Produces: 开轮前得到 `rebound` 时这一轮照常开，任务载荷里的 `auto_switches` 加一。
- Produces（测试助手）：`tests/integration/auto_switch_helpers.py` 里的 `mirror_ready(session, monkeypatch, *relays, **agent)`，返回扮演节点的 `Nodes`。

- [ ] **Step 1: 测试助手**

追加到 `tests/integration/auto_switch_helpers.py` 末尾：

```python
async def mirror_ready(session: AsyncSession, monkeypatch: Any, *relays: RelayServer, **agent: Any):  # type: ignore[no-untyped-def]
    """会话状态镜像开着，这些实例所在的节点都对 Claude 声明了能力，两两已知是同一份目录。
    节点由 `tests.integration.test_rebind.Nodes` 扮演（`agent` 是它的参数：`found` 是现场探测的
    回答，`current` / `available` 是对镜像的回答，`files` 是能搬出来的会话文件），返回它。"""
    from coreman.core.bots import workspace_transfer
    from coreman.core.relay import node_links
    from tests.integration.test_rebind import Nodes

    session.add(Setting(key="session_state_mirror", value="on"))
    nodes = []
    for relay in relays:
        node = await session.get(RuntimeNode, relay.runtime_node_id)
        assert node is not None
        claude = {**(node.capabilities.get("claude") or {}), "state_mirror_v1": True}
        node.capabilities = {**node.capabilities, "claude": claude}
        nodes.append(node)
    for other in nodes[1:]:
        await node_links.record(session, nodes[0].id, other.id, True, datetime.now(UTC))
    await session.commit()
    fake = Nodes(**agent)
    monkeypatch.setattr(workspace_transfer, "call_agent", fake)
    return fake
```

- [ ] **Step 2: 写失败的测试**

`scene`、`act`、`act_live`、`set_live_mode`、`around_validate`、`events`、`switch_tasks`、`run_switch`、`served_model`、`prepared`（自动生效的夹具：把 `prepare_switch` 换成假的并记下调用）都是 `tests/integration/test_auto_switch_act.py` 里已有的：

追加到 `tests/integration/test_auto_switch_act.py` 末尾：

```python
# ---- 只改绑定：目标看得到同一份工作目录、会话状态镜像在目录里 ----

PROBE = ["ping", "ping", "workspace-probe", "workspace-probe", "workspace-probe"]
STATUS = "session-mirror-status"


async def mirrored_session(session: AsyncSession, bot: Bot, key: str = "zs") -> uuid.UUID:
    """一个节点确认过做了状态镜像的会话。"""
    info = await sessions.get_or_create(
        session,
        bot_id=bot.id,
        session_key=key,
        backend="claude",
        ttl_hours=72,
        speaker_user_id=None,
    )
    await sessions.note_state_mirror(
        session,
        bot_id=bot.id,
        session_key=key,
        relay_session_id=info.relay_session_id,
        mirrored=True,
    )
    await session.commit()
    return info.relay_session_id


async def test_candidate_on_the_same_directory_is_rebound_on_the_spot(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    prepared: list[dict],
) -> None:
    from tests.integration.auto_switch_helpers import mirror_ready

    bot, relay, _, _ = await scene(db_session, monkeypatch)
    spare = await other_relay(db_session, "node-2")
    bot.model = await served_model(db_session)
    await db_session.commit()
    probe = await mirror_ready(db_session, monkeypatch, relay, spare)
    sid = await mirrored_session(db_session, bot)
    plain = await sessions.get_or_create(
        db_session,
        bot_id=bot.id,
        session_key="ls",
        backend="claude",
        ttl_hours=72,
        speaker_user_id=None,
    )
    # 手上还有一轮在跑（别的入口的任务）：只改绑定不等它。
    busy = Task(bot_id=bot.id, kind="chat", status="running", payload={})
    db_session.add(busy)
    await db_session.commit()

    assert await act(db_engine, bot, trigger="limit_hit") == Act("rebound")

    await db_session.refresh(bot)
    assert bot.relay_server_id == spare.id
    assert bot.workspace_state == "ready" and bot.workspace_operation_id is None
    # 没有排切换作业，没有走准备目标目录的流程；对节点只做了一次目录探测、各问了一次镜像。
    assert await switch_tasks(db_session) == [] and prepared == []
    assert probe.calls == [*PROBE, STATUS, STATUS]
    # 做过镜像的会话当场确认了，直接续用；另一个也留着，记下原生记录还在原实例上。
    row = await db_session.get(ChatSession, (bot.id, "zs"), populate_existing=True)
    assert row is not None and row.relay_session_id == sid and row.inherited_from == sid
    assert row.switch_notice is None and sessions.rebound_of(row) is None
    other = await db_session.get(ChatSession, (bot.id, "ls"), populate_existing=True)
    assert other is not None and other.relay_session_id == plain.relay_session_id
    assert sessions.rebound_of(other) == sessions.Rebound(relay.id, bot.working_dir)
    (event,) = await events(db_session)
    assert (event.trigger, event.outcome, event.kind, event.tier, event.lossy) == (
        "limit_hit",
        "switched",
        "relay",
        2,
        False,
    )
    assert (event.from_relay_id, event.target_relay_id) == (relay.id, spare.id)
    assert event.detail["rebind"] is True and event.detail["plan"][0]["rebind"] is True
    audit = (
        await db_session.execute(select(AuditLog).where(AuditLog.action == "bot.switch_relay"))
    ).scalar_one()
    assert (audit.actor_id, audit.actor_login) == (None, "auto-switch")
    assert audit.diff["rebind"] == [None, True]
    # 换好之后当前账号有余量：再来一次什么都不做。
    assert await act(db_engine, bot) == Act("healthy")
    assert probe.calls == [*PROBE, STATUS, STATUS]


@pytest.mark.parametrize("problem", ["not-shared", "timeout"])
async def test_candidate_whose_directory_cannot_be_confirmed_gets_a_switch_job(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    prepared: list[dict],
    problem: str,
) -> None:
    from coreman.core.relay import node_links
    from tests.integration.auto_switch_helpers import mirror_ready

    bot, relay, node, _ = await scene(db_session, monkeypatch)
    spare = await other_relay(db_session, "node-2")
    await db_session.commit()
    # 记录里说两台是同一份目录，现场一探测却不是（盘被卸了、换了挂载），或者探测迟迟没有结果。
    probe = await mirror_ready(
        db_session,
        monkeypatch,
        relay,
        spare,
        found=False,
        fail=TimeoutError() if problem == "timeout" else None,
    )

    assert await act(db_engine, bot) == Act("relay", started=True)

    await db_session.refresh(bot)
    assert bot.relay_server_id == relay.id
    assert probe.calls == (PROBE if problem == "not-shared" else PROBE[:3])
    (task,) = await switch_tasks(db_session)
    assert task.payload["target_relay_server_id"] == str(spare.id)
    assert task.payload["auto"]["candidate"]["rebind"] is True
    # 没改成也不算失败：结论由切换作业去记。探测出不是同一份时把记录改了过来。
    assert await events(db_session) == []
    shared = await node_links.shared_with(db_session, node.id)
    assert shared == (set() if problem == "not-shared" else {spare.runtime_node_id})


@pytest.mark.parametrize("missing", ["setting", "capability", "link"])
async def test_candidate_is_queued_as_before_when_rebinding_does_not_apply(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    missing: str,
) -> None:
    from coreman.core.relay import node_links
    from tests.integration.auto_switch_helpers import mirror_ready

    bot, relay, node, _ = await scene(db_session, monkeypatch)
    spare = await other_relay(db_session, "node-2")
    await db_session.commit()
    probe = await mirror_ready(db_session, monkeypatch, relay, spare)
    if missing == "setting":
        await db_session.execute(
            update(Setting).where(Setting.key == "session_state_mirror").values(value="off")
        )
    elif missing == "capability":
        there = await db_session.get(RuntimeNode, spare.runtime_node_id)
        assert there is not None
        there.capabilities = {"claude": backend()}
    else:
        await node_links.record(
            db_session, node.id, spare.runtime_node_id, False, datetime.now(UTC)
        )
    await db_session.commit()

    assert await act(db_engine, bot) == Act("relay", started=True)

    # 排方案时就没有标成只改绑定：不连节点，照原来的方式排切换作业。
    assert probe.calls == []
    (task,) = await switch_tasks(db_session)
    assert task.payload["auto"]["candidate"]["rebind"] is False
    await db_session.refresh(bot)
    assert bot.relay_server_id == relay.id


@pytest.mark.parametrize("when", ["before-probing", "before-locking"])
async def test_rebind_stops_when_the_mode_is_lowered(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, when: str
) -> None:
    from tests.integration.auto_switch_helpers import mirror_ready

    bot, relay, _, _ = await scene(db_session, monkeypatch)
    spare = await other_relay(db_session, "node-2")
    await db_session.commit()
    probe = await mirror_ready(db_session, monkeypatch, relay, spare)

    async def lower(*_args: object, **_kwargs: object) -> None:
        await set_live_mode(db_session, "observe")

    if when == "before-locking":
        around_validate(monkeypatch, lower)
    else:
        # 排完方案、还没动手时档位被调低：不再去探测节点。
        original = auto_switch_act._fresh_plan

        async def plan_then_lower(*args: object, **kwargs: object) -> list:
            found = await original(*args, **kwargs)  # type: ignore[arg-type]
            await lower()
            return found

        monkeypatch.setattr(auto_switch_act, "_fresh_plan", plan_then_lower)
    assert await asyncio.wait_for(act_live(db_engine, bot), 10) == Act("off")
    await db_session.refresh(bot)
    assert bot.relay_server_id == relay.id
    assert await events(db_session) == [] and await switch_tasks(db_session) == []
    assert probe.calls == ([] if when == "before-probing" else PROBE)


async def test_rebind_gives_way_to_a_switch_that_started_meanwhile(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.integration.auto_switch_helpers import mirror_ready

    bot, relay, _, _ = await scene(db_session, monkeypatch)
    spare = await other_relay(db_session, "node-2")
    await db_session.commit()
    await mirror_ready(db_session, monkeypatch, relay, spare)

    async def someone_else(bot_id: uuid.UUID) -> None:
        # 校验之后、锁员工之前，管理台给这位员工排了一个切换作业。
        async with make_session_factory(db_engine)() as other:
            other.add(Task(bot_id=bot_id, kind="relay_switch", status="queued", payload={}))
            await other.commit()

    around_validate(monkeypatch, someone_else)
    assert await asyncio.wait_for(act(db_engine, bot), 10) == Act("relay")
    await db_session.refresh(bot)
    assert bot.relay_server_id == relay.id and await events(db_session) == []
    assert len(await switch_tasks(db_session)) == 1


async def test_rebind_validates_and_checks_the_directory_before_it_locks_the_employee(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.integration.auto_switch_helpers import mirror_ready

    bot, relay, _, _ = await scene(db_session, monkeypatch)
    spare = await other_relay(db_session, "node-2")
    await db_session.commit()
    probe = await mirror_ready(db_session, monkeypatch, relay, spare)
    seen: list[tuple[bool, int]] = []

    async def probe_lock(bot_id: uuid.UUID) -> None:
        # 与管理台同一顺序：连节点、过校验（取节点锁）都在锁员工之前。
        async with make_session_factory(db_engine)() as other:
            try:
                await other.execute(
                    text("SELECT id FROM bots WHERE id = :id FOR UPDATE NOWAIT"), {"id": bot_id}
                )
                seen.append((False, len(probe.calls)))
            except DBAPIError:
                seen.append((True, len(probe.calls)))

    around_validate(monkeypatch, probe_lock)
    assert await act(db_engine, bot) == Act("rebound")
    assert seen == [(False, len(PROBE))]
    assert probe.calls == PROBE


async def test_rebind_refused_by_the_rules_is_recorded_and_the_next_candidate_is_tried(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.integration.auto_switch_helpers import mirror_ready

    bot, relay, _, _ = await scene(db_session, monkeypatch)
    near = await other_relay(db_session, "node-2", used=(10, 5))
    far = await other_relay(db_session, "node-3", used=(30, 30))
    await db_session.commit()
    await mirror_ready(db_session, monkeypatch, relay, near, far)
    original = auto_switch_act.validate_switch

    async def refuse_first(session: AsyncSession, **kwargs: object) -> str:
        if kwargs["target"].id == near.id:  # type: ignore[attr-defined]
            raise switch_relay.SwitchError(422, "目标运行时未注册或不可用")
        return await original(session, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(auto_switch_act, "validate_switch", refuse_first)
    assert await act(db_engine, bot) == Act("rebound")
    await db_session.refresh(bot)
    assert bot.relay_server_id == far.id
    failed, done = await events(db_session)
    assert (failed.outcome, failed.target_relay_id, failed.error) == (
        "failed",
        near.id,
        "目标运行时未注册或不可用",
    )
    assert (done.outcome, done.target_relay_id) == ("switched", far.id)
    assert await switch_tasks(db_session) == []


async def test_failing_to_record_the_result_does_not_undo_the_rebind(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.integration.auto_switch_helpers import mirror_ready

    bot, relay, _, _ = await scene(db_session, monkeypatch)
    spare = await other_relay(db_session, "node-2")
    await db_session.commit()
    await mirror_ready(db_session, monkeypatch, relay, spare)

    async def boom(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr(auto_switch, "record", boom)
    assert await act(db_engine, bot) == Act("rebound")
    await db_session.refresh(bot)
    assert bot.relay_server_id == spare.id and await events(db_session) == []


async def test_first_switch_between_two_nodes_goes_through_a_job_that_only_rebinds(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    prepared: list[dict],
) -> None:
    from sqlalchemy import delete

    from coreman.core.db.models import RuntimeNodeLink
    from coreman.core.relay import node_links
    from tests.integration.auto_switch_helpers import mirror_ready

    bot, relay, node, _ = await scene(db_session, monkeypatch)
    spare = await other_relay(db_session, "node-2")
    bot.model = await served_model(db_session)
    await db_session.commit()
    probe = await mirror_ready(db_session, monkeypatch, relay, spare)
    # 这两台节点还从没探测过：排方案时不知道它们是同一份目录。
    await db_session.execute(delete(RuntimeNodeLink))
    await db_session.commit()

    assert await act(db_engine, bot) == Act("relay", started=True)
    assert probe.calls == []
    (task,) = await switch_tasks(db_session)
    assert task.payload["auto"]["candidate"]["tier"] == 3
    done = await run_switch(db_engine, db_session)

    # 作业里现场探测出是同一份目录：只改绑定，不走准备目标目录的流程。
    assert done.status == "succeeded" and done.result["rebind"] is True
    assert prepared == [] and probe.calls == PROBE
    await db_session.refresh(bot)
    assert bot.relay_server_id == spare.id and bot.workspace_state == "ready"
    (event,) = await events(db_session)
    assert (event.outcome, event.target_relay_id) == ("switched", spare.id)
    assert event.detail["rebind"] is True
    # 探测的结论记了下来：下一次排方案就知道，可以当场改绑定。
    assert await node_links.shared_with(db_session, node.id) == {spare.runtime_node_id}
```

`scene`、`task_row`、`reclaim`、`continuation`、`outcomes`、`sent` 是 `tests/integration/test_auto_switch_turns.py` 里已有的助手；`other_relay`、`chat_task`、`run`、`stream_of`、`turn_block`、`build_ctx`、`_creator_identity`、`FakeRelay`、`fake_relay`、`CONTINUE_NOTE`、`INTERRUPTED_NOTE`、`msg`、`tasks`、`select`、`Task`、`ChatSession` 已在文件开头导入（哪个没有就补到开头的 import 里）：

追加到 `tests/integration/test_auto_switch_turns.py` 末尾：

```python
# ---- 只改绑定：目标看得到同一份工作目录 ----

STATUS = "session-mirror-status"
COPY = ["ping", "ping", "session-export", "session-read", "session-import"]


def acknowledged(monkeypatch: pytest.MonkeyPatch, scenario: str) -> str:
    """同一个场景，但节点在流的第一帧里确认这一轮结束后会做状态镜像。返回新场景的名字。"""
    first = fake_relay._chunk(
        None, usage=None, extra={"x_runtime": {"seat_id": "default", "state_mirror": True}}
    )
    name = f"{scenario}_mirrored"
    monkeypatch.setitem(
        fake_relay.SCENARIOS, name, lambda: [first, *fake_relay.SCENARIOS[scenario]()]
    )
    return name


async def test_exhausted_account_rebinds_and_the_turn_runs_at_once_on_the_new_runtime(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coreman.core.db.models import ChatLog
    from tests.integration.auto_switch_helpers import mirror_ready

    bot, relay, _, _ = await scene(db_session, monkeypatch)
    spare = await other_relay(db_session, "node-2")
    await db_session.commit()
    await mirror_ready(db_session, monkeypatch, relay, spare)
    fake = FakeRelay("normal")
    t = await chat_task(db_session, bot, "你好")
    await run(db_engine, t, fake)
    # 没有放回队列、没有排切换作业：改了绑定，这一轮当场在新实例上跑完。
    assert len(fake.requests) == 1
    done = await task_row(db_session, t.id)
    assert done.status == "succeeded" and done.payload["auto_switches"] == 1
    assert await db_session.scalar(select(Task.id).where(Task.kind == "relay_switch")) is None
    await db_session.refresh(bot)
    assert bot.relay_server_id == spare.id
    log = await db_session.scalar(select(ChatLog).where(ChatLog.task_id == t.id))
    assert log is not None and log.relay_server_id == spare.id
    assert await outcomes(db_session) == ["switched"] and await sent(db_session) == []


@pytest.mark.parametrize("carried", ["mirror", "copy", "text"])
async def test_limit_hit_rebinds_and_the_continuation_follows_the_session(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    carried: str,
) -> None:
    """撞限后当场改绑定，续跑马上开始。会话怎么带过去有三种：两头节点当场确认了镜像（直接续）；
    没有镜像，续跑开轮前照原来的方式把会话文件搬过来（照样原生续）；搬不过来（换新会话、带上
    原对话，并告诉模型上一次做到一半）。"""
    from coreman.core.db.models import ChatLog
    from tests.integration.auto_switch_helpers import mirror_ready

    bot, relay, _, _ = await scene(db_session, monkeypatch, exhausted=False)
    spare = await other_relay(db_session, "node-2")
    await db_session.commit()
    nodes = await mirror_ready(db_session, monkeypatch, relay, spare)
    await _creator_identity(db_session, bot)
    mirrored = carried == "mirror"
    normal = acknowledged(monkeypatch, "normal") if mirrored else "normal"
    hit = acknowledged(monkeypatch, "rate_limit") if mirrored else "rate_limit"
    # 先正常聊过一轮，再撞限。
    await run(db_engine, await chat_task(db_session, bot, "先问一句"), FakeRelay(normal))
    row = await db_session.scalar(select(ChatSession).where(ChatSession.bot_id == bot.id))
    assert row is not None
    native = row.relay_session_id
    if carried == "copy":
        nodes.files = {native: b'{"type":"user"}\n'}
    t = await chat_task(db_session, bot, "跑一下报表")
    await run(db_engine, t, FakeRelay(hit))
    s = await stream_of(db_session, t.id)
    assert s.final_text == msg("auto_switch_continuing")
    await db_session.refresh(bot)
    assert bot.relay_server_id == spare.id
    assert await db_session.scalar(select(Task.id).where(Task.kind == "relay_switch")) is None
    probed = nodes.calls[:5]
    # 改绑时：做过镜像的会话当场问了两头节点；没做过的不问。
    assert nodes.calls[5:] == ([STATUS, STATUS] if mirrored else [])
    # 续跑马上可以认领（下面当场就认领到了）：不用等切换作业。
    more = await continuation(db_session, t)
    fake = FakeRelay("normal")
    claimed = await tasks.claim(db_session, lane="normal", instance_id="worker-test")
    await db_session.commit()
    assert claimed is not None and claimed.id == more.id
    await run(db_engine, claimed, fake)
    (body,) = fake.requests
    block = turn_block(body)
    if carried == "text":
        # 搬不过来：换新会话，首轮带上原对话，并告诉模型上一次做到一半。
        assert body["session_id"] != str(native)
        assert INTERRUPTED_NOTE in block and CONTINUE_NOTE not in block
        assert "先问一句" in block and not body.get("resume_fallback")
        assert nodes.calls == [*probed, *COPY[:3]]
    else:
        # 同一个原生会话在新实例上接着做；原对话只交给驱动备用，不进本轮说明。
        assert body["session_id"] == str(native)
        assert CONTINUE_NOTE in block and INTERRUPTED_NOTE not in block
        assert "先问一句" in body["resume_fallback"] and "先问一句" not in block
        # 当场确认过的续跑时不再连节点；没镜像的在续跑开轮前搬了一次。
        assert nodes.calls == [*probed, *([STATUS, STATUS] if mirrored else COPY)]
    assert (await task_row(db_session, more.id)).status == "succeeded"
    log = await db_session.scalar(select(ChatLog).where(ChatLog.task_id == more.id))
    assert log is not None and log.relay_server_id == spare.id


async def test_next_turn_of_a_session_waits_for_the_previous_one_still_running_on_the_old_runtime(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """只改绑定不等手上这一轮；同一个会话的下一轮开轮前照旧先等它结束（按会话串行，与员工绑定
    在哪个实例上无关），所以不会有两台实例同时写同一个原生会话。"""
    from coreman.core.db.models import ChatLog
    from coreman.runtime.worker.chat_handler import ChatTaskHandler

    bot, _, _, _ = await scene(db_session, monkeypatch, exhausted=False)
    spare = await other_relay(db_session, "node-2")
    await db_session.commit()
    # 这个会话的上一轮已被认领、正在原实例上跑。
    earlier = await chat_task(db_session, bot, "一个要跑很久的任务")
    # 员工这时被改绑到另一个实例（只改绑定：不隔离，也不等上一轮）。
    bot.relay_server_id = spare.id
    await db_session.commit()
    later = await chat_task(db_session, bot, "顺便问一下")
    fake = FakeRelay("normal")
    handler = ChatTaskHandler()
    handler.SUPERSEDE_WAIT_SECONDS = 0.3
    ctx = build_ctx(db_engine, later, relay_client_factory=lambda _r: fake.client())
    await handler.run(ctx)
    # 上一轮还没结束：这一轮没有开，放回队列稍后再认领。
    assert fake.requests == []
    assert (await task_row(db_session, later.id)).status == "queued"
    # 上一轮结束之后，这一轮才开，落在新实例上。
    await tasks.finish(db_session, earlier.id, status="cancelled")
    await db_session.commit()
    await run(db_engine, await reclaim(db_session, later.id), fake)
    assert len(fake.requests) == 1
    assert (await task_row(db_session, later.id)).status == "succeeded"
    log = await db_session.scalar(select(ChatLog).where(ChatLog.task_id == later.id))
    assert log is not None and log.relay_server_id == spare.id
```

`_claimed`、`_run_claimed`、`_events` 是 `tests/integration/test_cron_handler.py` 里已有的助手：

追加到 `tests/integration/test_cron_handler.py` 末尾：

```python
async def test_cron_run_goes_ahead_at_once_on_the_runtime_it_was_rebound_to(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """账号用完、另一台看得见同一份工作目录的实例有余量：只改绑定，这次执行不用放回队列。"""
    from coreman.core.db.models import RelayServer
    from tests.integration.auto_switch_helpers import mirror_ready, other_relay

    task, _ = await _claimed(db_engine, db_session, monkeypatch, spare=False)
    bot = await db_session.get(Bot, task.bot_id)
    assert bot is not None
    relay = await db_session.get(RelayServer, bot.relay_server_id)
    assert relay is not None
    spare = await other_relay(db_session, "node-2")
    await db_session.commit()
    await mirror_ready(db_session, monkeypatch, relay, spare)

    fake = await _run_claimed(db_engine, task)

    assert len(fake.requests) == 1
    done = await db_session.get(Task, task.id, populate_existing=True)
    assert done is not None and done.status == "succeeded"
    await db_session.refresh(bot)
    assert bot.relay_server_id == spare.id
    run = await db_session.scalar(select(CronRun).where(CronRun.task_id == task.id))
    assert run is not None and run.status == "success"
    # 这次执行落在新实例上。
    log = await db_session.scalar(select(ChatLog).where(ChatLog.task_id == task.id))
    assert log is not None and log.relay_server_id == spare.id
    assert [e.outcome for e in await _events(db_session)] == ["switched"]
    assert await db_session.scalar(select(Task.id).where(Task.kind == "relay_switch")) is None
```

- [ ] **Step 3: 跑测试确认失败**

Run: `uv run pytest tests/integration/test_auto_switch_act.py tests/integration/test_auto_switch_turns.py tests/integration/test_cron_handler.py -q -k "rebound or rebind or cannot_be_confirmed or goes_through or queued_as_before or rebinds or rebound_to or waits_for_the_previous"`
Expected: 13 个 FAIL、6 个 PASS。
- FAIL 的 13 个：`test_candidate_on_the_same_directory_is_rebound_on_the_spot`、`test_candidate_whose_directory_cannot_be_confirmed_gets_a_switch_job`（两组参数）、`test_rebind_stops_when_the_mode_is_lowered[before-locking]`、`test_rebind_validates_and_checks_the_directory_before_it_locks_the_employee`、`test_rebind_refused_by_the_rules_is_recorded_and_the_next_candidate_is_tried`、`test_failing_to_record_the_result_does_not_undo_the_rebind`——现在得到的是 `Act("relay", started=True)`（排了作业），或者根本没有探测节点；`test_first_switch_between_two_nodes_goes_through_a_job_that_only_rebinds`——作业里已经只改绑定了（任务 4、5），但记录里还没有 `detail.rebind`（`KeyError: 'rebind'`）；`test_exhausted_account_rebinds_and_the_turn_runs_at_once_on_the_new_runtime`、`test_limit_hit_rebinds_and_the_continuation_follows_the_session`（三组参数）、`test_cron_run_goes_ahead_at_once_on_the_runtime_it_was_rebound_to`——这一轮被放回了队列（或员工没换过去）。
- 这时就是 PASS 的 6 个：`test_candidate_is_queued_as_before_when_rebinding_does_not_apply`（三组参数，钉住条件不成立时照旧排作业、不连节点）；`test_rebind_stops_when_the_mode_is_lowered[before-probing]` 与 `test_rebind_gives_way_to_a_switch_that_started_meanwhile`（排作业的那条路径本来也会这样停手；改完之后它们走的是只改绑定这条路上同样的判断，结论不能变）；`test_next_turn_of_a_session_waits_for_the_previous_one_still_running_on_the_old_runtime`（钉住按会话串行的已有保证）。

- [ ] **Step 4: `Act` 多一种结论**

import：

`coreman/core/bots/auto_switch_act.py`，把

```python
from coreman.core.audit import record_audit
from coreman.core.bots import auto_switch
from coreman.core.bots.auto_switch import Candidate, Origin
from coreman.core.bots.switch_relay import SwitchError, validate_switch
from coreman.core.bus import tasks
```

改成：

```python
from coreman.core.audit import record_audit
from coreman.core.bots import auto_switch, rebind
from coreman.core.bots.auto_switch import Candidate, Origin
from coreman.core.bots.switch_relay import SwitchError, rebind_bound, validate_switch
from coreman.core.bus import tasks
```

`Act` 的说明里：

`coreman/core/bots/auto_switch_act.py`，把

```python
    - `healthy`：当前席位的账号还有余量（没用完，或别人刚换好）：这一轮照常跑。
    - `seat`：刚换了席位，实例没变：这一轮照常跑。
    - `relay`：换实例的作业在排队或进行中：这一轮放回队列等它（`started` 表示是这次新排的）。
```

改成：

```python
    - `healthy`：当前席位的账号还有余量（没用完，或别人刚换好）：这一轮照常跑。
    - `seat`：刚换了席位，实例没变：这一轮照常跑。
    - `rebound`：刚把员工改绑到看得见同一份工作目录的另一个实例（只改绑定，见
      core/bots/rebind.py）：没有排作业、没有隔离，这一轮照常跑，开轮时落在新实例上。
    - `relay`：换实例的作业在排队或进行中：这一轮放回队列等它（`started` 表示是这次新排的）。
```

`kind` 多一个取值：

`coreman/core/bots/auto_switch_act.py`，把

```python
    """

    kind: Literal["off", "healthy", "seat", "relay", "wait"]
    resume_at: datetime | None = None
```

改成：

```python
    """

    kind: Literal["off", "healthy", "seat", "rebound", "relay", "wait"]
    resume_at: datetime | None = None
```

- [ ] **Step 5: 当场改绑定**

在 `class Superseded(SwitchError):` 之前（也就是 `_try_relay` 之后）加一个函数：

`coreman/core/bots/auto_switch_act.py`，把

```python
class Superseded(SwitchError):
```

改成：

```python
async def _try_rebind(
    factory: async_sessionmaker[AsyncSession],
    store: SettingsStore,
    cipher: Cipher | None,
    *,
    bot_id: uuid.UUID,
    trigger: str,
    origin: Origin,
    candidate: Candidate,
    plan: list[Candidate],
    now: datetime,
) -> Literal["rebound", "unavailable", "in_flight", "failed", "off"]:
    """方案里标了「只改绑定」的候选：现场确认条件还成立，就当场把员工改绑过去，不排切换作业。

    - `rebound`：改好了，记了一条 `switched`（`detail.rebind` 为真）。
    - `unavailable`：条件不成立（开关关了、节点没了能力、探测出来不是同一份目录、探测超时……），
      什么都没改也不记：调用方照原来的方式给这个候选排切换作业，由那边记结论。
    - `in_flight` / `off` / `failed`：与 `_try_relay` 同义（`failed` 已记一条原因）。

    加锁顺序、锁下的那一组复查都与 `_try_relay` 相同：先确认条件（要连节点，这时不持有任何
    锁；探测与问镜像各有时限），再过切换的全部校验（取节点锁），再看档位，再锁员工并把之后
    可能变了的再看一遍，最后在同一个事务里改绑定并记录。
    """
    started = time.monotonic()
    try:
        async with factory() as session:
            target = await session.get(RelayServer, candidate.relay_id)
            if target is None:
                raise _Skip("目标实例已不存在")
            bot = await session.get(Bot, bot_id, populate_existing=True)
            if bot is None:
                raise _Skip("员工已不存在")
            if not auto_switch.plannable(bot) or bot.relay_server_id != origin.relay_id:
                raise _Skip("员工已不在原来的运行时上，或现在不能切换")
            ready = await rebind.ready(
                session, bot=bot, target=target, requested=None, cipher=cipher
            )
            # 探测的结论（两台节点是不是同一份目录）先落库，下次排方案用得上。
            await session.commit()
            if ready is None:
                return "unavailable"
            if candidate.needs_probe:
                node = await session.get(RuntimeNode, target.runtime_node_id)
                seat = accounts.active_seat(node, target.model_provider)
                await _probe(session, target, seat, cipher, now, active=True)
            creator = await session.get(User, bot.created_by, populate_existing=True)
            if creator is None or creator.status != "active":
                raise _Skip("员工的创建人账号已停用或不存在")
            member_ids = set(
                await session.scalars(select(BotMember.user_id).where(BotMember.bot_id == bot.id))
            )
            old_model = bot.model
            new_model = await validate_switch(
                session,
                bot=bot,
                target=target,
                model=None,
                actor=creator,
                member_ids=member_ids,
                unattended=True,
            )
            # 档位在锁员工之前读：读设置可能另占一条连接，不在持有员工行锁和节点锁时做。
            if await auto_switch.mode(store) != "on":
                return "off"
            await session.refresh(bot, with_for_update=True)
            if await _switch_in_flight(session, bot):
                return "in_flight"
            if not auto_switch.plannable(bot) or bot.relay_server_id != origin.relay_id:
                raise _Skip("员工已不在原来的运行时上，或现在不能切换")
            await session.refresh(creator)
            if creator.status != "active":
                raise _Skip("员工的创建人账号已停用或不存在")
            result = await rebind_bound(
                session,
                bot=bot,
                target=target,
                ready=ready,
                new_model=new_model,
                actor=creator,
                ip=None,
                automatic=True,
            )
            if result is None:
                await session.rollback()
                return "unavailable"
            try:
                async with session.begin_nested():
                    await auto_switch.record(
                        session,
                        bot_id=bot_id,
                        trigger=trigger,
                        mode="on",
                        origin=origin,
                        outcome="switched",
                        now=now,
                        chosen=candidate,
                        plan=plan,
                        duration_ms=int((time.monotonic() - started) * 1000),
                        detail={"rebind": True, "model": [old_model, new_model]},
                    )
                    if new_model != old_model:
                        await sessions.mark_switch_notice(session, bot.id, new_model)
            except Exception:  # noqa: BLE001 记录出错不能让已经做完的改绑回滚
                log.warning("auto_switch_result_not_recorded", bot_id=str(bot_id), exc_info=True)
            await session.commit()
    except (_Skip, SwitchError, AgentError, ApiError, TimeoutError, DBAPIError) as exc:
        message = exc.message if isinstance(exc, SwitchError) else str(exc)
        if isinstance(exc, DBAPIError):
            message = "数据库繁忙，稍后再试"
            log.warning("auto_switch_rebind_db_error", bot_id=str(bot_id), exc_info=True)
        await _attempt_failed(
            factory,
            bot_id=bot_id,
            trigger=trigger,
            origin=origin,
            candidate=candidate,
            plan=plan,
            error=message or type(exc).__name__,
            skipped=isinstance(exc, _Skip),
            started=started,
            now=now,
        )
        return "failed"
    log.info("auto_switch_rebound", bot_id=str(bot_id), target=str(candidate.relay_id))
    return "rebound"


class Superseded(SwitchError):
```

对照 `_try_relay` 看这个函数，顺序是一样的，只多了开头的现场确认，并把「排作业」换成了「改绑定」：

1. 不持有任何锁时：取目标、取员工并确认它还在原实例上、`rebind.ready`（探测节点，再问镜像；各有时限）。然后先 `commit` 一次——把探测的结论（`runtime_node_links`）落库，也放掉这个事务。`ready` 为 `None` 就返回 `unavailable`：不记记录，调用方接着给这个候选排作业，由那边记结论。
2. 余量不知道的候选先读一次额度（`_probe`，它自己会提交）。
3. `validate_switch`（无人值守的规则；取目标节点的锁）。
4. 档位再读一次（读设置可能另占一条连接，所以在锁员工之前）。
5. 锁员工行，并把之后可能变了的再看一遍：有没有别的切换在进行、员工还在不在原实例上、创建人账号还在不在用。
6. `rebind_bound`：带锁再看一遍条件并改绑定。返回 `None`（条件刚好不成立了）就回滚、返回 `unavailable`。
7. 记一条 `switched`（保存点里：记录出错不能让已经做完的改绑回滚），模型变了就给各会话记下「下一条回复末尾说一句」，提交。

`return "off"` / `"in_flight"` / `"unavailable"` 都发生在 `async with factory() as session` 里面：会话关闭时未提交的内容回滚，锁随之放掉。

- [ ] **Step 6: 切换作业里只改绑定的也记上标记**

两台节点第一次互相切换时仍会排切换作业，作业里只改绑定（任务 4）：这一条记录也要带上 `detail.rebind`。`relay_done` 的签名：

`coreman/core/bots/auto_switch_act.py`，把

```python
    now: datetime,
    skipped: bool = False,
) -> None:
```

改成：

```python
    now: datetime,
    skipped: bool = False,
    rebind: bool = False,
) -> None:
```

`relay_done` 里记记录的地方：

`coreman/core/bots/auto_switch_act.py`，把

```python
                    "candidates_at_decision": info.get("candidates"),
                    "model": [old_model, new_model],
                },
```

改成：

```python
                    "candidates_at_decision": info.get("candidates"),
                    "model": [old_model, new_model],
                    # 作业里只改了绑定（两台节点第一次互相切换时还会排作业）。
                    **({"rebind": True} if rebind else {}),
                },
```

`coreman/runtime/worker/relay_switch.py`，切换成功的那个分支里调 `relay_done` 的地方（另外两处失败分支的调用不动；它们的 `error` 不是 `None`）：

`coreman/runtime/worker/relay_switch.py`，把

```python
                        error=None,
                        now=datetime.now(UTC),
                    )
```

改成：

```python
                        error=None,
                        now=datetime.now(UTC),
                        rebind=result.rebind,
                    )
```

- [ ] **Step 7: `ensure_capacity` 里接上**

`ensure_capacity` 末尾遍历「换到别的实例」的候选的地方：

`coreman/core/bots/auto_switch_act.py`，把

```python
    for candidate in [c for c in plan if c.kind == "relay"]:
        attempted += 1
        result = await _try_relay(
```

改成：

```python
    for candidate in [c for c in plan if c.kind == "relay"]:
        attempted += 1
        if candidate.rebind:
            # 看得见同一份工作目录的实例：当场改绑定，这一轮不用等。条件不成立的照旧排作业。
            # 档位被调低之后不再动手（前一个候选可能刚花了不少时间）。
            if await auto_switch.mode(store) != "on":
                return Act("off")
            done = await _try_rebind(
                factory,
                store,
                cipher,
                bot_id=bot_id,
                trigger=trigger,
                origin=origin,
                candidate=candidate,
                plan=plan,
                now=now,
            )
            if done == "rebound":
                return Act("rebound")
            if done == "off":
                return Act("off")
            if done == "in_flight":
                return Act("relay")
            if done == "failed":
                continue
        result = await _try_relay(
```

`failed`（已经记了一条原因：被规则挡下、读不到额度、数据库繁忙）就试下一个候选，不再为同一个候选排作业——排了也会被同样的原因挡下。`unavailable` 不 `continue`，落到下面的 `_try_relay`。探测节点之前先读一次档位：前一个候选可能刚花了不少时间，档位调低之后不再去连节点。

- [ ] **Step 8: 开轮前：只改了绑定就照常开这一轮**

`coreman/runtime/worker/chat/capacity.py` 的 `_capacity_before_turn`。这个分支下面的代码（把次数写进任务载荷、`return False`）不动：

`coreman/runtime/worker/chat/capacity.py`，把

```python
        if act.kind in ("off", "healthy"):
            return False
        if act.kind == "seat":
            # 换了席位，实例没变：这一轮照常开；记下次数，防同一条消息换个不停。
            ctx.task.payload = {**payload, SWITCHES_KEY: switches + 1}
```

改成：

```python
        if act.kind in ("off", "healthy"):
            return False
        if act.kind in ("seat", "rebound"):
            # 换了席位（实例没变），或只改了绑定（开轮时按员工此刻绑定的实例派发）：这一轮照常开；
            # 记下次数，防同一条消息换个不停。
            ctx.task.payload = {**payload, SWITCHES_KEY: switches + 1}
```

- [ ] **Step 9: 跑测试确认通过**

Run: `uv run pytest tests/integration/test_auto_switch_act.py tests/integration/test_auto_switch_turns.py tests/integration/test_cron_handler.py -q`
Expected: 全部 PASS。

- [ ] **Step 10: 回归**

Run: `uv run pytest tests/integration/test_auto_switch_plan.py tests/integration/test_chat_handler.py tests/integration/test_rebind.py tests/integration/test_rebind_turns.py tests/integration/test_switch_jobs.py tests/integration/test_alerts.py tests/api/test_auto_switch_events.py tests/api/test_workspace_migration.py tests/unit/test_assistant_sealed_ledger.py -q`
Expected: 全部 PASS，不需要改任何已有断言。`tests/unit/test_assistant_sealed_ledger.py` 里 `coreman/core/bots/auto_switch_act.py` 的登记数（`COLUMN_REFERENCES` 里是 2）不变：`_try_rebind` 没有新增对 `Task.payload` 的引用，「有没有别的切换在进行」用的是已有的 `_switch_in_flight`。要是你的实现多引用了内容列，这个测试会失败——那就改实现，不要改登记数。

- [ ] **Step 11: 静态检查**

Run: `uv run ruff check coreman tests/integration/test_auto_switch_act.py tests/integration/auto_switch_helpers.py tests/integration/test_auto_switch_turns.py tests/integration/test_cron_handler.py && uv run ruff format --check coreman tests/integration/test_auto_switch_act.py tests/integration/auto_switch_helpers.py tests/integration/test_auto_switch_turns.py tests/integration/test_cron_handler.py && uv run mypy coreman`

- [ ] **Step 12: Commit**

```bash
git add coreman/core/bots/auto_switch_act.py coreman/runtime/worker/relay_switch.py coreman/runtime/worker/chat/capacity.py tests/integration/auto_switch_helpers.py tests/integration/test_auto_switch_act.py tests/integration/test_auto_switch_turns.py tests/integration/test_cron_handler.py
# 标题：feat(runtime): 额度用完时，看得见同一份工作目录的实例当场改绑定，这一轮照常开
git commit -F <提交信息文件>
```

---

### Task 7: 预览、命令行与管理台说明「只改绑定，立即生效」

管理员在换运行时的弹框里选中目标后，前端会调预览接口。预览多返回一项 `rebind`：这次切换按现在的情况
是不是只改绑定。弹框里据此显示一行「只改绑定，立即生效」，并且不再显示「会先等进行中的任务结束」；
命令行的预览多一行。预览只是展示——真正换的时候还会现场探测、带锁再判（任务 4）；预览也不问节点哪些
会话的镜像能当场确认。

**Files:**
- Modify: `coreman/api/routers/bots_extra.py`（`workspace_switch_preview`）
- Modify: `coreman/admin_cli/bot_extras.py`（`switch_relay` 的预览输出）
- Modify: `web/src/api/workspace.ts`、`web/src/views/SwitchRelayDialog.vue`、`web/src/i18n/workspaceFiles.ts`
- Test: `tests/api/test_workspace_migration.py`（追加）、`tests/api/test_admin_cli_bot_extras.py`（一处断言）、`web/tests/SwitchRelayDialog.spec.ts`（追加）

**Interfaces:**
- Consumes（任务 2）：`rebind.qualifies(session, bot, old, target) -> bool`。
- Consumes（任务 3）：`tests/api/test_workspace_migration.py` 里的 `_rebind_scene`（它把预览接口用的 `agent_client.call_agent` 也接到了两个真实 Agent 上）。
- Produces: `POST /api/admin/bots/{id}/workspace/switch-preview` 的返回多一项 `rebind: bool`。
- Produces: 前端 `SwitchPreview.rebind?: boolean`；文案键 `workspaceFiles.rebind`（中、英两份；日文界面的 `workspaceFiles` 用的就是英文那份）；弹框里的 `data-test="workspace-rebind"`。

- [ ] **Step 1: 写失败的测试（接口与命令行）**

追加到 `tests/api/test_workspace_migration.py` 末尾：

```python
@pytest.mark.parametrize("setting", ["on", "off"])
async def test_preview_says_whether_the_switch_only_rebinds(
    client, db_session, monkeypatch, tmp_path, setting
):
    """预览：目标看得到同一份目录、会话状态镜像开着时说明这次只改绑定；开关关着时不这么说。"""
    from coreman.core.db.models import Setting

    bot, old, target, agents, seen, mirrored, plain = await _rebind_scene(
        db_session, tmp_path, monkeypatch
    )
    if setting == "off":
        await db_session.delete(await db_session.get(Setting, "session_state_mirror"))
        await db_session.commit()
    await login_existing(client, db_session, await db_session.get(User, bot.created_by))

    preview = await client.post(
        f"/api/admin/bots/{bot.id}/workspace/switch-preview",
        json={"relay_server_id": str(target.id), "target_directory": bot.working_dir},
    )

    assert preview.status_code == 200, preview.text
    data = preview.json()["data"]
    assert data["shared"] is True and data["rebind"] is (setting == "on")
    # 预览不改任何东西，也不问节点镜像的事（那是真正换的时候才做的）。
    await db_session.refresh(bot)
    assert bot.relay_server_id == old.id
    assert "session-mirror-status" not in [op for op, _ in seen]
```

`tests/api/test_admin_cli_bot_extras.py` 的 `test_switch_relay_previews_first_and_approvers`：

`tests/api/test_admin_cli_bot_extras.py`，把

```python
    code, out, err = await cli("bots", "switch-relay", "sales_bot", "node-2", "--as", "creator")
    assert code == 0 and "--yes" in out and "目标目录" in out, err
    await db_session.refresh(bot)
```

改成：

```python
    code, out, err = await cli("bots", "switch-relay", "sales_bot", "node-2", "--as", "creator")
    assert code == 0 and "--yes" in out and "目标目录" in out, err
    # 预览里说明这次是不是只改绑定（这里目标是另一份空目录：不是）。
    assert "只改绑定（立即生效）  否" in out
    await db_session.refresh(bot)
```

- [ ] **Step 2: 写失败的测试（弹框）**

在最后一个用例之后、文件结尾的 `})` 之前加一个用例：

`web/tests/SwitchRelayDialog.spec.ts`，把

```ts
    wrapper.unmount()
  })
})
```

改成：

```ts
    wrapper.unmount()
  })

  // 只改绑定：预览说这次切换立即生效，不再提示「先等进行中的任务结束」。
  it('says a rebind-only switch takes effect immediately and does not wait for running tasks', async () => {
    const rebind = { directory: '/home/ai/project', exists: true, empty: false, owned: true, marked: true, source_online: true, shared: true, rebind: true, memory_snapshot_at: null, active_tasks: { 对话: 1 } }
    vi.mocked(workspace.preview).mockClear().mockResolvedValueOnce(rebind)
    const wrapper = mount(SwitchRelayDialog, {
      props: { bot: { id: 'b1', version: 1, relay_server_id: 'r1', model: 'vllm/claude-sonnet-4-6', backend: 'claude', working_dir: '/home/ai/project' } as never, visible: true },
      global: { plugins: [ElementPlus, i18n] }, attachTo: document.body,
    })
    await flushPromises()
    const vm = wrapper.vm as unknown as { pick: (id: string) => Promise<void> }
    await vm.pick('r2')
    await flushPromises()
    const alert = document.querySelector('[data-test="workspace-rebind"]')
    expect(alert).not.toBeNull()
    expect(alert!.textContent).toContain(i18n.global.t('workspaceFiles.rebind'))
    expect(document.querySelector('[data-test="workspace-shared"]')).toBeNull()
    expect(document.querySelector('[data-test="switch-wait-tasks"]')).toBeNull()
    expect(document.querySelector('[data-test="switch-confirm"]')!.hasAttribute('disabled')).toBe(false)
    wrapper.unmount()
  })
})
```

- [ ] **Step 3: 跑测试确认失败**

Run: `uv run pytest tests/api/test_workspace_migration.py tests/api/test_admin_cli_bot_extras.py -q -k "preview_says or previews_first"`
Expected: `test_preview_says_whether_the_switch_only_rebinds`（两组参数）FAIL，`KeyError: 'rebind'`；`test_switch_relay_previews_first_and_approvers` FAIL（输出里没有「只改绑定」那一行）。

Run: `cd web && npx vitest run tests/SwitchRelayDialog.spec.ts; cd ..`
Expected: 新加的用例 FAIL（找不到 `data-test="workspace-rebind"`），其余 PASS。`web/node_modules` 不存在时先在 `web/` 下执行一次 `npm ci`。

- [ ] **Step 4: 预览接口**

四处，都在 `workspace_switch_preview` 里。函数开头的局部 import：

`coreman/api/routers/bots_extra.py`，把

```python
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    from coreman.core.bots.permissions import relay_allowed_for_bot
```

改成：

```python
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    from coreman.core.bots import rebind
    from coreman.core.bots.permissions import relay_allowed_for_bot
```

变量的初值：

`coreman/api/routers/bots_extra.py`，把

```python
    except AgentError as exc:
        raise ApiError(502, 502, "无法检查目标目录，请检查运行时连接") from exc
    source_online = shared = False
    if bot.relay_server_id:
```

改成：

```python
    except AgentError as exc:
        raise ApiError(502, 502, "无法检查目标目录，请检查运行时连接") from exc
    source_online = shared = rebind_only = False
    if bot.relay_server_id:
```

探测共享目录之后、组返回值之前（新代码与上面那个 `if (source_online and source and …):` 同一层缩进，都在 `if bot.relay_server_id:` 里面）：

`coreman/api/routers/bots_extra.py`，把

```python
                    bot, source, target, directory, request.app.state.cipher
                )
    return {
```

改成：

```python
                    bot, source, target, directory, request.app.state.cipher
                )
        # 只改绑定（见 core/bots/rebind.py）：目标在另一台节点上、看得到同一份目录，会话状态镜像
        # 在目录里。只用于展示；真正换的时候还会现场探测、带锁再判一次。
        if source and shared and bot.workspace_state == "ready":
            rebind_only = await rebind.qualifies(session, bot, source, target)
    return {
```

返回值里：

`coreman/api/routers/bots_extra.py`，把

```python
            # 与当前运行时共享同一个目录（共享盘）：换机不复制文件。
            "shared": shared,
            "memory_snapshot_at": bot.memory_snapshot_at,
```

改成：

```python
            # 与当前运行时共享同一个目录（共享盘）：换机不复制文件。
            "shared": shared,
            # 这次切换只改绑定：不等进行中的任务、不搬文件，确认后立即生效。
            "rebind": rebind_only,
            "memory_snapshot_at": bot.memory_snapshot_at,
```

`shared` 为真时目标一定在另一台节点上（同一台节点同一个目录不探测），所以这里不用再判断节点。

- [ ] **Step 5: 命令行的预览**

`switch_relay` 预览的字段列表里：

`coreman/admin_cli/bot_extras.py`，把

```python
                    ("原运行时在线", "source_online"),
                    ("与原目录共享", "shared"),
                    ("记忆快照", "memory_snapshot_at"),
```

改成：

```python
                    ("原运行时在线", "source_online"),
                    ("与原目录共享", "shared"),
                    ("只改绑定（立即生效）", "rebind"),
                    ("记忆快照", "memory_snapshot_at"),
```

- [ ] **Step 6: 管理台弹框**

前两个文件里要改的行很长，只给出行内要改的那一处（那一行的其余部分不动）。`SwitchPreview` 接口：

`web/src/api/workspace.ts` 里的这一处，把

```ts
shared: boolean; memory_snapshot_at
```

改成：

```ts
shared: boolean; rebind?: boolean; memory_snapshot_at
```

`workspaceFilesZh` 那一行：

`web/src/i18n/workspaceFiles.ts` 里的这一处，把

```ts
shared: '目标运行时与当前运行时共用同一个工作目录（共享存储），切换时不复制文件，直接使用该目录',
```

改成：

```ts
shared: '目标运行时与当前运行时共用同一个工作目录（共享存储），切换时不复制文件，直接使用该目录', rebind: '只改绑定，立即生效：目标运行时看得到同一个工作目录，会话记录也在这个目录里。不等进行中的任务（它们在原运行时上跑完），不复制文件，后台任务不会被停掉',
```

`workspaceFilesEn` 那一行：

`web/src/i18n/workspaceFiles.ts` 里的这一处，把

```ts
shared: 'The target runtime shares this workspace with the current one (shared storage). Switching uses it directly without copying files',
```

改成：

```ts
shared: 'The target runtime shares this workspace with the current one (shared storage). Switching uses it directly without copying files', rebind: 'Rebind only, effective immediately: the target runtime sees the same workspace and the session records live in it. Running tasks are not waited for (they finish on the current runtime), no files are copied and background work is not stopped',
```

弹框的模板。「会先等这些任务结束」的提示在只改绑定时不显示：

`web/src/views/SwitchRelayDialog.vue`，把

```vue
        <template v-if="preview">
          <el-alert
            v-if="activeTasks"
            :title="t('bots.switch.waitTasks', { tasks: activeTasks })"
```

改成：

```vue
        <template v-if="preview">
          <el-alert
            v-if="activeTasks && !preview.rebind"
            :title="t('bots.switch.waitTasks', { tasks: activeTasks })"
```

共享目录的提示之前加一条，只改绑定时用它替掉共享目录那一条：

`web/src/views/SwitchRelayDialog.vue`，把

```vue
          />
          <el-alert
            v-if="preview.shared"
            :title="t('workspaceFiles.shared')"
```

改成：

```vue
          />
          <el-alert
            v-if="preview.rebind"
            :title="t('workspaceFiles.rebind')"
            type="success"
            :closable="false"
            data-test="workspace-rebind"
          />
          <el-alert
            v-else-if="preview.shared"
            :title="t('workspaceFiles.shared')"
```

- [ ] **Step 7: 跑测试确认通过，并跑回归**

Run: `uv run pytest tests/api/test_workspace_migration.py tests/api/test_admin_cli_bot_extras.py tests/api/test_admin_cli_more.py tests/api/test_bots_extra.py tests/api/test_assistant_closed_features.py -q`
Expected: 全部 PASS。

Run: `cd web && npx vitest run tests/SwitchRelayDialog.spec.ts tests/i18n.spec.ts && npx vue-tsc --noEmit && npx eslint src/views/SwitchRelayDialog.vue src/api/workspace.ts src/i18n/workspaceFiles.ts tests/SwitchRelayDialog.spec.ts; cd ..`
Expected: 全部通过，`vue-tsc` 与 `eslint` 没有输出。

- [ ] **Step 8: 静态检查**

Run: `uv run ruff check coreman tests/api/test_workspace_migration.py tests/api/test_admin_cli_bot_extras.py && uv run ruff format --check coreman tests/api/test_workspace_migration.py tests/api/test_admin_cli_bot_extras.py && uv run mypy coreman`

- [ ] **Step 9: Commit**

```bash
git add coreman/api/routers/bots_extra.py coreman/admin_cli/bot_extras.py web/src/api/workspace.ts web/src/views/SwitchRelayDialog.vue web/src/i18n/workspaceFiles.ts tests/api/test_workspace_migration.py tests/api/test_admin_cli_bot_extras.py web/tests/SwitchRelayDialog.spec.ts
# 标题：feat(web): 换运行时的预览说明这次只改绑定、立即生效
git commit -F <提交信息文件>
```

---

### Task 8: 文档、更新日志、静态检查

前七个任务的说明、更新日志与收尾检查。文档按已经写好的代码写；任务 1 的迁移编号要是不是 `0145`，这里跟着改。

**Files:**
- Modify: `docs/features/runtime-auto-switch.md`（上一节里两句话；文件末尾加一节）
- Modify: `CHANGELOG.md`（`## [Unreleased]` → `### Added` 的最前面）

**Interfaces:**
- Consumes: 前七个任务的全部名字（`rebind`、`rebound`、`detail.rebind`、预览里的 `rebind`、`chat_sessions.rebound_from`、日志键 `rebound_catch_up`、文案）。

- [ ] **Step 1: 上一节里的两句话**

「会话状态跟着工作目录（第 3a 期）」一节开头说这一期还没有做只改绑定的那一段：

`docs/features/runtime-auto-switch.md`，把

````markdown
**默认关闭，并且在验证安全前提和真机检查之前不要打开**（见下面「安全」和「打开之前」）。关着的时候没有任何变化：平台发给节点的请求和换机命令里没有新字段，节点不建目录、不写任何文件。

这一期还**没有**做「同一份目录只改绑定、不隔离不等待」和「原生会话回迁」，那是下一期；这一期换运行时的流程（隔离、等当前一轮、搬文件）不变，变的只是会话怎么带过去。
````

改成：

````markdown
**默认关闭，并且在验证安全前提和真机检查之前不要打开**（见下面「安全」和「打开之前」）。关着的时候没有任何变化：平台发给节点的请求和换机命令里没有新字段，节点不建目录、不写任何文件。

「同一份目录只改绑定、不隔离不等待」见下面「同一份目录只改绑定（第 3b 期）」一节；「原生会话回迁」还没有做。不满足那一节的条件时，换运行时的流程（隔离、等当前一轮、搬文件）不变，变的只是会话怎么带过去。
````

同一节「已知局限」里的一条：

`docs/features/runtime-auto-switch.md`，把

````markdown
- 一次镜像刚做完、更新的一轮还在等着镜像的那一瞬间，别的实例可能读到没有 `turn.open` 的清单。
- 平台记的「已镜像的会话」（`mirrored_sessions`）只是个提示，节点恢复前以自己看到的为准。
- 「同一份目录只改绑定」和「原生会话回迁」不在这一期。
- 换运行时的回执把经镜像保留的会话算作原生带过去了，即使目标之后恢复不成：那时用户得到的是平台的文字续接（最近的对话当文字），不是原生会话。
````

改成：

````markdown
- 一次镜像刚做完、更新的一轮还在等着镜像的那一瞬间，别的实例可能读到没有 `turn.open` 的清单。
- 平台记的「已镜像的会话」（`mirrored_sessions`）只是个提示，节点恢复前以自己看到的为准。
- 「原生会话回迁」没有做；「同一份目录只改绑定」见下一节。
- 换运行时的回执把经镜像保留的会话算作原生带过去了，即使目标之后恢复不成：那时用户得到的是平台的文字续接（最近的对话当文字），不是原生会话。
````

这两处的原文要是和这里引用的略有出入，按意思找到它；这一节的其余内容不动。

- [ ] **Step 2: 功能说明**

（与上一节的最后一行之间空一行。）

追加到 `docs/features/runtime-auto-switch.md` 末尾：

````markdown
## 同一份目录只改绑定（第 3b 期）

上一节让会话的原生记录跟着工作目录走。这一期用上它：把员工换到**另一台节点上、看得见同一份工作目录**的同一种 AI 的实例时，不再隔离、不再等手上这一轮、不搬文件，只把员工改绑过去，立即生效。共享盘上的几台节点之间换来换去，使用者感觉不到。

**跟着同一个开关。** 只在 `session_state_mirror` 为 `on` 时生效（默认 `off`），上一节「安全」里的前提同样适用。开关关着，或者下面任何一个条件不满足，换运行时的流程和以前完全一样。

### 什么时候只改绑定

下面几条同时成立：

- `session_state_mirror` 为 `on`；
- 员工当前所在节点和目标节点都声明了 `state_mirror_v1`（都升级到了带会话状态镜像的运行时版本，且没有在 `config.json` 里设 `"state_mirror": false`）；
- 目标和当前是同一种 AI，而且是 Claude 或 Codex。OpenCode（节点比不出它的镜像是不是最新的）、Antigravity（不镜像）、换到另一种 AI（带不走原生会话）都照原来的流程换；
- 目标在另一台节点上，并且看得到同一份目录：每次切换都现场探测一次，不看以前的记录；
- 不是个人助理；员工的工作目录状态是「就绪」（没有别的迁移或初始化在进行）。

### 换的时候发生了什么

- **不隔离、不等。** 员工不进入「正在迁移」，新消息照常认领。手上正在跑的轮次留在原实例上跑完；同一个会话的下一轮照旧排在它后面开始（平台按会话串行，与员工绑定在哪个实例上无关）。
- **对节点只做两件事**：一次目录探测（两台节点各一次 `ping`，再在员工的目录里建、查、删一个探测文件），和一次「哪些会话的镜像可以直接用」的询问（只读；见下一小节；没有可问的会话、或员工有轮次正在原实例上跑时不问）。不初始化目录、不回收也不部署记忆、不重装技能：这些都在那份目录里。
- 整个改动在一个数据库事务里，与普通切换过同样的校验、取同样的锁：要么改成，要么一点没改。任何一步不成立（探测失败或超时、条件刚好变了、目录被占）就退回原来的切换流程。
- **后台任务不停。** 还在后台阶段的会话（Claude 的后台任务）留在原实例上跑完，卡片、停止按钮、完成通知照常；这个会话换一个新会话（带上原对话），不在新实例上续那个进程还在写的会话。改绑时那一轮还没进后台、之后才进的，本人的下一条消息到来时同样换新会话。

### 会话怎么带过去

规则和原来在同一份目录上换时一样：两头节点都认可镜像的会话不用搬，其余照原来的方式把会话文件从原实例搬到目标实例，搬不成的换新会话、把原对话当文字带上。不同的只是时间：原来靠隔离和等待保证动会话的时候它是静止的；现在不等，所以每个会话在它自己静止的时候处理。

- **改绑时当场确认的。** 平台记着最近一轮做过镜像、此刻又没有任务在手上的会话，平台问两头节点：原实例说镜像与它的原生文件一致，目标实例说这份镜像它打得开、恢复不会被拒。两头都认可、而且确认之后到改绑之间没有再开过轮的，直接续用，目标实例在它的下一轮开始前从镜像恢复。员工有轮次正在原实例上跑时不问（节点要等这个目录空闲才答，会占住它的操作锁），这时一个会话都不当场确认。
- **其余的会话**（那一刻正在跑一轮的、还没有镜像的、没问到的）也原样留着，但记下「原生记录还在原实例上」。这个会话在新实例上的**第一轮开始前**——这时同一个会话更早的任务都已结束——平台把它接过来：平台记着它做过镜像、原实例上又没有这位员工的轮次在跑时，再问一次两头节点；否则把这个会话的文件照原来的方式从原实例搬到目标实例。最多用 45 秒，这段时间这一轮还没开始，聊天里也还没有任何提示。
- **接不过来的**（原实例连不上或已被停用、45 秒搬不完、原实例上已经没有它的文件）换一个新会话，首轮把原对话当文字带上。
- 留着的会话，平台都同时把原对话交给驱动备用：目标节点上实际没有这个会话的原生状态时（恢复不成），驱动用它开新会话，不会悄悄从空会话开始。
- 平台只在两处凭镜像省掉搬文件，两处都要求平台自己记着这个会话最近一轮做了镜像，并且两头节点都认可。上一节「已知局限」里「设置关了一段时间后再打开，节点带上一份更早的镜像」的情况在这条路上不会发生：关着期间聊过的会话，平台的记号已经被清掉，只能搬文件或退回文字续接。

### 手动切换

管理台的换运行时弹框、`coreman bots switch-relay`、限流切换卡片都不用换用法。条件成立时：

- 弹框选中目标后显示一行「只改绑定，立即生效」，不再提示要等进行中的任务；命令行的预览多一行「只改绑定（立即生效）」。预览只是展示，确认时还会重新判断。
- 切换仍然是一个后台作业，但它一被认领就完成，结果里带 `rebind: true`；审计记录 `bot.switch_relay` 的变更里多一项 `rebind`。作业所在的车道被长任务占满时仍要等认领。
- 切换回执说的「上下文已保留」按原样留着的会话算：其中没当场确认的，要到各自的下一轮才知道接不接得过来。

### 自动切换（额度用完时）

- 排方案时，这样的候选（第 2 层里另一台节点上、同一种 AI 的）带一个「只改绑定」的标记，顺序不变。
- 轮到它时当场改绑定，不排切换作业：开轮前发现账号用完的，这一轮直接在新实例上开（任何种类的轮次都一样，和换席位时相同）；轮中撞限的，续跑的一轮立即开始，接着同一个原生会话；定时任务同样当场执行。
- 自动切换记录里这一条是 `switched`，`detail.rebind` 为真。
- 两台节点第一次互相切换时，平台还不知道它们是同一份目录（探测过才知道），那一次仍会排一个切换作业；作业里探测出是同一份目录，同样只改绑定，并把结论记下来，之后就当场完成。
- 探测出来不是同一份目录（盘被卸了、挂载变了）、或探测 20 秒内没有结果时，照原来的方式排切换作业。

### 已知局限

- 只覆盖另一台节点上的同一种 AI，而且只有 Claude 与 Codex。换到另一种 AI（包括本机的另一种 AI）、OpenCode、Antigravity 仍然隔离、等当前一轮。
- **改绑之后原实例还要在线一段时间。** 没当场确认的会话要等到各自的下一轮才从原实例接过来；在那之前原实例下线或被停用，这些会话就退回文字续接（原来的流程是在切换当时就把它们搬完的）。员工正忙的时候改绑、或开关刚打开不久（多数会话还没有镜像）时，这样的会话最多。要让一台节点下线：等它上面的轮次结束再把员工换走（那样做过镜像的会话都能当场确认），或者换完之后留它在线一个会话有效期（默认 72 小时）。管理台没有显示还有多少会话没接过来。
- 一个会话的第一轮开始前要接手时，最多多等 45 秒才开始，这段时间聊天里没有任何提示；很大的会话 45 秒搬不完就退回文字续接（原来的流程给全部会话 5 分钟）。
- 当场确认的会话，目标节点之后恢复不成时（见上一节），那一轮是驱动用文字续接开的新会话。
- 把开关关掉之后：当场确认过、还没在目标上用过的会话，下一轮是文字续接（同上一节）；记着「原生记录还在原实例上」的会话照样接，只是一律搬文件。
- 飞书话题从群主会话分叉：群主会话在新实例上聊过一轮之前，新话题拿到的是群主会话的文字，不是原生分叉（上一节里经镜像带过去的会话也是这样）。
- 进入后台阶段的会话在改绑之后换了新会话：模型接下来看到的是原对话的文字，不是那段原生记录；后台任务的结果仍会发到聊天里。本人在那段后台阶段结束前又发起一轮、而这一轮自己也进了后台阶段时，原来那一段会被记为丢失（进程在原实例上跑到到期）。
- 手上那一轮结束后，原实例晚到的镜像可能把目录里的镜像写回上一轮的样子，直到新实例下一次镜像。没有影响：平台只在节点说镜像与它的原生文件一致时才凭镜像，新实例本机的记录比镜像新时也不会被改短。
- 「员工有轮次正在原实例上跑」是按进行中的对话记录判断的；极少数没写成记录的轮次看不到，这时去问镜像会让原节点的操作锁被占住最多 30 秒（只影响那台节点上的目录操作，不影响对话）。
- 来回切换时「回到原来那个原生会话」没有做：换了 AI 再换回来，仍是带着全部沿革的文字续接。
- 只改绑定不刷新平台保存的记忆快照（记忆本身在目录里，不受影响）。

### 打开之前还要验证的事

上一节的检查通过之后，再在同一对节点上做这几件。**目前一项都没有在真机上做过。**

1. **共享目录的探测是即时的。** 在节点 A 的工作目录里建一个文件，立刻在节点 B 上看得到。网络盘有属性缓存时探测可能误判成「不是同一份」——那样只是退回原来的流程，不会出错，但也得不到这一期的好处。
2. **改绑后原生续聊（当场确认）。** 测试员工在 A 上聊两轮（让它记住一个只在对话里出现过的词），等回复结束后用弹框换到 B：弹框应显示「只改绑定，立即生效」，切换几秒内完成；在 B 上问那个词，B 的 `runtime.log` 有 `state mirror restored`，驱动日志里没有「会话找不到」。再换回 A 重复一遍。
3. **手上有一轮在跑时改绑。** 让测试员工跑一个一两分钟的任务，中途换到 B，再在同一个会话里发一条消息（弹出「上一条还在处理」的卡片时选等它做完）：长任务在 A 上照常跑完并回复；后一条消息在它之后才开始，worker 日志里有 `rebound_catch_up caught=True`，B 上原生续聊，两条回复都在。
4. **没有镜像的会话。** 开关打开之前聊过的会话，改绑后发第一条消息：worker 日志里有 `rebound_catch_up caught=True`，B 上原生续聊（问得出只在之前对话里出现过的词，驱动日志里没有「会话找不到」）。记下一个几十 MB 的会话接手用了多久。
5. **后台任务。** 让测试员工在 A 上起一个后台任务后换到 B：后台任务继续跑、卡片照常更新、「停止」按钮有效、完成后有通知；这期间本人再发消息，会在 B 上得到回答（新会话，带着原对话）。
6. **额度打断后的续跑。** 有条件时在测试账号上撞一次限：回复位置出现「正在换一个运行时接着做」，几秒后续跑的回复出现，并且接着同一个原生会话。
7. **原实例不在了。** 改绑之后停掉 A，再给一个还没接过来的会话发消息：等不超过 45 秒后得到回答，是带着原对话的新会话。
8. **节点的操作锁。** A 上有轮次在跑时改绑，确认平台没有去问 A 镜像的事（A 的日志里这段时间没有 `session-mirror-status`），A 上别的目录操作没有被卡住。

### 升级说明

- 数据库迁移 `0145`：`chat_sessions.rebound_from`，只加一列，上一个版本可以和它并存。
- 没有新的设置项或节点能力；用的是上一节的 `session_state_mirror` 与 `state_mirror_v1`，不需要再升级节点。
- 开关关着时不改变任何行为：换运行时发给节点的命令和以前逐条相同，没有被改绑过的会话开轮时不多一次查询。
- 回滚到上一个版本之前先把开关关掉，并等没接过来的会话聊过一轮：上一个版本不认识「原生记录还在原实例上」的记号，不会去接，这些会话在新实例上只能靠节点从镜像恢复，恢复不成时是驱动的文字续接。
````

- [ ] **Step 3: 更新日志**

在 `## [Unreleased]` 下 `### Added` 的第一条（以 `- Session state mirror, off by default` 开头）之前加三条，中间不空行。下面两段的最后一行只是现有第一条的开头，用来定位，它后面的文字不动：

`CHANGELOG.md` 里的这一处，把

```markdown
### Added

- Session state mirror, off by default
```

改成：

````markdown
### Added

- Rebind-only runtime switch (needs the session state mirror: platform setting `session_state_mirror` at `on` and both nodes declaring `state_mirror_v1`). Moving an AI employee to a runtime of the same AI (Claude or Codex) on another node that sees the same working directory — probed on every switch; the recorded node link is only a hint — no longer fences the employee, waits for the running turn, initialises the directory or moves memory: the binding changes in one transaction, under the same validation and locks as a normal switch. Turns already running finish on the previous runtime. Sessions follow the rule of a same-directory switch, each at a moment it is idle instead of behind a fence: a session the platform recorded as mirrored, with no task in hand, that both nodes vouch for (`session-mirror-status`: the source reports the mirror current, the target reports it available) is kept at once; every other session is kept with a note that its native files are still on the previous runtime (`chat_sessions.rebound_from`, migration `0145`, additive) and is brought over before its first turn on the new runtime — by the mirror when both nodes vouch for it, otherwise by copying that session's files the way a switch does, within 45 seconds — or continues from the text carry-over in a new session when that fails. Claude background work is not stopped: it keeps running on the previous runtime, is still observed and controlled there, and that conversation continues in a new session. OpenCode, Antigravity, another AI, the same node, a personal assistant, a failed probe or a directory operation in progress all switch exactly as before; so does everything with the setting off, which adds no query to a turn.
- Automatic switching rebinds on the spot. `plan_switch` marks candidates that only need a rebind (`rebind`; ordering unchanged), and for those `ensure_capacity` changes the binding itself instead of queueing a switch job (`Act` kind `rebound`): a turn found on an exhausted account runs at once on the new runtime, a turn interrupted by the limit is continued immediately in the same native session, and a scheduled run executes right away. Recorded as `switched` with `detail.rebind`. The first switch between two nodes still goes through a switch job (which now only rebinds), because the platform learns from that probe that they share the directory.
- Manual switches need no new usage: the switch dialog and `coreman bots switch-relay` say "rebind only, takes effect immediately" in the preview (`rebind` in `POST /api/admin/bots/{id}/workspace/switch-preview`), the switch job result carries `rebind: true`, and the `bot.switch_relay` audit entry records it. Known limits (the previous runtime must stay reachable until the sessions left on it have had their next turn) and what to verify on one node pair before turning the setting on are in `docs/features/runtime-auto-switch.md`.
- Session state mirror, off by default
````

- [ ] **Step 4: 自查公开仓库约束**

Run: `git diff -U0 -- docs CHANGELOG.md | grep '^+'`
Expected: 通读输出的新增文字，里面不能有本机绝对路径、公司名、内部域名、机器名或员工名、真实账号、IP 地址。

- [ ] **Step 5: 全部改动的静态检查**

Run: `uv run ruff check coreman tests migrations && uv run ruff format --check coreman tests migrations && uv run mypy coreman`
Run: `cd web && npx vue-tsc --noEmit && npx eslint src/views/SwitchRelayDialog.vue src/api/workspace.ts src/i18n/workspaceFiles.ts tests/SwitchRelayDialog.spec.ts; cd ..`
Expected: 全部通过。没有节点侧（`runtime_daemon/`）与 Go 驱动的改动，不用跑它们的检查。

- [ ] **Step 6: 把本期的测试文件和整个 `tests/unit` 再跑一遍**

Run: `uv run pytest tests/unit -q`
Expected: 全部 PASS。整个目录都要跑：里面有按语法树扫描全部代码的台账类测试（如 `test_assistant_sealed_ledger.py`），只跑和改动同名的文件会漏掉它们。

Run: `uv run pytest tests/integration/test_rebind.py tests/integration/test_rebind_turns.py tests/integration/test_chat_sessions.py tests/integration/test_background_runs.py tests/integration/test_bot_collaboration.py tests/integration/test_auto_switch_plan.py tests/integration/test_auto_switch_act.py tests/integration/test_auto_switch_turns.py tests/integration/test_cron_handler.py tests/integration/test_switch_jobs.py tests/integration/test_rate_limit_switch.py tests/integration/test_state_mirror_platform.py tests/integration/test_migrations.py tests/api/test_workspace_migration.py tests/api/test_bots_extra.py tests/api/test_admin_cli_bot_extras.py -q`
Expected: 全部 PASS。不跑全量 pytest（CI 会跑）。

- [ ] **Step 7: Commit**

```bash
git add docs/features/runtime-auto-switch.md CHANGELOG.md
# 标题：docs: 同一份目录只改绑定（第 3b 期）的说明与更新日志
git commit -F <提交信息文件>
```

不 push，不开 PR。

---

## Self-Review

**覆盖情况（对照任务派发与阶段简报第 5 条）**

| 要求 | 在哪 |
|---|---|
| 条件：开关、两头能力、同一种 AI（Claude、Codex）、另一台节点上的同一份目录（现场探测、不信记录）、不是个人助理；OpenCode、Antigravity、同一台节点不算 | 任务 2（`test_rebind.py` 逐条钉住） |
| 不隔离、不等、不搬文件；一个事务；与普通切换同样的锁与复查；没有权限的人不触发节点调用 | 任务 4（`rebind_bound`；两个真实节点 Agent 上的调用序列断言） |
| 每个会话不比今天在同一份目录上切换时差：两头节点都认可镜像的不搬，其余照原样搬文件，搬不成的文字续接 | 任务 2（改绑前当场确认）、任务 3（第一轮开轮前接手）、任务 4（带锁核对、留记号）；ruling 3 |
| 凭镜像要平台的记号和两头节点都认可；设置关过再打开时不凭更早的镜像续 | 任务 2、3（`test_an_intact_mirror_is_trusted_only_with_the_platforms_own_record`、`test_catch_up_never_resumes_from_a_mirror_older_than_the_native_session`）；ruling 4 |
| 手上的轮次留在原实例；下一轮与原实例镜像的衔接 | ruling 3、5、6；任务 4 的「手上有一轮在跑」与「确认之后又开过轮」用例；任务 6 的续跑用例（三种带法）与「下一轮等上一轮结束」的用例 |
| 后台阶段不关；观察与控制按 `run.relay_server_id`；没有记号时不多查 | 任务 3（开流时换新会话；观察与控制的用例；`test_session_without_the_note_opens_exactly_as_before`）、任务 4（改绑后后台阶段原样） |
| 手动切换（卡片、管理台、命令行）也用它；预览说明「只改绑定，立即生效」 | 任务 4（`switch_relay` 是共同入口；后台作业用例）、任务 7 |
| 自动路径当场执行；`Act` 的新结论；四个调用方 | 任务 6 |
| `plan_switch` 的标记只是提示、顺序不变 | 任务 5 |
| 开关关着或缺能力时与今天逐条相同 | 任务 3（没有记号的会话）、任务 4（节点命令序列，在没改过的代码上量出）、任务 6（照旧排作业）、任务 7（预览不承诺） |
| 任何一步失败都没有半截改动、退回原来的流程 | 任务 2（探测失败返回 `None`、问不到镜像不影响结论）、任务 3（接不过来退回文字续接、不重开第二次）、任务 4（`rebind_bound` 返回 `None`）、任务 6（`unavailable` → 排作业；记录失败不回滚改绑） |
| 第 2b 期的规则（锁顺序、动手前再读档位、每个结论一条记录、数据库报错只算一个候选失败） | 任务 6 |
| 新增的节点调用都是已登记的操作、都有时限 | 任务 2、3（假节点断言登记；探测 20 秒、问镜像 10 秒、接手 45 秒） |

**没有做的**：简报第 8 条（沿革里的原生会话换回来），见 ruling 2；第 4 层（另一种底座、同一份目录）、OpenCode、同一台节点上的只改绑定，见 ruling 1。简报第 6 条的平台一半已在第 3a 期。

**这一期比今天差的两种情况**（都退回文字续接，不会悄悄续旧状态；文档的「已知局限」里写明）：改绑之后、一个没当场确认的会话的下一轮之前，原实例下线或被停用；单个会话 45 秒搬不完。

**只能在真机上验证的**：见任务 8 文档里「打开之前还要验证的事」的八条，加上第 3a 期的那些。

**类型与名字**：`rebind.ready(...) -> Ready | None` 在任务 4、6 里都以关键字参数调用；`Ready.confirmed`（任务 2）被 `carry_sessions`（任务 4）读取；`rebind_bound(...)` 的参数名在任务 4（定义）与任务 6（调用）一致；`sessions.Rebound`（任务 1）是 `catch_up` 的 `origin`（任务 3）与 `ReboundPending.origin`；`Candidate.rebind`（任务 5）被任务 6 读取；`Act("rebound")`（任务 6）在同一个任务里被 `_capacity_before_turn` 处理；测试助手 `Nodes` / `scene` / `chat`（任务 2）被任务 3、6 使用，`_rebind_scene` / `_catch_up`（任务 3）被任务 4、7 使用，`mirror_ready`（任务 6）在同一个任务里使用。
