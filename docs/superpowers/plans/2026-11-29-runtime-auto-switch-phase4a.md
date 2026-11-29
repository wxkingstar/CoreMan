# 运行时全自动切换 · 第 4a 期（跨存储：两遍增量同步）Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use subagent-driven-development (recommended) or executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 员工换到另一台存储不相通的节点时，不再每次整包复制、全程隔离：目标节点留着上次的副本当基准，只传有变化的文件；管理台发起的切换分两遍做，第一遍员工照常工作，隔离只覆盖第二遍。开发模式的 worktree 随同步走，文件到了的技能不再重装。整件事由一个默认关闭的开关控制，任何一步用不上或没做成都退回今天的整包复制。

**Architecture:** 源节点沿用 `workspace-export`（带 `delta: true` 时按文件出完整清单，含 `.git` 与 `.coreman-worktrees/`）；目标节点新增 `workspace-delta`：`plan` 拿源清单跟自己目录比出要传、要删的，要传的文件走**现有的**整包通道（`workspace-pack` / `workspace-unpack`，直连与中转都不变），`apply` 就地落位——目标目录里的每一步都按目录描述符做，不跟随链接。平台侧新模块 `coreman/core/bots/workspace_delta.py` 编排：`presync` 在隔离之前跑第一遍（只增不删，途中变了的文件留给第二遍；只用于管理台发起的后台切换），`sync_fenced` 在 `prepare_switch` 原来调 `copy_files` 的位置跑第二遍；会话状态镜像（第 3a 期）只随第二遍走，规矩与整包复制一致。

**Tech Stack:** Python 3（守护进程 `runtime_daemon/` 为纯标准库，最低 3.10；平台为 SQLAlchemy 异步 + Alembic + pytest）；PostgreSQL；测试里用真实的 `git`。

**Spec:** `docs/superpowers/specs/2026-11-28-runtime-auto-switch.md`（§7.4 跨存储增量同步，§7.5 表格里「开发模式的 worktree」「技能」两行，§9「跨存储」一条，§12 第 4 期）。本计划是第 4 期的前一半（4a）；「环境跟着走」（依赖目录、按锁文件重建、预检列出要重新授权的 MCP）在第 4b 期（`docs/superpowers/plans/2026-11-29-runtime-auto-switch-phase4b.md`），建立在本计划之上。

**基于的代码：** 第 3b 期建成之后的分支（第 1、2a、2b、3a、3b 期全部建成，并合入了主干）。本计划的每一段「把……改成……」都在那个分支的干净副本上逐段应用过（原文在文件里恰好出现一次），每个任务先放测试量过失败、再放代码量过通过；全部任务应用完之后跑过整个 `tests/unit`、相关的 API 与集成测试、ruff 与 mypy。

## Planner rulings

规格和阶段简报没有定、由本计划定下的做法，以及定错了的代价。前 18 条是写计划时定的（有改动的注明了），19 条起是按建成的代码核对时新定的。

1. **由目标节点比对，两条路由都一样。** 平台把源清单原样交给目标节点（清单本来就经平台下发，20 万条约 40MB，在控制通道上限内），目标节点只给大小、权限都相同的文件算哈希。平台不参与比对，也不下发「删哪些」——要删的由目标节点自己算、自己记、自己删。代价：比对逻辑在节点上，改它要升级节点。
2. **目标就地更新，不再整目录替换。** 基准目录里不随同步走的东西（依赖目录、`.env`、`.coreman-` 开头的平台文件）原样留着。一遍做到一半失败会留下半新半旧的基准目录——那时员工还绑在源节点上，没人用它。已从代码确认：整包复制（`workspace-finish` 带 `replace: true` → `Workspace.install`）把目标目录整个改名挪走再换上新的，所以同一次切换里退回整包复制、以及以后任何一次整包复制，都不会把半截的目录当成好的副本；以后的增量同步按实际内容重新比对。唯一会直接用它的是「使用已有目录」，见第 23 条。代价：见第 23 条。
3. **增量模式不走「目标重新克隆仓库」，`.git` 按文件比对。** 代价：基准是上一次整包复制克隆出来的话，第一次换回去 `.git` 基本要全传一遍；工作目录超过迁移上限（中转 5 万个文件或 4G，直连 20 万个或 32G）时增量做不了，退回整包复制。
4. **源清单沿用 `workspace-export`，不新增节点命令。** 清单多带一项 `mtime`（简报要求），但判断一律看大小、权限与哈希，`mtime` 不参与。代价：无。
5. **两遍之间靠节点内存里的哈希缓存免重算**，增量路径把缓存上限从 2 万条放宽到 25 万条（老路径不变）。代价：20 万个文件的目录最坏多占约 100MB 内存；守护进程重启后的第一遍要全部重算。
6. **第一遍用宽容模式，而且只增不删（后半句是新定的）。** 源节点出清单、打包途中变短的文件补零、删掉的跳过，目标落位时哈希对不上的丢掉、留着旧的；目标在第一遍里只落新增的、内容变了的文件，要删的、类型变了要先删才落得下的，都留给第二遍。第二遍（隔离之后）严格，任何文件对不上都失败（与今天整包复制一致）。理由：第一遍时员工没被隔离，万一目标目录其实就是员工正在用的那份（共享盘探测出了错），只增不删能把后果限制在「用同样的内容覆盖自己」。代价：第一遍后目标目录不是源的某个一致快照；删除都压在第二遍（只是本地操作，不占传输时间）。
7. **凭据名的文件（`.env*`、密钥等）在目标上只收不删。** 源上被 Git 跟踪的会带过去；目标上原有的、源清单里没有的不删。两个例外：它所在的目录在源上已经变成了文件（整个目录要让路）；它在 `.coreman-state/` 里（那里只放镜像）。代价：源上删掉的一个被跟踪的 `.env.example` 会在目标上留成未跟踪文件。
8. **第二遍落位时清掉目标 `.coreman-memory/` 里原有的 `*.md`**，记忆以随后部署的平台快照为准（`deploy-memory` 的 `overwrite` 只覆盖同名文件，不删多出来的），与整目录替换的结果一致。代价：这之后部署记忆失败的话，基准目录里没有记忆（员工仍在源节点上，不受影响）。
9. **预同步只在管理台发起的后台切换作业里做（改了：原来是所有后台作业）。** 额度引发的切换——限流切换卡片排的作业、自动切换排的作业（`origin: "auto"`）——以及不带 `background` 的同步调用，只做隔离内那一遍。理由是第 2b 期建成的代码：预同步期间员工是 `ready`，新消息照常被认领；可额度引发的切换发生时员工的账号已经没额度了，卡片来源下这些消息会再撞一次限、再收一张限流卡，自动切换下它们被 `ensure_capacity` 每 15 秒放回队列一次（`capacity.py` 的 `relay` 分支，不出声），而网关的「正在换运行时」提示只在员工处于 `migrating` 时才发——使用者全程没有回音。今天这两种切换一开始就隔离。做之前先提交一次把员工的行锁放掉（之后的节点调用都不在持锁时做），做完重新加锁并核对员工还在原处、目标目录的占用重新确认；最长 20 分钟；没做成不影响切换。代价：额度引发的切换隔离时间是一整遍增量（仍只传有变化的文件），也没有预计时间；预同步期间员工的 `workspace_phase` 显示「预同步文件（员工照常工作）」而状态是 `ready`，worker 断在这一步时由 `release_fence` 把这句进度换掉。
10. **隔离内那一遍没做成就退回整包复制**（同一次隔离里接着做），整体超时（25 分钟）不退回。代价：极少数情况下隔离时间是「增量失败 + 整包」之和。
11. **预计时间只在量得出来时给，说成预计，不留到它估的那一遍之外。** 第一遍至少传了 256KB 才用它的速度估第二遍；估值 = 第二遍字节数 ÷ 速度 + 10 秒收尾，按 5 秒向上取整，存到新列 `bots.workspace_eta`。隔离后、第二遍算出要传多少之前到的消息，以及没做预同步的切换，提示沿用原来那句。文案是「预计还要大约 N 秒，换好后自动处理这条消息」：时间是估计，承诺的只有「换好后自动处理」（第 3b 期的教训：预估要说成预估）。这一列是写给另一个进程（网关）看的记号，所以有一条作废规则：只在员工处于 `migrating`、时间还没到时才用；开始隔离时清空；增量改走整包复制、切换完成、切换失败、作业断了（`release_fence`）都清空。代价：估不准；传得很少的切换、额度引发的切换永远没有估计；滚动升级时旧版本的进程不清这一列，一次崩掉的切换留下的估计可能在几分钟内被下一次由旧版本进程执行的切换说出去一次。
12. **两遍的用时写进 `workspace_phase`（管理台的切换对话框逐步显示）和日志 `workspace_delta_synced`**，不进任务 `result`。代价：事后只能从日志查。
13. **技能：文件到了就不重装。** 核对过：今天没有任何技能的安装带节点级步骤——Git 型落在 `.agents/skills/<名字>/`，MCP 型只往 `.mcp.json` 写一项，都在工作目录里；OAuth 授权按实例记（`bot_skills.mcp_authorized_relay_id`），不属于安装（第 4b 期在预检里列出）。所以规则是：开关开着、这次是「复制当前文件」、目标节点支持时，问目标节点哪些技能的文件在目录里（新命令 `workspace-skills`），在的且状态为 `installed` 的不动，其余照旧标失败并重装。增量与整包（开关开着但这次没有基准）都适用：两条路都按哈希核对过到目标的文件。代价：`bot_skills.version` 记的版本以源目录里的实际文件为准，可能与目录不一致（换机前就是这样）。
14. **能力位报两处，到任务 3 才声明（后半句是新定的）。** 换机时用 `ping` 里的 `workspace_delta`（按实例现问，和其它 `workspace_*` 一样）；心跳里的 `workspace_delta_v1` 留给展示与第 4b 期的预检。节点 `config.json` 里 `"workspace_delta": false` 可以单独关掉一台。四种后端（`claude`、`codex`、`opencode`、`antigravity`）都声明——工作目录操作与后端无关；助理专用实例、缺少按目录描述符操作接口的平台不声明。任务 1、2 做完时节点还接不住完整的一遍，所以声明放在任务 3。代价：两处要保持一致（都读同一个 `Daemon.delta_sync()`）。
15. **开关只进设置接口和命令行，不加设置页控件**（与第 3a 期的 `session_state_mirror` 同样处理）：`coreman settings set workspace_delta_sync=on` 或 `PUT /api/admin/settings`。代价：管理员在页面上看不到它。
16. **worktree 只在增量同步时带。** 整包复制仍不带 `.coreman-worktrees/`（与今天一样）。目标上用整包复制已有的 `Workspace.repair_worktrees`（`git worktree repair`）改路径，尽力而为：Git 低于 2.30、或主仓库配置里有被守护进程拒绝的执行类设置时修不了，工作树留着源节点的路径。代价：那种情况下开发模式的会话在目标上要重新建 worktree。
17. **直连与中转两条路由都支持**：要传的文件复用 `transfer_pack`，直连拉不通时的退路也照旧。
18. **个人助理不走这条路**：平台侧 `presync` / `sync_fenced` 对助理直接返回，助理专用实例本来就不接名单之外的节点命令，`delta.guard` 是第二道。
19. **目标节点在目录里的每一步都按目录描述符做。** 工作目录里的东西员工写得到（包括上次换走之后还在跑的进程），第 3a 期的评审反复在「按路径先查后做」上发现问题。`runtime_daemon/delta.py` 从工作目录起逐级 `O_NOFOLLOW | O_DIRECTORY` 打开，比对、删除、落位都经描述符；暂存目录里记的「要删的」「要落的」名字逐个过检查，全部合格才动手。收尾的两步（`Workspace.init`、`git worktree repair`）与暂存目录本身沿用现有按路径的代码——它们今天就在整包复制和初始化里这样跑。代价：没有这套系统接口的平台上没有增量同步；目标目录里有删不掉的东西（只读目录、别的用户的文件）时这一遍失败、退回整包复制；`git worktree repair` 那一步仍有与今天整包复制相同的暴露面。
20. **会话状态镜像只随最后一遍走，规矩与整包复制对齐。** 选哪些会话、45 秒预算是第 3a 期的原代码（`Workspace.state_files`），本期不动；最后一遍的每一步都带 `state_mirror`（要两端都报 `workspace_state`）；带到的会话 = 源节点说带了镜像（`state_included`）时清单里列着 `manifest.json` 的那些——最后一遍是严格的，清单里每一项要么目标上按哈希认过没变、要么落位前核对过哈希；这个集合交给 `copy_sessions(carried=...)`，它照旧先问源、再问目标（`session-mirror-status`），都在落位之后；带着镜像打包时节点报「源文件在复制时发生变化」，不带镜像再做一遍增量（只一次）。代价：极少数情况下多做一遍增量。
21. **最后一遍做完，目标上的 `.coreman-state/` 只剩这一遍带来的内容**——带了镜像的会话，目录换成源上那份（多出来的文件、别的实例留下的 `turn.open` 都删掉）；没带的会话、这次根本没带镜像（开关关着、节点不支持、源带不下），目标上次留下的镜像一律删掉。这正是整目录替换的结果。理由：目标上过期的镜像如果留着，会话又没能原生搬过去时，目标节点会把那份旧镜像当成会话的最新状态恢复出去，悄悄丢掉之后的对话——比今天差。员工绑在源节点上期间，目标上不会有它的新轮次，所以目标的镜像不可能比源新。预同步完全不看、不动镜像目录。代价：无（与今天的结果相同）。
22. **`workspace_delta` 的节点调用都经 `workspace_transfer.node_call`。** 第 3a 期的最终评审发现过一个新节点命令因为没登记在 `agent_client.OPERATIONS` 里、在生产上永远发不出去，而测试整体替换了 `call_agent` 所以没看出来。现有的假节点（`tests/api/test_workspace_migration.py` 的 `_real_agents`）断言每个操作都登记过，但它只替换 `workspace_transfer.call_agent`；新模块如果自己导入 `call_agent`，没替换到的调用会落到真的 `call_agent` 上、失败、被当成「退回整包复制」吞掉——测试就成了在测退路。代价：`workspace_transfer` 多一个四行的函数。
23. **被没收尾的增量同步动过的目录标成 `partial`，「使用已有目录」拒绝它。** 今天一次切换失败或取消，目标目录一个字节都没动（只有暂存目录）；有了预同步和就地更新，目标目录可能停在半新半旧的状态。节点在动手之前往所有权标记里记 `syncing`，最后一遍的 `Workspace.init` 重写标记时去掉；`workspace-info` 报 `partial`，`prepare_switch` 在「使用已有目录」时拒绝（409，提示改选「复制当前文件」）。代价：预同步之后取消了切换的管理员，之后不能对那个目录「使用已有目录」，只能复制（增量，很快）；标记在工作目录里，员工自己能把它改掉（只害到自己）；切换预览不提前说明。
24. **节点命令的时限与响应上限。** `workspace-delta` 进 `SLOW_OPERATIONS`（950 秒）：比对要给目标目录里没缓存过的文件算哈希，落位要逐个核对收到的文件。带 `delta` 的 `workspace-export` 也按 950 秒：它要给 `.git` 在内的每个文件算哈希（整包复制时可克隆的仓库不用算），第 3a 期「遍历加 45 秒要在 130 秒之内」的余量对它不够。`workspace-delta` 的响应上限与 `workspace-export` 一样（比对结果是要传的路径，最多 20 万条）。`workspace-skills` 只看几个小文件，用默认的 130 秒。代价：一次增量导出最长占住节点的操作锁 950 秒（与打包相同）。
25. **预同步期间员工被别的操作动过就不接着换。** 它没被隔离，管理台可以编辑、删除它（今天迁移中的员工不能）。做完重新加锁时核对：实例、工作目录、模型都没变，状态还是 `ready`，这一行还在；否则 409「迁移状态已变化」。`模型` 在里面是因为 `switch_relay` 进 `prepare_switch` 之前已经按当时的模型算好了换过去用的模型。代价：预同步期间改过员工的，切换要重新发起。
26. **开关关着时平台多做的只有读设置。** `sync_fenced`、`skills_present`、`presync` 各在自己别的条件都满足之后读一次 `workspace_delta_sync`（各读各的：预同步可能比第二遍早二十分钟，关掉开关要马上生效）。发给节点的每一次调用——操作、顺序、带的字段、动作与目录与清单路径这些参数——与今天完全一样，任务 4 的测试按第 3b 期建成之后、没有本期改动时实际跑出来的调用序列钉住（`FULL_COPY_CALLS`）。开关开着而源节点没升级时多一条 `ping`（要问了才知道它不支持）。代价：每次要搬文件的切换多一到三次按主键的查询。
27. **迁移编号 `0147`**（主干占了 `0141`，整串分支顺延之后第 3b 期的 `chat_sessions.rebound_from` 是 `0146`）。实现时被占了就取下一个空号。
28. **只改绑定的快路（第 3b 期）排在预同步之前，走了快路就没有预同步。** `switch_relay` 先做取锁之前的现场确认（`rebind.ready`），锁住员工后 `rebind_bound` 改成了就直接返回，根本不进 `prepare_switch`；预同步在 `prepare_switch` 里，所以管理台发起的作业最后是只改绑定时不会先预同步（第 3b 期自己的用例 `test_background_switch_job_only_rebinds_and_says_so` 钉着作业只发那七条命令，本期之后仍然成立）。现场确认说过「目标看得到同一份目录」而锁里又没能只改绑定的（技能安装在排队、设置刚被关掉……），照原来的流程换，但这次不预同步（`presync and ready is None`）：目录是同一份，没有东西可同步，原来的流程自己会探测共享盘并跳过复制。代价：无——那种情况下预同步自己的共享盘探测也会跳过，只是白问几次节点。
29. **搬会话那一步原样不动，两条路都一样。** 第 3b 期的做法在文件复制之后：`prepare_switch(rebound=…)` 按库里此刻的值重读（`pending_elsewhere`），只改绑定之后还没接过来、原生记录在别的实例上的会话不从正要离开的实例导出（`copy_sessions(only=…)` 把它们排除在外，那里至多是一份更旧的副本），改由 `fetch_rebound(pending=…)` 从记号里的实例取，最后去掉记号。增量这条路只换掉「复制文件」那一个调用，返回的也是同一种集合，所以它之后的这一整段一字不改地照做（任务 4 `test_delta_switch_fetches_a_session_still_held_by_an_earlier_instance`：正要离开的实例上留着一份旧副本，会话只从持有它的实例导出一次）。预同步不搬、不问任何会话。代价：无。
30. **本期不新问节点镜像的事。** 节点答 `session-mirror-status` 之前要等工作目录空闲（最多 30 秒，占着它的操作锁），所以第 3b 期规定员工有轮次在那台节点上跑时不问。本期唯一的出处仍是 `copy_sessions`，在最后一遍落位之后——那时员工已被隔离、手上的轮次都等完了，与整包复制是同一个位置、同一个条件；预同步（员工还在跑）一次都不问（任务 6 的用例断言它排在最后一遍之后）。代价：无。

## 与前面各期建成的代码的接缝

逐项核对过的地方（对应的测试在括号里）：

- **哪些切换会走到预同步。** `prepare_switch` 的调用方只有 `switch_relay`，而且在只改绑定的快路（`rebind.ready` → `rebind_bound`）没走成之后才到；`switch_relay` 的调用方是切换接口（同步调用 `drain=False`；`background=true` 时只排作业）、`RelaySwitchHandler`（三种来源：`admin`、`auto`、卡片）、自动切换的当场改绑定（`_try_rebind`，它只调 `rebind_bound`，不调 `prepare_switch`）。只有 `RelaySwitchHandler` 在 `origin == "admin"` 时传 `presync=True`，而且只在现场确认没说「同一份目录」时才真的传下去（任务 6 `test_only_console_jobs_ask_for_a_presync`、`test_only_switches_started_from_the_console_presync`、`test_console_switch_to_an_instance_that_sees_the_same_directory_never_presyncs`）。
- **预同步期间（管理台发起的作业在跑，员工是 `ready`）别的机制怎么看这位员工。** 认领任务的 SQL 只看 `workspace_state='ready'`：照常认领，这正是预同步的目的。`auto_switch_act._switch_in_flight` 查的是「有没有未结束的 `relay_switch` 任务」：作业在跑，所以是真，自动切换不会给它再排一个，也不会当场改绑定（`_try_rebind` 见到 `in_flight` 就让位）；`ensure_capacity` 先判「账号没用完 → `healthy`」，员工照常跑。`auto_switch.plannable` 只看 `ready`，为真——但动手之前 `_switch_in_flight` 已经挡住。管理台的 `_start_switch_job` 查到未结束的切换作业会 409。reaper 按任务心跳判失联，与员工状态无关；失联时调 `release_fence`，任务 6 让它认出预同步那句进度并换掉（`test_reaper_clears_the_presync_phase_of_a_lost_switch_job`）。
- **自动切换（`origin: "auto"`）与限流卡片的作业**不做预同步，文件这一段只比今天多一个选择：隔离之后先试增量，不成就整包。`recheck`、`relay_done`、作业的失败处理都没有改；增量没做成时走的就是今天的整包复制，再失败就是今天的失败。
- **「正在换运行时」提示的出处**只有 `inbound._notice_migrating`（消息到达时员工是 `migrating`）。`capacity.py` 的 `relay` / 等额度分支只在任务载荷上记 `queued_migrating`、不发这句，本期不动它们。只改绑定不隔离员工，不会出这句。
- **`copy_files` 返回带到目标的会话集合**，`copy_sessions` 收 `carried=`、`mirror_visible=`（第 3a 期）和 `only=`、`budget=`（第 3b 期）；`sync_fenced` 的返回值与 `copy_files` 同义，`prepare_switch` 里复制文件之后的代码（部署记忆、`pending_elsewhere`、`copy_sessions(only=…)`、`fetch_rebound(pending=…)`、去掉记号）一字不改。
- **`workspace-pack` 读源文件经 `Workspace.source_file`**（镜像里的文件按目录描述符打开）：宽容模式套在它外面，镜像文件的读取方式不变。
- **第 3b 期在本期要改的函数里已经有的东西**：`switch_relay` 调 `prepare_switch` 的最后一个参数是 `rebound=pending,`；`prepare_switch` 的最后一个参数是 `rebound`，说明的最后一段讲的是它；`prepare_switch` 收尾处在 `bot.workspace_phase = "完成切换"` 之前有去掉记号的循环。本期的新参数（`notes`、`presync`）和新段落都接在它们后面，引用的原文就是这几行。

### 预同步期间，隔离原本挡住的每一样东西怎么办

预同步不缩短、不取消任何等待：它是在同一次隔离与等待**之前**多出来的一段。之后照旧隔离、照旧等手上的事结束，最后一遍是严格的。所以下面每一样在预同步期间都照常进行，它们留下的任何改动由最后一遍补齐：

| 隔离挡住的 | 预同步期间 | 之后 |
|---|---|---|
| 对话轮次、定时任务的执行 | 照常认领、照常在源节点上跑，照常改文件 | 隔离后不再认领，`memory_transfer.drain` 等在跑的结束；最后一遍补上这期间的改动 |
| 技能安装（`skill_install` 任务） | 照常认领、照常往源目录里装；装到一半时第一遍可能带走半截文件（宽容模式，不算失败） | 隔离后在跑的由 `drain` 等完，最后一遍带走装好的文件；排队没认领的与今天一样不等（换完之后由安装任务自己按那时的实例与目录处理）。任务 5 只保留状态已是 `installed` 且文件在目标上的 |
| 后台阶段的会话（进程长驻） | 照常跑 | 与今天一样：切换完成时 `background_runs.close_for_bot` |
| 记忆回收与部署 | 不碰（`.coreman-memory/` 不随同步走） | 隔离后照旧 `recover` → 最后一遍清掉目标上的旧记忆文件 → `deploy` |
| 节点上的镜像队列 | 源节点照常每轮镜像；预同步不带、不看 `.coreman-state/` | 最后一遍带镜像前，源节点照第 3a 期的做法先等刚结束的一轮镜像完 |
| 管理台对员工的编辑、删除、别的工作目录操作（迁移中会被拒绝） | 不拒绝 | 预同步做完重新加锁时核对：实例、目录、模型变了，状态不是 `ready`，或这一行没了，就 409 停下（ruling 25） |
| 目标目录不被别的员工占用 | 库里还没记下迁移目标（那要到隔离时） | 目标目录里有本员工的所有权标记，别的员工初始化或换过来都会被节点拒绝；隔离前重新 `reserve_workspace` |

预同步新带来的一点：它在两台节点上各有一次可能很长的节点命令（源节点出清单、目标节点比对，都要算哈希），节点命令按节点排队，所以这期间同一台节点上别的员工的目录操作（文件管理、技能安装、别人的换机、只改绑定的现场探测）要等它；对话轮次不走这把锁，不受影响。整包复制的导出今天也这样占着锁，只是那时本员工已经被隔离。只能在真机上量。

### 写给别的进程看的记号，各自怎么作废

| 记号 | 谁看它 | 作废规则 |
|---|---|---|
| `bots.workspace_eta` | 网关（提示里的预计时间） | 只在 `migrating` 且时间未到时用；开始隔离、改走整包、完成、失败、作业断了都清空（ruling 11） |
| 所有权标记里的 `syncing`（`workspace-info.partial`） | 平台（拒绝「使用已有目录」） | 最后一遍的 `Workspace.init` 重写标记时去掉；整包复制换掉整个目录。节点或平台回滚到没有本期的版本之后这条保护就不在了（旧节点的初始化会把标记重写掉、旧平台不看 `partial`） |
| `workspace_phase` 里「预同步文件（员工照常工作）」这句（状态是 `ready`） | 只给人看；`release_fence` 据它认出断在预同步的作业 | 预同步结束时清掉；作业断了由 `release_fence` 换掉。旧版本的 reaper 不认识它，那句话会留到下一次切换 |

## 只能在真机上验证的

- 大目录第一次出清单、第一次比对（全部算哈希）是否在节点命令的 950 秒之内；超时会退回整包复制，不会失败。
- 网络存储（NAS）上按目录描述符逐级打开、`renameat` 落位、目录遍历的耗时；属主不同的共享目录里 `fchmod` 会不会被拒绝（被拒绝就退回整包复制）。
- 第一遍与第二遍的实际用时、预计时间准不准、20 万文件时守护进程的内存。
- 各节点的 Git 版本是否够 `git worktree repair` 两头都修。
- 办公室节点之间直连路由下的增量同步。
- 预同步期间，源节点与目标节点上别的员工的目录操作（文件管理、技能安装、换机、只改绑定前的探测）要等多久：节点命令按节点排队，出清单与比对各占一次。
- 只改绑定之后还有会话没接过来的员工，再做一次增量切换：那个会话从更早的实例取到了目标上并原生续聊。
- Linux 节点上的全部节点测试（写计划时在 macOS 上跑；CI 在 Linux 上跑）。
- 会话状态镜像开着时，经增量同步带过去的会话在目标上原生续聊（第 3a 期的真机清单里那几项，在这条路上再走一遍）。

## 给后面各期的接口

- 节点：`runtime_daemon.workspace.forbidden(name, transfer=False, state=False, delta=False)`、`Workspace.delta_mode`、`WORKTREES_DIR`；`runtime_daemon/delta.py` 的 `SUPPORTED`、`guard(ws)`、`managed(name, state)`、`member(ws, name, state)`、`open_root(ws)`、`open_parent(root, parts, create=False, private=False)`、`read_at(parent, name, limit)`、`tree(ws, root, wanted, state)`、`plan(ws)`、`apply(ws)`、`skills(ws)`。第 4b 期要让依赖目录随同步走时，改的是 `managed` 与源节点的排除规则，落位仍经 `open_parent`。
- 平台：`coreman.core.bots.workspace_delta` 的 `enabled(session)`、`supported(source_ping, target_ping)`、`run_pass(...)`、`presync(...)`、`sync_fenced(...)`、`skills_present(...)`、`Pass`、`clock`；`workspace_transfer.node_call(...)`。
- `prepare_switch(..., notes: dict | None = None, presync: bool = False)`：往 `notes` 里记给调用方的结果（本期只有 `skills_present`）；`switch_relay(..., presync: bool = False)`。第 6 期的「整台节点腾空」如果要让还能干活的员工先预同步，给它的作业传 `presync=True`；额度引发的不要传。

## Global Constraints

- 这是公开仓库。代码、注释、测试、文档、提交信息里不出现任何公司名、内部域名、内部机器名或员工名、真实账号、IP 地址、本机绝对路径；示例一律用 `example.com`、`demo-bot`、`node-1`。
- 只做本计划列出的改动，不顺手改相邻代码、注释、格式。
- 注释与给人看的文案用中文，风格跟周围代码一致；CHANGELOG 的 `[Unreleased]` 条目用英文。
- 设置项 `workspace_delta_sync`：取值 `off` | `on`，默认 `off`。节点 `ping` 能力位 `workspace_delta`（`1` / `0`），心跳能力位 `workspace_delta_v1`。节点命令 `workspace-delta`（`action`: `plan` / `apply` / `abort`）、`workspace-skills`。请求字段 `delta`、`tolerant`、`final`。所有权标记里的键 `syncing`，`workspace-info` 回答里的 `partial`。列 `bots.workspace_eta`（迁移 `0147`）。文案键 `switch_in_progress_eta`。节点配置键 `workspace_delta`。这些名字不要改。
- **开关关着（默认）时零变化：** 平台发给节点的命令序列（连 `ping` 在内）和每条命令的字段与今天完全一样。任务 1、2、4、5、6 里各有测试钉住这一点，不能删。任一端节点不报 `workspace_delta`、或目标目录里没有本员工的副本时，照旧整包复制。
- **任何失败都不比今天差：** 增量的任何一步没做成，同一次切换里改走今天的整包复制；整包复制再失败，落到现有的失败处理：绑定不变、员工回到 `ready`、原因写在 `workspace_error`。新代码不引入「切了一半」的状态。
- **个人助理不变：** 助理换运行时不出清单、不比对、不查技能（任务 4、6 有测试）。
- **目标节点上、员工工作目录里的操作一律按目录描述符做**（见第 19 条）：新代码不许出现「按路径检查，再按路径删或写」。暂存目录（`<项目主目录>/.coreman-transfer-*`）不在此列。
- 节点侧 `OperationError(...)` / `self.error(...)` / `ws.error(...)` 只能带一个固定的中文字符串（`tests/unit/test_runtime_daemon_errors.py` 会扫描 `runtime_daemon/*.py`）。
- 新增的节点命令必须登记在 `coreman/core/relay/agent_client.py` 的 `OPERATIONS` 里（任务 4）；测试里的假节点都要断言收到的操作登记过——沿用 `tests/api/test_workspace_migration.py` 的 `_real_agents`，不要另写一个整体替换 `call_agent` 而不做这条断言的假节点。
- 测试不依赖墙上时钟：要用时的地方替换 `workspace_delta.clock`、`inbound.utcnow` 这两个模块级的名字，不动 `time` 模块；要「等不到」的地方用一个永不置位的 `asyncio.Event`，不用 `sleep` 赛跑。
- 迁移只加列，开头保留 `op.execute("SET LOCAL lock_timeout = '5s'")`，上一个版本的代码不读新列也能跑。建迁移前执行 `ls migrations/versions | tail -3` 和 `git ls-tree --name-only origin/main migrations/versions/ | tail -3`，取下一个空号。
- 节点侧的改动（`runtime_daemon/`）要升级运行时节点才生效；平台必须对没升级的节点照常工作。守护进程最低支持 Python 3.10：`runtime_daemon/` 里不用更新版本才有的标准库接口。
- 文案键在 `coreman/core/i18n/messages.py` 的 `zh` 和 `ja` 两张表里都要加。
- 跑 pytest 前先 export 任务派发里说明的三个变量（`TEST_DATABASE_URL`、`PYTEST_XDIST_WORKER`、`COREMAN_CONFIG_DIR`）。不要加 `-n`，不要跑全量测试，只跑每个任务列出的文件（任务 4～7 另跑整个 `tests/unit` 目录）。
- 检查命令：`uv run pytest <文件> -q`、`uv run ruff check <改过的文件>`、`uv run ruff format --check <改过的文件>`、`uv run mypy coreman`。ruff 把中文字符按两格宽计行长（上限 100），照抄本计划的代码不会超。
- 提交：只 `git add` 自己改过的文件（按路径逐个写，不用 `-A` 或 `.`）。提交信息写进一个新文件，第一行是任务给的标题，空一行，再写**你自己这次会话规定的** `Co-Authored-By:` 行（不要照抄别的提交或本计划），然后 `git commit -F <那个文件>`。不 push，不开 PR。
- 计划里引用现有代码用的是原文，行号可能已经变了：按引用的文字定位。「把……改成……」里上半段是要找的原文（在那个文件里恰好出现一次），下半段是替换后的样子。引用的文字对不上时，按任务写明的行为做最小的调整，并在汇报里说明。
- 测试里「这时就 PASS」的用例钉住的是今天的行为或边界，改完之后必须仍然 PASS；它们不是漏写了断言。

## File Structure

| 文件 | 任务 | 改什么 |
|---|---|---|
| `runtime_daemon/workspace.py` | 1、2、3 | 常量；`forbidden` 的 `delta`；哈希缓存上限；`Workspace.delta_mode`；`export` 的增量模式；打包与解包的宽容模式；`info` 的 `partial`；`delta`、`skills` 两个方法 |
| `runtime_daemon/delta.py`（新） | 2、3 | 目标节点按目录描述符比对、落位；记下并修 worktree 路径；查技能文件 |
| `runtime_daemon/agent.py`、`runtime_daemon/daemon.py` | 2、3 | `Agent.delta_sync`；`ping` 的 `workspace_delta`；`Daemon.delta_sync`；心跳 `workspace_delta_v1` |
| `coreman/core/bots/workspace_delta.py`（新） | 4、5、6 | 平台编排：开关、一遍同步、隔离内那一遍、技能文件在不在、预同步 |
| `coreman/core/bots/workspace_transfer.py` | 4、5、6 | `node_call`；`prepare_switch` 接上；`release_fence` 认预同步 |
| `coreman/core/bots/switch_relay.py` | 5、6 | 文件到了的技能不重装；`presync` 参数 |
| `coreman/runtime/worker/relay_switch.py` | 6 | 管理台发起的作业传 `presync` |
| `coreman/core/settings_schema.py`、`coreman/api/routers/runtime_protocol.py`、`coreman/core/relay/agent_client.py` | 4 | 设置项、心跳能力位、节点命令白名单、时限与响应上限 |
| `coreman/core/db/models/bots.py`、`migrations/versions/0147_bot_workspace_eta.py`（新） | 4 | `bots.workspace_eta` |
| `coreman/runtime/gateway_common/inbound.py`、`coreman/core/i18n/messages.py` | 7 | 提示里带「大约 N 秒」 |
| `tests/unit/runtime_delta_helpers.py`（新） | 1 | 节点测试共用的助手 |
| `tests/unit/test_runtime_delta_export.py`、`test_runtime_workspace_delta.py`、`test_runtime_delta_worktrees.py`（新） | 1、2、3 | 节点一侧 |
| `tests/unit/test_workspace_delta.py`（新） | 4 | 平台一侧的纯判断 |
| `tests/unit/test_agent_client.py`、`test_runtime_daemon_health.py`、`test_settings_schema.py`、`tests/api/test_settings.py`、`tests/api/test_workspace_migration.py`、`tests/integration/test_switch_jobs.py`、`tests/integration/test_busy_choice.py` | 3～7 | 各任务追加 |
| `docs/features/runtime-auto-switch.md`、`runtime_daemon/README.md`、`CHANGELOG.md` | 8 | 说明、节点配置键、更新日志 |

---

### Task 1: 节点——`workspace-export` 的增量模式

源节点一侧。平台带 `delta: true` 时，`workspace-export` 给出按文件比对用的完整清单：不走「目标重新克隆」那条路（`.git` 照文件带）、带上开发模式的 `.coreman-worktrees/`、每个文件多一项 `mtime`、哈希缓存不按老路径那个小上限清。不带这个参数时一个字节都不变。这个任务还不声明能力（节点要到任务 3 才能接完整的一遍同步，能力位在那里声明）。

**Files:**
- Modify: `runtime_daemon/workspace.py`（常量、`forbidden`、`cached_digest`、`Workspace.__init__`、`Workspace.path`、`Workspace.export`、`Workspace.validate_manifest`）
- Create: `tests/unit/runtime_delta_helpers.py`、`tests/unit/test_runtime_delta_export.py`

**Interfaces:**
- Produces: `runtime_daemon.workspace.WORKTREES_DIR == ".coreman-worktrees"`、`DIGEST_LIMIT == 20000`、`DELTA_DIGEST_LIMIT == 250000`；`forbidden(name, transfer=False, state=False, delta=False)`；`cached_digest(cache, path, limit=None)`（`None` 即 `DIGEST_LIMIT`）；`Workspace.delta_mode: bool`（请求里 `delta is True`）。
- Produces: `workspace-export` 带 `delta: true` 时：`repos` 恒为 `[]`，清单含 `.git` 与 `.coreman-worktrees/` 下的文件，文件项多 `mtime`（整数秒）；再带 `tolerant: true`（预同步，员工还在干活）时，遍历途中消失的文件跳过而不是整个清单失败。同时带 `state_mirror: true` 时照旧（第 3a 期）在末尾附上 `.coreman-state/` 里完整的会话镜像与 `state_included`——挑哪些、45 秒的时限都是原来那段代码，本任务不动它。
- Produces（测试助手 `tests/unit/runtime_delta_helpers.py`）：`make_agent(tmp_path)`、`call(agent, kind, working_dir, **kw)`、`git(cwd, *args)`、`sync(agent, source, target, *, final=True, tolerant=False, between=None, **flags)`、`snapshot(folder)`。`sync` 调的 `workspace-delta` 命令任务 2 才有，本任务的测试不用它。

- [ ] **Step 1: 写测试助手**

新建 `tests/unit/runtime_delta_helpers.py`（任务 2、3 的测试也用它）：

```python
"""增量同步节点测试共用的助手：一个节点上的两个目录扮演源与目标，`sync` 走一遍平台做的那几步。"""

import base64
import os
import subprocess
import uuid

from runtime_daemon.agent import Agent


def make_agent(tmp_path):
    root = tmp_path / "workspaces"
    root.mkdir()
    return Agent(
        root=root,
        home=tmp_path / "home",
        api_url="https://example.com",
        token="synthetic-test-token-123456789",
        relay_id="test",
        sessions_dir=tmp_path / "relay-sessions",
    )


def call(agent, kind, working_dir, **kw):
    return agent.dispatch(
        {"type": "workspace-" + kind, "working_dir": working_dir, "bot_id": "b1", **kw}
    )


def git(cwd, *args):
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def sync(agent, source, target, *, final=True, tolerant=False, between=None, **flags):
    """平台做的那几步：源出清单 → 目标比对 → 只把要传的打包送过去 → 目标就地落位。

    `between(export)` 在出完清单、打包之前调用，用来模拟员工这时还在改文件。
    """
    transfer = str(uuid.uuid4())
    flags = {"delta": True, **({"tolerant": True} if tolerant else {}), **flags}
    export = call(agent, "export", source, **flags)
    planned = call(
        agent,
        "delta",
        target,
        action="plan",
        transfer_id=transfer,
        manifest=export["manifest"],
        final=final,
        **flags,
    )
    wanted = set(planned["need"])
    need = [entry for entry in export["manifest"] if entry["path"] in wanted]
    if between is not None:
        between(export)
    if any("link" not in entry for entry in need):
        packed = call(
            agent, "pack", source, action="create", transfer_id=transfer, manifest=need, **flags
        )
        offset = 0
        while True:
            chunk = call(
                agent, "pack", source, action="read", transfer_id=transfer, offset=offset, **flags
            )
            call(
                agent,
                "unpack",
                target,
                action="write",
                transfer_id=transfer,
                offset=offset,
                data=chunk["data"],
                **flags,
            )
            offset += len(base64.b64decode(chunk["data"]))
            if chunk["eof"]:
                break
        call(
            agent,
            "unpack",
            target,
            action="extract",
            transfer_id=transfer,
            size=packed["size"],
            hash=packed["hash"],
            **flags,
        )
        call(agent, "pack", source, action="remove", transfer_id=transfer, **flags)
    applied = call(
        agent, "delta", target, action="apply", transfer_id=transfer, final=final, **flags
    )
    return planned, applied


def snapshot(folder):
    """目录里随同步走的内容：{相对路径: 内容或链接指向}（不含平台自己的文件）。"""
    found = {}
    for parent, dirs, files in os.walk(folder):
        dirs[:] = [d for d in dirs if d not in {"node_modules", ".venv"}]
        for name in dirs + files:
            path = os.path.join(parent, name)
            rel = os.path.relpath(path, folder)
            if rel.split(os.sep)[0].startswith(".coreman-") or name.startswith(".env"):
                continue
            if os.path.islink(path):
                found[rel] = "-> " + os.readlink(path)
            elif os.path.isfile(path):
                with open(path, "rb") as f:
                    found[rel] = f.read()
    return found
```

- [ ] **Step 2: 写失败的测试**

新建 `tests/unit/test_runtime_delta_export.py`：

```python
"""增量同步（源节点一侧）：workspace-export 带 delta 时的清单。"""

import pytest

import runtime_daemon.workspace as workspace_module
from runtime_daemon import state_mirror, worktree
from runtime_daemon.agent import OperationError
from tests.unit.runtime_delta_helpers import call, git, make_agent

# 任务开始时这个名字还没有：按属性取，每条测试各自失败，而不是整个文件收集不了。
WORKTREES = ".coreman-worktrees"


@pytest.fixture
def agent(tmp_path):
    return make_agent(tmp_path)


@pytest.fixture
def source(agent):
    """一个有几样东西的源目录 one。"""
    call(agent, "init", "one")
    one = agent.root / "one"
    (one / "keep.txt").write_text("same\n")
    (one / "docs").mkdir()
    (one / "docs/a.md").write_text("a\n")
    (one / "latest").symlink_to("keep.txt")
    return one


def test_worktree_directory_name_matches_the_dev_mode_module():
    assert workspace_module.WORKTREES_DIR == worktree.DIRECTORY == WORKTREES


def test_export_without_the_flag_is_unchanged(agent, source):
    """开关关着时平台不带 delta：清单没有 mtime，开发模式的 worktree 照旧不带。"""
    (source / WORKTREES / "s1").mkdir(parents=True)
    (source / WORKTREES / "s1/file.txt").write_text("x\n")
    export = call(agent, "export", "one")
    assert not any("mtime" in entry for entry in export["manifest"])
    assert not any(entry["path"].startswith(WORKTREES) for entry in export["manifest"])
    assert sorted(entry["path"] for entry in export["manifest"]) == [
        ".claude/skills",
        ".gitignore",
        "AGENTS.md",
        "CLAUDE.md",
        "docs/a.md",
        "keep.txt",
        "latest",
    ]


def test_delta_export_lists_everything_that_travels(agent, source):
    (source / WORKTREES / "s1").mkdir(parents=True)
    (source / WORKTREES / "s1/file.txt").write_text("x\n")
    (source / "node_modules").mkdir()
    (source / "node_modules/dep.js").write_text("deps stay\n")
    (source / ".env").write_text("TOKEN=1\n")
    (source / ".coreman-memory").mkdir(exist_ok=True)
    (source / ".coreman-memory/MEMORY.md").write_text("memory goes through the platform\n")
    (source / "docs/.coreman-x").write_text("daemon-private names never travel\n")
    export = call(agent, "export", "one", delta=True, git=True)
    paths = {entry["path"] for entry in export["manifest"]}
    assert {"keep.txt", "docs/a.md", "latest", f"{WORKTREES}/s1/file.txt"} <= paths
    assert not any(
        p.startswith(("node_modules", ".env", ".coreman-memory", ".coreman-state")) for p in paths
    )
    assert "docs/.coreman-x" not in paths
    files = [entry for entry in export["manifest"] if "link" not in entry]
    assert all(isinstance(entry["mtime"], int) and len(entry["hash"]) == 64 for entry in files)
    # 增量同步按文件比对，不走「目标重新克隆」那条路。
    assert export["repos"] == []
    assert "state_included" not in export


def test_only_the_top_level_worktrees_directory_is_let_through(agent, source):
    (source / "docs" / WORKTREES).mkdir()
    (source / "docs" / WORKTREES / "inner.txt").write_text("not the dev-mode directory\n")
    export = call(agent, "export", "one", delta=True)
    assert not any(WORKTREES in entry["path"] for entry in export["manifest"])


def test_delta_export_takes_a_git_repository_file_by_file(agent, source):
    repo = source / "app"
    git(source, "init", "-q", "-b", "main", str(repo))
    (repo / "app.py").write_text("print(1)\n")
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", "init")
    git(repo, "remote", "add", "origin", "https://example.com/team/app.git")
    export = call(agent, "export", "one", delta=True, git=True)
    paths = {entry["path"] for entry in export["manifest"]}
    assert "app/app.py" in paths and "app/.git/HEAD" in paths
    assert export["repos"] == []


def test_delta_export_carries_the_session_mirror_exactly_as_the_full_copy_does(
    agent, source, monkeypatch
):
    """带 state_mirror 时镜像由原来那段代码挑（只带完整的会话镜像）：两种清单里它的部分一样。"""
    sid = "11111111-1111-4111-8111-111111111111"
    project = agent.claude_project_dir(str(source))
    project.mkdir(parents=True, exist_ok=True)
    (project / f"{sid}.jsonl").write_text('{"type":"user"}\n' * 3)
    assert state_mirror.mirror(agent, str(source), sid) == "mirrored"
    full = call(agent, "export", "one", state_mirror=True)
    delta = call(agent, "export", "one", delta=True, state_mirror=True)
    assert full["state_included"] is True and delta["state_included"] is True

    def mirrored(export):
        return sorted(
            (entry["path"], entry["size"], entry["hash"])
            for entry in export["manifest"]
            if entry["path"].startswith(".coreman-state/")
        )

    assert mirrored(delta) == mirrored(full)
    assert f".coreman-state/claude/{sid}/manifest.json" in {p for p, _, _ in mirrored(delta)}


def test_presync_export_skips_a_file_that_vanishes_while_listing(agent, source, monkeypatch):
    """预同步时员工还在干活：列出来之后才删掉的文件不让整个清单失败。别的时候照旧报错。"""
    real = workspace_module.digest

    def vanish(path):
        if path.name == "a.md":
            path.unlink()
        return real(path)

    monkeypatch.setattr(workspace_module, "digest", vanish)
    agent.digests.clear()
    export = call(agent, "export", "one", delta=True, tolerant=True)
    paths = {entry["path"] for entry in export["manifest"]}
    assert "docs/a.md" not in paths and "keep.txt" in paths
    (source / "docs/a.md").write_text("a\n")
    agent.digests.clear()
    for flags in ({"delta": True}, {"tolerant": True}, {}):
        with pytest.raises(OperationError, match="工作区操作失败"):
            call(agent, "export", "one", **flags)
        (source / "docs/a.md").write_text("a\n")
        agent.digests.clear()


def test_digest_cache_limit_is_wider_for_delta(agent, source, monkeypatch):
    """两遍之间靠哈希缓存免重算：增量同步不按老路径那个小上限清缓存。"""
    monkeypatch.setattr(workspace_module, "DIGEST_LIMIT", 2, raising=False)
    hashed = []
    real = workspace_module.digest
    monkeypatch.setattr(workspace_module, "digest", lambda path: hashed.append(path) or real(path))
    # 老路径还是原来的上限：超过就整个清掉重来。
    agent.digests.clear()
    call(agent, "export", "one")
    assert len(hashed) > 3 and len(agent.digests) <= 3
    agent.digests.clear()
    hashed.clear()
    call(agent, "export", "one", delta=True)
    first = len(hashed)
    assert first > 3 and len(agent.digests) == first
    call(agent, "export", "one", delta=True)
    assert len(hashed) == first  # 第二遍一个都不用重算
```

- [ ] **Step 3: 跑测试确认失败**

Run: `uv run pytest tests/unit/test_runtime_delta_export.py -q`
Expected: 5 failed, 3 passed。这时就 PASS 的三条钉住的是现状与边界，改完之后必须仍然 PASS：`test_export_without_the_flag_is_unchanged`（不带参数时清单不变）、`test_only_the_top_level_worktrees_directory_is_let_through`（只放行顶层那一个目录名）、`test_delta_export_carries_the_session_mirror_exactly_as_the_full_copy_does`（镜像那一段不受增量模式影响）。失败的五条：`AttributeError: module 'runtime_daemon.workspace' has no attribute 'WORKTREES_DIR'`；清单里没有 `.coreman-worktrees/s1/file.txt`；清单里没有 `app/app.py`（仓库被当成可克隆的，只给了描述）；预同步那条是 `OperationError: 工作区操作失败，请检查文件、目录及迁移参数`（途中消失的文件让整个清单失败）；缓存那条在 `len(agent.digests) <= 3` 上失败（上限写死在函数里，`DIGEST_LIMIT` 还不起作用）。

- [ ] **Step 4: 常量**

`runtime_daemon/workspace.py`。两处：

把

```python
DIRECT_PACK_LIMIT = DIRECT_MAX_TOTAL + DIRECT_MAX_FILES * 1024 + CHUNK
# 换机暂存目录超过这个时长还在，一定是中断的迁移留下的（单次迁移最长 30 分钟）。
STALE_STAGE = 6 * 3600
SHA = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
PROBE_TOKEN = re.compile(r"[0-9a-f]{32}")
MARKER = ".coreman-workspace.json"
```

改成：

```python
DIRECT_PACK_LIMIT = DIRECT_MAX_TOTAL + DIRECT_MAX_FILES * 1024 + CHUNK
# 换机暂存目录超过这个时长还在，一定是中断的迁移留下的（单次迁移最长 30 分钟）。
STALE_STAGE = 6 * 3600
# 哈希缓存的条数上限。增量同步两遍之间靠它免去重算，按直连的文件数上限放宽。
DIGEST_LIMIT = 20000
DELTA_DIGEST_LIMIT = 250000
SHA = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
PROBE_TOKEN = re.compile(r"[0-9a-f]{32}")
MARKER = ".coreman-workspace.json"
```

把

```python
MEMORY_DIR = ".coreman-memory"
# 会话状态镜像（见 state_mirror.py）：每个 relay 会话的原生文件在工作目录里留的一份副本。
STATE_DIR = ".coreman-state"
EXCLUDED = {
    ".git",
    ".ssh",
```

改成：

```python
MEMORY_DIR = ".coreman-memory"
# 会话状态镜像（见 state_mirror.py）：每个 relay 会话的原生文件在工作目录里留的一份副本。
STATE_DIR = ".coreman-state"
# 开发模式的 worktree（worktree.py 的 DIRECTORY；那边会反向导入本模块，这里不 import）。
# 平时换机复制不带，增量同步（delta）时带上，目标节点再用 git worktree repair 改成新路径。
WORKTREES_DIR = ".coreman-worktrees"
EXCLUDED = {
    ".git",
    ".ssh",
```

- [ ] **Step 5: `forbidden` 放行顶层的 `.coreman-worktrees/`；哈希缓存上限可指定**

同一个文件。`forbidden` 的签名与说明：

把

```python
def forbidden(name, transfer=False, state=False):
    """transfer=True 用于换机复制：.git 随工作目录一起迁移，文件管理里仍然看不到它。
    再加 state=True（平台要求带上会话状态镜像）时，放行工作目录顶层的 .coreman-state/。

```

改成：

```python
def forbidden(name, transfer=False, state=False, delta=False):
    """transfer=True 用于换机复制：.git 随工作目录一起迁移，文件管理里仍然看不到它。
    再加 state=True（平台要求带上会话状态镜像）时，放行工作目录顶层的 .coreman-state/。
    再加 delta=True（增量同步）时，放行工作目录顶层的 .coreman-worktrees/。

```

`forbidden` 的函数体：

把

```python
    if transfer and state and parts[:1] == (STATE_DIR,):
        # 只放行顶层这一个目录名：它里面的路径照常检查。
        parts = parts[1:]
    return any(
```

改成：

```python
    if transfer and state and parts[:1] == (STATE_DIR,):
        # 只放行顶层这一个目录名：它里面的路径照常检查。
        parts = parts[1:]
    if transfer and delta and parts[:1] == (WORKTREES_DIR,):
        parts = parts[1:]
    return any(
```

`cached_digest`：

把

```python
def cached_digest(cache, path):
    """换机按块读取时每块都要带整文件哈希；按 inode、大小与修改时间缓存，大文件不再每块重算。"""
    st = path.stat()
    key = (str(path), st.st_ino, st.st_size, st.st_mtime_ns)
    if key not in cache:
        if len(cache) > 20000:
            cache.clear()
```

改成：

```python
def cached_digest(cache, path, limit=None):
    """换机按块读取时每块都要带整文件哈希；按 inode、大小与修改时间缓存，大文件不再每块重算。"""
    st = path.stat()
    key = (str(path), st.st_ino, st.st_size, st.st_mtime_ns)
    if key not in cache:
        if len(cache) > (DIGEST_LIMIT if limit is None else limit):
            cache.clear()
```

- [ ] **Step 6: `Workspace` 记下增量模式，路径检查按它放行**

`Workspace.__init__`：

把

```python
        # 平台要求换机复制带上会话状态镜像（.coreman-state/）；两端都报 workspace_state 时才会传。
        self.state = data.get("state_mirror") is True
        self.bot = str(data.get("bot_id") or "")
```

改成：

```python
        # 平台要求换机复制带上会话状态镜像（.coreman-state/）；两端都报 workspace_state 时才会传。
        self.state = data.get("state_mirror") is True
        # 增量同步（两端都报 workspace_delta 时平台才会传）：带上开发模式的 worktree。
        self.delta_mode = data.get("delta") is True
        self.bot = str(data.get("bot_id") or "")
```

`Workspace.path`（两处 `forbidden` 调用都多传一个参数）：

把

```python
        p = PurePosixPath(name)
        if p.is_absolute() or ".." in p.parts or forbidden(name, transfer, self.state):
            raise self.error("该文件路径不允许访问")
        target = root / p
        resolved = target.resolve()
        if not resolved.is_relative_to(root.resolve()):
            raise self.error("文件超出工作目录")
        rel = resolved.relative_to(root.resolve()).as_posix()
        if forbidden(rel, transfer, self.state):
            raise self.error("链接目标不允许访问")
```

改成：

```python
        p = PurePosixPath(name)
        if (
            p.is_absolute()
            or ".." in p.parts
            or forbidden(name, transfer, self.state, self.delta_mode)
        ):
            raise self.error("该文件路径不允许访问")
        target = root / p
        resolved = target.resolve()
        if not resolved.is_relative_to(root.resolve()):
            raise self.error("文件超出工作目录")
        rel = resolved.relative_to(root.resolve()).as_posix()
        if forbidden(rel, transfer, self.state, self.delta_mode):
            raise self.error("链接目标不允许访问")
```

- [ ] **Step 7: `export` 的增量模式**

`Workspace.export`。不走重新克隆：

把

```python
        git_aware = self.data.get("git") is True
        expand = self.data.get("expand") or []
```

改成：

```python
        git_aware = self.data.get("git") is True and not self.delta_mode
        expand = self.data.get("expand") or []
```

遍历时的排除判断（主遍历不看 `state`：`.coreman-state/` 仍由第 3a 期的 `state_files` 在末尾单独附上）：

把

```python
                rel = path.relative_to(self.root).as_posix()
                if forbidden(rel, transfer=True) or not self.shareable(rel):
                    excluded.append(rel)
```

改成：

```python
                rel = path.relative_to(self.root).as_posix()
                if forbidden(rel, True, False, self.delta_mode) or not self.shareable(rel):
                    excluded.append(rel)
```

链接指向的检查：

把

```python
                        or forbidden(
                            path.resolve().relative_to(self.root).as_posix(), transfer=True
                        )
                        or not self.shareable(path.resolve().relative_to(self.root).as_posix())
```

改成：

```python
                        or forbidden(
                            path.resolve().relative_to(self.root).as_posix(),
                            True,
                            False,
                            self.delta_mode,
                        )
                        or not self.shareable(path.resolve().relative_to(self.root).as_posix())
```

文件项（放宽的缓存上限与 `mtime`；预同步时列出来之后才消失的文件跳过）：

把

```python
                elif path.is_file():
                    size = path.stat().st_size
                    total += size
                    manifest.append(
                        {
                            "path": rel,
                            "size": size,
                            "hash": cached_digest(self.agent.digests, path),
                            "mode": stat.S_IMODE(path.stat().st_mode) & 0o777,
                        }
                    )
                elif name in files:
```

改成：

```python
                elif path.is_file():
                    try:
                        size = path.stat().st_size
                        entry = {
                            "path": rel,
                            "size": size,
                            "hash": cached_digest(
                                self.agent.digests,
                                path,
                                DELTA_DIGEST_LIMIT if self.delta_mode else None,
                            ),
                            "mode": stat.S_IMODE(path.stat().st_mode) & 0o777,
                            # 修改时间只随增量同步的清单带着（给人排查用），判断一律看哈希。
                            **({"mtime": int(path.stat().st_mtime)} if self.delta_mode else {}),
                        }
                    except OSError:
                        # 预同步（增量同步带 tolerant）时员工还在干活：列出来之后才删掉、挪走的
                        # 文件跳过，隔离之后那一遍再看。别的时候照旧报错。
                        if not (self.delta_mode and self.data.get("tolerant") is True):
                            raise
                        continue
                    total += size
                    manifest.append(entry)
                elif name in files:
```

`Workspace.validate_manifest` 里链接目标的检查：

把

```python
                    or not target.is_relative_to(root.resolve())
                    or forbidden(target.relative_to(root.resolve()).as_posix(), transfer=True)
                ):
                    raise self.error("迁移链接越界")
```

改成：

```python
                    or not target.is_relative_to(root.resolve())
                    or forbidden(
                        target.relative_to(root.resolve()).as_posix(), True, False, self.delta_mode
                    )
                ):
                    raise self.error("迁移链接越界")
```

- [ ] **Step 8: 跑测试确认通过，并跑回归**

Run: `uv run pytest tests/unit/test_runtime_delta_export.py tests/unit/test_runtime_workspace.py tests/unit/test_runtime_switch_transfer.py tests/unit/test_runtime_workspace_hostile.py tests/unit/test_runtime_direct_transfer.py tests/unit/test_runtime_state_transfer.py tests/unit/test_runtime_state_mirror.py tests/unit/test_runtime_daemon_errors.py -q`
Expected: 全部 PASS，不需要改任何已有断言。

- [ ] **Step 9: 静态检查**

Run: `uv run ruff check runtime_daemon tests/unit/runtime_delta_helpers.py tests/unit/test_runtime_delta_export.py && uv run ruff format --check runtime_daemon tests/unit/runtime_delta_helpers.py tests/unit/test_runtime_delta_export.py`

- [ ] **Step 10: Commit**

```bash
git add runtime_daemon/workspace.py tests/unit/runtime_delta_helpers.py tests/unit/test_runtime_delta_export.py
# 标题：feat(runtime): 换机清单支持增量模式（按文件比对、带上 worktree）
git commit -F <提交信息文件>
```

---

### Task 2: 节点——目标比对与就地落位（`workspace-delta`），预同步的宽容模式

目标节点一侧。`workspace-delta` 的 `plan` 拿源清单跟本员工目录比：大小、权限、哈希都一样的不传；类型变了的（文件 ↔ 链接 ↔ 目录）先删后落；源上已经没有的删掉。要传的文件由平台走现有的 `workspace-pack` / `workspace-unpack` 送进暂存目录，`apply` 核对后就地落位。

一遍同步分两种，由请求里的 `final` 区分。`final: true` 是隔离之后的最后一遍：严格（任何文件对不上都失败），删、换类型都在这一遍做。不带 `final` 的是预同步（员工还在源节点上干活）：**只增不删**——只落新增的、内容变了的文件，要删的、要先删才落得下的都留给最后一遍；配合宽容模式（`tolerant: true`），打包途中变了的文件不算失败。

目标目录里是员工上次留下的东西，员工写得到它（包括上次换走之后还在跑的进程），所以**目录里的每一步都从工作目录起逐级打开目录描述符（不跟随链接），按描述符比对、删除、落位**，不按路径先查后做：中途被换成链接的目录打不开，这一遍就失败（平台退回整包复制），不会删到、写到目录外面。只动随同步走的东西：排除的名字整棵不看，凭据名的文件只收不删。

会话状态镜像（`.coreman-state/`）只随最后一遍走：预同步不看它、不动它；最后一遍做完，目标上的 `.coreman-state/` 只剩这一遍带来的内容（没带镜像时就是清空）——和整目录替换的结果一样，目标上过期的镜像不会被当成会话的最新状态恢复出去。

**Files:**
- Create: `runtime_daemon/delta.py`
- Modify: `runtime_daemon/workspace.py`（`HashingReader`、`Workspace.info`、`Workspace.pack`、`Workspace.unpack`、新增 `Workspace.delta`、`Workspace.dispatch`）
- Modify: `runtime_daemon/agent.py`（`Agent` 的类属性）
- Create: `tests/unit/test_runtime_workspace_delta.py`

**Interfaces:**
- Consumes（任务 1）：`forbidden(..., delta)`、`Workspace.delta_mode`、`DELTA_DIGEST_LIMIT`、测试助手 `sync` / `snapshot`。
- Produces（节点命令 `workspace-delta`，请求都带 `working_dir`、`bot_id`、`transfer_id`、`delta: true`）：
  - `action: "plan"`，`manifest`: 源清单，`final: bool` → `{"need": [路径], "bytes": 要传的文件字节数, "remove": 要删的项数, "unchanged": 没变的项数}`。`final` 不为真时 `remove` 恒为 0，要先删才落得下的项（类型变了、上面有文件挡着）不在 `need` 里。只算不改目录；结果记在暂存目录的 `transfer.json`（`manifest` 为要传的项，`delta` 为 `{"remove": [路径], "final": bool}`）。清单里有 `.coreman-state/` 的项而 `final` 不为真时报「迁移参数无效」。
  - `action: "apply"`，`final: bool`（必须与 `plan` 时一致；`final` 不为真而暂存目录里记着要删的项时拒绝），可带 `tolerant: true`（只在 `final` 不为真时）、`content` → `{"applied": 落位的文件数, "removed": 删掉的项数, "skipped": 宽容模式下丢掉的文件数}`。`final` 时清掉 `.coreman-memory/*.md`、执行 `Workspace.init()`（写带 `transfer_id` 的标记）；同一个 `transfer_id` 重发直接答成功。
  - `action: "abort"` → `{"removed": true}`，删掉这次的暂存目录。
- Produces: `workspace-pack` 的 `create` 与 `workspace-unpack` 的 `extract` 在 `delta: true` 且 `tolerant: true` 时宽容；不带时行为不变。
- Produces: `workspace-info` 的回答多一项 `partial: bool`——这个目录被一遍还没收尾的增量同步动过（标记里有 `syncing`）。最后一遍做完、或被整包复制替换之后为假。
- Produces: `Agent.delta_sync = True`（类属性；任务 3 让守护进程按配置覆盖）；`runtime_daemon.delta` 的 `SUPPORTED`、`plan(ws)`、`apply(ws)`、`managed(name, state)`、`open_root(ws)`、`open_parent(root, parts, create=False, private=False)`。
- 目标目录里没有本员工的副本（不存在、是链接、没有本员工的标记）时 `plan` / `apply` 报「目标目录里没有本员工的副本，不能增量同步」；助理专用实例、`Agent.delta_sync` 为假、平台缺少按目录描述符操作的接口时报「不支持的工作区操作」。

- [ ] **Step 1: 写失败的测试**

新建 `tests/unit/test_runtime_workspace_delta.py`：

```python
"""增量同步（目标节点一侧）：留着上次的副本，只收有变化的文件，删掉源上已经没有的。"""

import json
import os
import uuid

import pytest

from runtime_daemon import state_mirror
from runtime_daemon.agent import OperationError
from runtime_daemon.workspace import MARKER, Workspace
from tests.unit.runtime_delta_helpers import call, make_agent, snapshot, sync

SID = "11111111-1111-4111-8111-111111111111"
OLD = "22222222-2222-4222-8222-222222222222"


@pytest.fixture
def agent(tmp_path):
    return make_agent(tmp_path)


@pytest.fixture
def pair(agent):
    """源目录 one 和目标目录 two，两边一开始内容相同（two 就是上次留下的基准）。"""
    for name in ("one", "two"):
        call(agent, "init", name)
        folder = agent.root / name
        (folder / "keep.txt").write_text("same\n")
        (folder / "change.txt").write_text("v1\n")
        (folder / "gone.txt").write_text("delete me\n")
        (folder / "docs").mkdir()
        (folder / "docs/a.md").write_text("a\n")
        (folder / "latest").symlink_to("keep.txt")
    assert snapshot(agent.root / "one") == snapshot(agent.root / "two")
    return agent.root / "one", agent.root / "two"


def plan(agent, target="two", source="one", **kw):
    transfer = str(uuid.uuid4())
    export = call(agent, "export", source, delta=True)
    planned = call(
        agent,
        "delta",
        target,
        action="plan",
        transfer_id=transfer,
        manifest=export["manifest"],
        delta=True,
        **kw,
    )
    return transfer, export, planned


def mirror_session(agent, folder, sid, turns):
    """在 folder 这个工作目录里留一份 Claude 会话 sid 的镜像（turns 行对话）。"""
    project = agent.claude_project_dir(str(folder))
    project.mkdir(parents=True, exist_ok=True)
    (project / f"{sid}.jsonl").write_text('{"type":"user"}\n' * turns)
    assert state_mirror.mirror(agent, str(folder), sid) == "mirrored"
    return folder / ".coreman-state" / "claude" / sid


def test_plan_lists_only_changed_and_new_files_and_what_to_remove(agent, pair):
    one, two = pair
    (one / "change.txt").write_text("v2 longer\n")
    (one / "new.txt").write_text("new\n")
    (one / "gone.txt").unlink()
    _, export, planned = plan(agent, final=True)
    assert sorted(planned["need"]) == ["change.txt", "new.txt"]
    assert planned["bytes"] == len("v2 longer\n") + len("new\n")
    assert planned["remove"] == 1
    # 没变的不传：keep.txt、docs/a.md、链接 latest，以及初始化时建的指令文件与 .gitignore 等。
    assert planned["unchanged"] == len(export["manifest"]) - 2
    # 只是算，目标目录一个字节都没动。
    assert (two / "change.txt").read_text() == "v1\n" and (two / "gone.txt").exists()
    assert "syncing" not in json.loads((two / MARKER).read_text())


def test_sync_makes_the_target_equal_to_the_source(agent, pair):
    one, two = pair
    (one / "change.txt").write_text("v2\n")
    (one / "new.txt").write_text("new\n")
    (one / "deep/er").mkdir(parents=True)
    (one / "deep/er/file.txt").write_text("deep\n")
    (one / "gone.txt").unlink()
    (one / "docs/a.md").unlink()
    (one / "docs").rmdir()
    (one / "run.sh").write_text("#!/bin/sh\n")
    (one / "run.sh").chmod(0o755)
    (one / "latest").unlink()
    (one / "latest").symlink_to("change.txt")
    planned, applied = sync(agent, "one", "two")
    assert snapshot(one) == snapshot(two)
    assert (two / "run.sh").stat().st_mode & 0o777 == 0o755
    assert not (two / "docs").exists()  # 删空了的目录一并收掉
    assert applied == {"success": True, "applied": 4, "removed": 2, "skipped": 0}
    assert not list(agent.root.glob(".coreman-transfer-*"))
    # 再来一遍什么都不用传。
    planned, applied = sync(agent, "one", "two")
    assert planned["need"] == [] and planned["remove"] == 0
    assert applied == {"success": True, "applied": 0, "removed": 0, "skipped": 0}


def test_permission_only_change_is_carried(agent, pair):
    one, two = pair
    (one / "keep.txt").chmod(0o755)
    planned, _ = sync(agent, "one", "two")
    assert planned["need"] == ["keep.txt"]
    assert (two / "keep.txt").stat().st_mode & 0o777 == 0o755


def test_type_changes_between_file_directory_and_link(agent, pair):
    one, two = pair
    # 文件 → 目录
    (one / "keep.txt").unlink()
    (one / "keep.txt").mkdir()
    (one / "keep.txt/inner.txt").write_text("inner\n")
    # 目录 → 文件
    (one / "docs/a.md").unlink()
    (one / "docs").rmdir()
    (one / "docs").write_text("now a file\n")
    # 文件 → 链接
    (one / "change.txt").unlink()
    (one / "change.txt").symlink_to("gone.txt")
    # 链接 → 文件
    (one / "latest").unlink()
    (one / "latest").write_text("plain\n")
    sync(agent, "one", "two")
    assert snapshot(one) == snapshot(two)
    assert (two / "keep.txt").is_dir() and (two / "docs").is_file()
    assert (two / "change.txt").is_symlink() and not (two / "latest").is_symlink()


def test_excluded_and_local_secret_files_on_the_target_survive(agent, pair):
    one, two = pair
    (two / "node_modules/pkg").mkdir(parents=True)
    (two / "node_modules/pkg/index.js").write_text("module.exports = 1\n")
    (two / ".env").write_text("TOKEN=target-only\n")
    (two / ".coreman-memory").mkdir(exist_ok=True)
    (two / ".coreman-probe-leftover").write_text("x")
    (two / "stray.txt").write_text("not on the source\n")
    (one / "node_modules").mkdir()
    (one / "node_modules/other.js").write_text("source deps stay on the source\n")
    (one / ".env").write_text("TOKEN=source-only\n")
    planned, _ = sync(agent, "one", "two")
    assert planned["need"] == [] and planned["remove"] == 1
    assert not (two / "stray.txt").exists()
    assert (two / "node_modules/pkg/index.js").exists()
    assert not (two / "node_modules/other.js").exists()
    assert (two / ".env").read_text() == "TOKEN=target-only\n"
    assert (two / ".coreman-probe-leftover").exists()
    assert json.loads((two / MARKER).read_text())["bot_id"] == "b1"


def test_things_that_are_not_files_and_stale_git_locks_on_the_target_are_cleared(agent, pair):
    one, two = pair
    (one / "app/.git").mkdir(parents=True)
    (one / "app/.git/HEAD").write_text("ref: refs/heads/main\n")
    (one / "pipe").write_text("a plain file on the source\n")
    sync(agent, "one", "two")
    # 目标上：同名位置成了管道；.git 里留着崩掉的 Git 进程的锁（源清单从不带锁文件）。
    (two / "pipe").unlink()
    os.mkfifo(two / "pipe")
    os.mkfifo(two / "stray-pipe")
    (two / "app/.git/index.lock").write_text("")
    planned, _ = sync(agent, "one", "two")
    assert planned["need"] == ["pipe"] and planned["remove"] == 3
    assert (two / "pipe").read_text() == "a plain file on the source\n"
    assert not (two / "stray-pipe").exists() and not (two / "app/.git/index.lock").exists()


def test_final_pass_writes_the_marker_clears_old_memory_and_is_idempotent(agent, pair):
    one, two = pair
    (two / ".coreman-memory").mkdir(exist_ok=True)
    (two / ".coreman-memory/stale.md").write_text("old\n")
    (two / ".coreman-memory/notes.txt").write_text("not a memory file\n")
    (one / "new.txt").write_text("new\n")
    transfer, export, _ = plan(agent, final=True)
    need = [e for e in export["manifest"] if e["path"] == "new.txt"]
    packed = call(
        agent, "pack", "one", action="create", transfer_id=transfer, manifest=need, delta=True
    )
    chunk = call(agent, "pack", "one", action="read", transfer_id=transfer, delta=True)
    call(
        agent,
        "unpack",
        "two",
        action="write",
        transfer_id=transfer,
        data=chunk["data"],
        delta=True,
    )
    call(
        agent,
        "unpack",
        "two",
        action="extract",
        transfer_id=transfer,
        size=packed["size"],
        hash=packed["hash"],
        delta=True,
    )
    first = call(
        agent, "delta", "two", action="apply", transfer_id=transfer, final=True, delta=True
    )
    assert first["applied"] == 1
    marker = json.loads((two / MARKER).read_text())
    assert marker["transfer_id"] == transfer and "syncing" not in marker
    assert not (two / ".coreman-memory/stale.md").exists()
    assert (two / ".coreman-memory/notes.txt").exists()
    # 平台没收到回执又发了一次：暂存目录已经没了，照样答成功，不再动任何东西。
    again = call(
        agent, "delta", "two", action="apply", transfer_id=transfer, final=True, delta=True
    )
    assert again == {"success": True, "applied": 0, "removed": 0, "skipped": 0}


def test_apply_must_match_the_pass_that_was_planned(agent, pair):
    one, two = pair
    (one / "new.txt").write_text("new\n")
    transfer, _, _ = plan(agent)
    kw = {"action": "apply", "transfer_id": transfer, "delta": True}
    # 按预同步比对的，不能当最后一遍落位（两种比对删的范围不一样）。
    with pytest.raises(OperationError, match="迁移清单或归属发生变化"):
        call(agent, "delta", "two", final=True, **kw)
    # 最后一遍没有宽容模式。
    transfer, _, _ = plan(agent, final=True)
    with pytest.raises(OperationError, match="迁移参数无效"):
        call(agent, "delta", "two", final=True, tolerant=True, **{**kw, "transfer_id": transfer})
    # 预同步只增不删：暂存目录里记的「要删的」被人加了东西，整遍不做。
    (one / "gone.txt").unlink()
    transfer, _, planned = plan(agent)
    assert planned["remove"] == 0
    stage = Workspace(
        agent, {"working_dir": "two", "bot_id": "b1", "transfer_id": transfer}
    ).stage()
    record = json.loads((stage / "transfer.json").read_text())
    record["delta"]["remove"] = ["gone.txt"]
    (stage / "transfer.json").write_text(json.dumps(record))
    with pytest.raises(OperationError, match="迁移清单或归属发生变化"):
        call(agent, "delta", "two", **{**kw, "transfer_id": transfer})
    assert (two / "gone.txt").exists()


def test_presync_pass_tolerates_files_changing_under_it(agent, pair):
    one, two = pair
    (one / "steady.txt").write_text("steady\n")
    (one / "grows.txt").write_text("v1\n")
    (one / "shrinks.txt").write_text("a long first version\n")
    (one / "vanishes.txt").write_text("soon gone\n")

    def keep_working(export):
        (one / "grows.txt").write_text("v2 is longer than v1\n")
        (one / "shrinks.txt").write_text("x\n")
        (one / "vanishes.txt").unlink()

    _, applied = sync(agent, "one", "two", final=False, tolerant=True, between=keep_working)
    # 没变的那个到了；途中变了的三个不要（目标上还没有它们），不算失败。
    assert applied == {"success": True, "applied": 1, "removed": 0, "skipped": 3}
    assert (two / "steady.txt").read_text() == "steady\n"
    assert not any((two / name).exists() for name in ("grows.txt", "shrinks.txt", "vanishes.txt"))
    # 预同步不写标记的迁移标识（还是上一次的），只记下这个目录正同步到一半。
    assert call(agent, "info", "two")["partial"] is True
    # 第二遍补齐，目录不再是半截的。
    planned, applied = sync(agent, "one", "two")
    assert sorted(planned["need"]) == ["grows.txt", "shrinks.txt"]
    assert snapshot(one) == snapshot(two)
    assert call(agent, "info", "two")["partial"] is False


def test_presync_only_adds_and_updates_and_leaves_deleting_to_the_final_pass(agent, pair):
    """员工还在源节点上干活的那一遍只增不删：要删的、要先删才落得下的，都等最后一遍。"""
    one, two = pair
    (one / "change.txt").write_text("v2\n")
    (one / "new.txt").write_text("new\n")
    (one / "gone.txt").unlink()
    (one / "latest").unlink()
    (one / "latest").symlink_to("change.txt")
    # 类型变了：目录 → 文件，文件 → 目录（它下面的东西被原来的文件挡着）。
    (one / "docs/a.md").unlink()
    (one / "docs").rmdir()
    (one / "docs").write_text("now a file\n")
    (one / "keep.txt").unlink()
    (one / "keep.txt").mkdir()
    (one / "keep.txt/inner.txt").write_text("inner\n")
    planned, applied = sync(agent, "one", "two", final=False, tolerant=True)
    assert sorted(planned["need"]) == ["change.txt", "latest", "new.txt"]
    assert planned["remove"] == 0 and applied["removed"] == 0
    assert (two / "change.txt").read_text() == "v2\n" and (two / "new.txt").exists()
    assert os.readlink(two / "latest") == "change.txt"
    # 没删任何东西，类型变了的两处原样留着。
    assert (two / "gone.txt").exists()
    assert (two / "docs/a.md").read_text() == "a\n" and (two / "keep.txt").read_text() == "same\n"
    # 最后一遍补齐：删、换类型。
    planned, _ = sync(agent, "one", "two")
    assert sorted(planned["need"]) == ["docs", "keep.txt/inner.txt"]
    assert snapshot(one) == snapshot(two)


def test_directory_that_was_never_synced_is_not_partial(agent, pair):
    assert call(agent, "info", "one")["partial"] is False
    assert call(agent, "info", "nowhere")["partial"] is False
    # 一遍预同步什么都不用改（两边本来就一样）：目录没被动过，不算半截。
    _, applied = sync(agent, "one", "two", final=False, tolerant=True)
    assert applied == {"success": True, "applied": 0, "removed": 0, "skipped": 0}
    assert call(agent, "info", "two")["partial"] is False


def test_strict_pass_fails_when_a_source_file_changes_while_packing(agent, pair):
    one, two = pair
    (one / "grows.txt").write_text("v1\n")

    def keep_working(export):
        (one / "grows.txt").write_text("v2 is longer than v1\n")

    with pytest.raises(OperationError, match="源文件在复制时发生变化"):
        sync(agent, "one", "two", between=keep_working)
    assert not (two / "grows.txt").exists()


def test_tolerant_packing_is_only_for_delta_requests(agent):
    """`tolerant` 单独出现（不带 delta）不起作用：整包复制的打包还是严格的。"""
    call(agent, "init", "one")
    one = agent.root / "one"
    (one / "grows.txt").write_text("v1\n")
    export = call(agent, "export", "one")
    (one / "grows.txt").write_text("v2 is longer than v1\n")
    with pytest.raises(OperationError, match="源文件在复制时发生变化"):
        call(
            agent,
            "pack",
            "one",
            action="create",
            transfer_id=str(uuid.uuid4()),
            manifest=export["manifest"],
            tolerant=True,
        )


def test_target_must_already_hold_this_employees_copy(agent):
    call(agent, "init", "one")
    export = call(agent, "export", "one", delta=True)
    kw = {"action": "plan", "transfer_id": str(uuid.uuid4()), "manifest": export["manifest"]}
    # 目录不存在
    with pytest.raises(OperationError, match="没有本员工的副本"):
        call(agent, "delta", "nowhere", delta=True, **kw)
    # 有内容但没有标记（别的系统的目录）
    (agent.root / "foreign").mkdir()
    (agent.root / "foreign/data.txt").write_text("theirs\n")
    with pytest.raises(OperationError, match="没有本员工的副本"):
        call(agent, "delta", "foreign", delta=True, **kw)
    assert (agent.root / "foreign/data.txt").read_text() == "theirs\n"
    # 别的员工的目录：构造 Workspace 时就拒绝
    agent.dispatch({"type": "workspace-init", "working_dir": "other", "bot_id": "b2"})
    with pytest.raises(OperationError, match="属于其他员工"):
        call(agent, "delta", "other", delta=True, **kw)
    # 目录是个链接（哪怕指向本员工的另一个目录）
    (agent.root / "alias").symlink_to(agent.root / "one")
    with pytest.raises(OperationError, match="符号链接|没有本员工的副本"):
        call(agent, "delta", "alias", delta=True, **kw)


def test_apply_refuses_names_outside_what_travels(agent, pair, tmp_path):
    """暂存目录里记的「要删的」被改掉也删不出去：名字逐个过检查，不合格整遍不做。"""
    one, two = pair
    outside = tmp_path / "outside.txt"
    outside.write_text("must survive\n")
    (agent.root / "sibling").mkdir()
    (agent.root / "sibling/file.txt").write_text("another directory\n")
    (two / "node_modules").mkdir()
    (two / "node_modules/x.js").write_text("deps\n")
    (one / "gone.txt").unlink()
    for hostile in (
        "../sibling/file.txt",
        str(outside),
        "node_modules/x.js",
        MARKER,
        ".coreman-memory",
        "docs/.coreman-x/file",
        "docs/../../sibling/file.txt",
        "docs//a.md",
        "",
        7,
    ):
        transfer, _, _ = plan(agent, final=True)
        stage = Workspace(
            agent, {"working_dir": "two", "bot_id": "b1", "transfer_id": transfer}
        ).stage()
        record = json.loads((stage / "transfer.json").read_text())
        record["delta"]["remove"] = ["gone.txt", hostile]
        (stage / "transfer.json").write_text(json.dumps(record))
        with pytest.raises(OperationError, match="文件路径无效|该文件路径不允许访问"):
            call(
                agent, "delta", "two", action="apply", transfer_id=transfer, final=True, delta=True
            )
        # 名字先全部查完才动手：合格的那一项也没被删。
        assert (two / "gone.txt").exists()
    assert outside.read_text() == "must survive\n"
    assert (agent.root / "sibling/file.txt").exists()
    assert (two / "node_modules/x.js").exists() and (two / MARKER).exists()


def test_directory_swapped_for_a_link_after_the_plan_is_never_followed(agent, pair, tmp_path):
    """比对完之后目录被换成指向外面的链接（员工留下的进程干得出来）：不跟过去删，也不往里写。"""
    one, two = pair
    (one / "docs/a.md").unlink()
    (one / "docs/new.md").write_text("new\n")
    transfer, export, planned = plan(agent, final=True)
    assert planned["need"] == ["docs/new.md"] and planned["remove"] == 1
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "a.md").write_text("must survive\n")
    (two / "docs/a.md").unlink()
    (two / "docs").rmdir()
    (two / "docs").symlink_to(outside)
    need = [e for e in export["manifest"] if e["path"] == "docs/new.md"]
    packed = call(
        agent, "pack", "one", action="create", transfer_id=transfer, manifest=need, delta=True
    )
    chunk = call(agent, "pack", "one", action="read", transfer_id=transfer, delta=True)
    kw = {"transfer_id": transfer, "delta": True}
    call(agent, "unpack", "two", action="write", data=chunk["data"], **kw)
    call(agent, "unpack", "two", action="extract", size=packed["size"], hash=packed["hash"], **kw)
    with pytest.raises(OperationError):
        call(agent, "delta", "two", action="apply", final=True, **kw)
    assert (outside / "a.md").read_text() == "must survive\n"
    assert sorted(p.name for p in outside.iterdir()) == ["a.md"]


def test_links_on_the_target_are_listed_but_never_walked(agent, pair, tmp_path):
    one, two = pair
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "theirs.txt").write_text("must survive\n")
    (two / "escape").symlink_to(outside)
    planned, applied = sync(agent, "one", "two")
    # 源上没有这个链接：删掉链接本身，不碰它指向的目录。
    assert planned["remove"] == 1 and applied["removed"] == 1
    assert not (two / "escape").is_symlink()
    assert (outside / "theirs.txt").read_text() == "must survive\n"


def test_plan_rejects_a_manifest_that_reaches_outside(agent, pair):
    kw = {"action": "plan", "transfer_id": str(uuid.uuid4()), "delta": True}
    digest = "0" * 64
    for path in ("../x", "/etc/passwd", "node_modules/a.js", ".coreman-memory/MEMORY.md"):
        with pytest.raises(OperationError, match="该文件路径不允许访问"):
            call(agent, "delta", "two", manifest=[{"path": path, "size": 1, "hash": digest}], **kw)
    with pytest.raises(OperationError, match="迁移链接越界"):
        call(agent, "delta", "two", manifest=[{"path": "a", "link": "/etc/passwd"}], **kw)


def test_plan_gives_up_on_a_directory_that_is_too_deep_or_too_large(agent, pair, monkeypatch):
    from runtime_daemon import delta

    one, two = pair
    monkeypatch.setattr(delta, "MAX_DEPTH", 0)
    with pytest.raises(OperationError, match="层级过深"):
        plan(agent)
    monkeypatch.setattr(delta, "MAX_DEPTH", 100)
    monkeypatch.setattr(delta, "DIRECT_MAX_FILES", 1)
    with pytest.raises(OperationError, match="文件过多"):
        plan(agent)
    assert snapshot(one) == snapshot(two)


def test_strict_pass_rejects_a_received_file_that_does_not_match(agent, pair):
    """最后一遍：收到的文件对不上清单（传坏了、被动过）就整遍不做，目录一个字节都没动。"""
    one, two = pair
    (one / "change.txt").write_text("v2\n")
    (one / "gone.txt").unlink()
    transfer, export, _ = plan(agent, final=True)
    need = [e for e in export["manifest"] if e["path"] == "change.txt"]
    kw = {"transfer_id": transfer, "delta": True}
    packed = call(agent, "pack", "one", action="create", manifest=need, **kw)
    chunk = call(agent, "pack", "one", action="read", **kw)
    call(agent, "unpack", "two", action="write", data=chunk["data"], **kw)
    call(agent, "unpack", "two", action="extract", size=packed["size"], hash=packed["hash"], **kw)
    stage = Workspace(
        agent, {"working_dir": "two", "bot_id": "b1", "transfer_id": transfer}
    ).stage()
    (stage / "files/change.txt").write_text("XX\n")
    with pytest.raises(OperationError, match="迁移文件不完整或校验失败"):
        call(agent, "delta", "two", action="apply", final=True, **kw)
    assert (two / "change.txt").read_text() == "v1\n" and (two / "gone.txt").exists()
    assert call(agent, "info", "two")["partial"] is False


def test_partial_packs_are_only_accepted_into_a_delta_stage(agent):
    """整包复制的暂存目录不认 `tolerant`：包里少一项照旧拒绝。"""
    call(agent, "init", "one")
    one = agent.root / "one"
    (one / "a.txt").write_text("a\n")
    (one / "b.txt").write_text("b\n")
    export = call(agent, "export", "one")
    transfer = str(uuid.uuid4())
    call(agent, "import", "two", transfer_id=transfer, manifest=export["manifest"])
    subset = [e for e in export["manifest"] if e["path"] != "b.txt"]
    packed = call(agent, "pack", "one", action="create", transfer_id=transfer, manifest=subset)
    chunk = call(agent, "pack", "one", action="read", transfer_id=transfer)
    call(agent, "unpack", "two", action="write", transfer_id=transfer, data=chunk["data"])
    with pytest.raises(OperationError, match="迁移压缩包内容与清单不符"):
        call(
            agent,
            "unpack",
            "two",
            action="extract",
            transfer_id=transfer,
            size=packed["size"],
            hash=packed["hash"],
            delta=True,
            tolerant=True,
        )


def test_instance_that_stays_out_refuses_delta(agent, pair, monkeypatch):
    from runtime_daemon import delta

    kw = {"action": "plan", "transfer_id": str(uuid.uuid4()), "manifest": [], "delta": True}
    monkeypatch.setattr(agent, "delta_sync", False, raising=False)
    with pytest.raises(OperationError, match="不支持的工作区操作"):
        call(agent, "delta", "two", **kw)
    monkeypatch.setattr(agent, "delta_sync", True, raising=False)
    monkeypatch.setattr(delta, "SUPPORTED", False)
    with pytest.raises(OperationError, match="不支持的工作区操作"):
        call(agent, "delta", "two", **kw)
    monkeypatch.setattr(delta, "SUPPORTED", True)
    agent.assistant_only = True
    with pytest.raises(OperationError, match="不支持的工作区操作"):
        call(agent, "delta", "two", **kw)


def test_final_pass_leaves_only_the_mirror_that_travelled(agent, pair):
    one, two = pair
    # 目标上次留下的：同一个会话的旧镜像（还带着没落好的标记）、一个源上已经没有镜像的会话。
    stale = mirror_session(agent, two, SID, turns=2)
    (stale / "turn.open").write_text("another-instance")
    gone = mirror_session(agent, two, OLD, turns=5)
    fresh = mirror_session(agent, one, SID, turns=9)
    planned, _ = sync(agent, "one", "two", state_mirror=True)
    assert f".coreman-state/claude/{SID}/manifest.json" in planned["need"]
    assert not gone.exists() and not (stale / "turn.open").exists()
    copied = two / ".coreman-state/claude" / SID
    assert (copied / "manifest.json").read_bytes() == (fresh / "manifest.json").read_bytes()
    log = f"files/project/{SID}.jsonl"
    assert (copied / log).read_text() == '{"type":"user"}\n' * 9
    # 镜像目录只给本用户。
    for folder in (two / ".coreman-state", copied, copied / "files/project"):
        assert folder.stat().st_mode & 0o777 == 0o700
    # 目标节点认这份镜像：下一轮开始前能从它恢复。
    assert SID in state_mirror.status(agent, str(two), [SID])["available"]


def test_presync_never_touches_the_mirror_and_the_final_pass_never_keeps_a_stale_one(agent, pair):
    one, two = pair
    stale = mirror_session(agent, two, OLD, turns=5)
    mirror_session(agent, one, SID, turns=9)
    (one / "new.txt").write_text("new\n")
    # 预同步：镜像不在这一遍里，目标那份原样留着。
    sync(agent, "one", "two", final=False, tolerant=True)
    assert (stale / "manifest.json").exists()
    assert not (two / ".coreman-state/claude" / SID).exists()
    # 预同步的清单里夹带镜像：拒绝。
    export = call(agent, "export", "one", delta=True, state_mirror=True)
    with pytest.raises(OperationError, match="迁移参数无效"):
        call(
            agent,
            "delta",
            "two",
            action="plan",
            transfer_id=str(uuid.uuid4()),
            manifest=export["manifest"],
            delta=True,
            state_mirror=True,
        )
    # 最后一遍没带镜像（开关关着、源带不下）：目标上过期的也不留，和整目录替换一样。
    sync(agent, "one", "two")
    assert not (two / ".coreman-state").exists()
```

- [ ] **Step 2: 跑测试确认失败**

Run: `uv run pytest tests/unit/test_runtime_workspace_delta.py -q`
Expected: 22 failed, 2 passed。这时就 PASS 的两条钉住的是整包复制仍然严格，改完之后必须仍然 PASS：`test_tolerant_packing_is_only_for_delta_requests`、`test_partial_packs_are_only_accepted_into_a_delta_stage`。其余的在测试体里第一次调 `workspace-delta` 时失败：`OperationError: 不支持的工作区操作`（节点还不认识这个命令；要求匹配别的提示的三条是 `Regex pattern did not match`）；两条要替换 `runtime_daemon.delta` 里常量的是 `ImportError: cannot import name 'delta' from 'runtime_daemon'`；`test_directory_that_was_never_synced_is_not_partial` 是 `KeyError: 'partial'`。

- [ ] **Step 3: 目标节点的比对与落位**

新建 `runtime_daemon/delta.py`：

```python
"""增量同步（目标节点一侧）：换运行时只收有变化的文件。

员工换走之后，原来那台节点上的工作目录原样留着；再换回来时它就是基准。平台把源节点的清单
（workspace-export 带 delta=True）交给目标节点：

- plan：跟本目录比，算出要传的（新增、内容或权限变了的）和要删的（源上已经没有的），记在暂存
  目录里。要传的文件由平台走现有的整包通道（workspace-pack / workspace-unpack）送进暂存目录。
- apply：核对收到的文件，先删后落，就地更新本目录。final=True 是隔离之后的那一遍：照常写标记、
  整理指令文件与技能链接。

final 不为真的是预同步（员工还在源节点上干活）：只增不删——只落新增的、内容变了的文件，
要删的、要先删才落得下的（类型变了、上面有东西挡着）都留给最后一遍。

只动随同步走的东西：依赖目录、凭据目录、`.coreman-` 开头的平台文件（开发模式的 worktree 放行）
整棵不看，凭据名的文件（.env 等）只收不删。会话状态镜像（.coreman-state/）只随最后一遍走：
最后一遍做完，这里的镜像目录只剩这一遍带来的内容。

目录里是员工上次留下的东西，员工写得到它（包括上次换走之后还在跑的进程）：比对、删除、落位
都从工作目录起逐级打开目录描述符（不跟随链接），按描述符操作，不按路径先查后做。没有这套接口的
平台上不做增量同步。收尾的两步（Workspace.init、修 worktree 路径）沿用整包复制与初始化的代码。
"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import shutil
import stat
from pathlib import PurePosixPath

from .workspace import (
    CHUNK,
    DELTA_DIGEST_LIMIT,
    DIRECT_MAX_FILES,
    MARKER,
    MARKER_LIMIT,
    MEMORY_DIR,
    STATE_DIR,
    digest,
    forbidden,
    marker_data,
    parse_object,
    secret_name,
    sweep_stages,
)

# 逐级打开目录、按目录描述符操作所需的接口；没有（如 Windows）时不做增量同步，不退回按路径操作。
SUPPORTED = (
    hasattr(os, "O_NOFOLLOW")
    and hasattr(os, "O_DIRECTORY")
    and {os.open, os.mkdir, os.unlink, os.rmdir, os.rename, os.stat, os.symlink, os.readlink}
    <= os.supports_dir_fd
    and os.scandir in os.supports_fd
)
CLOEXEC = getattr(os, "O_CLOEXEC", 0)
NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
DIR_FLAGS = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | NOFOLLOW | CLOEXEC
# 不在 FIFO、设备上等待：O_NONBLOCK 打开，再用 fstat 只认普通文件。
READ_FLAGS = os.O_RDONLY | NOFOLLOW | getattr(os, "O_NONBLOCK", 0) | CLOEXEC
MAX_DEPTH = 100
NO_BASELINE = "目标目录里没有本员工的副本，不能增量同步"


def guard(ws):
    """助理专用实例不做（目录里的东西守护进程不碰），退出增量同步的节点、缺接口的平台也不做。"""
    if ws.assistant_only or not SUPPORTED or getattr(ws.agent, "delta_sync", True) is not True:
        raise ws.error("不支持的工作区操作")


def git_lock(parts):
    """.git 里的锁文件：正在运行或崩掉的 Git 进程留下的，源节点的清单从不带它。"""
    return ".git" in parts[:-1] and parts[-1].endswith(".lock")


def managed(name, state):
    """这个相对路径归增量同步管（会被比对，可能被删、被换）。state 为真时含顶层的镜像目录。

    目标这边 .git 里留着的锁文件也归这里管：源清单里没有它，所以只会被删掉。
    """
    parts = PurePosixPath(name).parts
    if git_lock(parts):
        return not forbidden("/".join(parts[:-1]), True, state, True)
    return not forbidden(name, True, state, True)


def member(ws, name, state):
    """就地删、落一项用的路径，拆成逐级的名字。不许越界、不许碰不归这里管的名字；不看凭据名——
    带不带由源节点按 Git 跟踪情况定。只查名字本身，链接由逐级打开时拒绝。"""
    if not isinstance(name, str) or not name or "\x00" in name:
        raise ws.error("文件路径无效")
    parts = name.split("/")
    if any(part in ("", ".", "..") for part in parts) or not managed(name, state):
        raise ws.error("该文件路径不允许访问")
    return parts


def read_at(parent, name, limit):
    """parent 下的一个小文件（不跟随链接、只认普通文件、不超过 limit）；读不了返回 None。"""
    try:
        fd = os.open(name, READ_FLAGS, dir_fd=parent)
    except OSError:
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            return None
        chunks, total = [], 0
        while total <= limit:
            chunk = os.read(fd, min(65536, limit + 1 - total))
            if not chunk:
                return b"".join(chunks)
            chunks.append(chunk)
            total += len(chunk)
        return None
    except OSError:
        return None
    finally:
        os.close(fd)


def open_root(ws):
    """本员工的工作目录（描述符）：必须是真实目录、里面有本员工的标记。此后目录里的每一步都从它
    逐级打开。"""
    try:
        root = os.open(ws.root, DIR_FLAGS)
    except OSError:
        raise ws.error(NO_BASELINE) from None
    if parse_object(read_at(root, MARKER, MARKER_LIMIT)).get("bot_id") != ws.bot:
        os.close(root)
        raise ws.error(NO_BASELINE)
    return root


def open_parent(root, parts, *, create=False, private=False):
    """从 root 起逐级打开 parts[:-1]（不跟随链接），返回最后一级的描述符。create 时缺的目录建出来；
    private（镜像目录）时建成 0700，已有的也收紧。哪一级是链接或不是目录都抛 OSError。"""
    fd = os.dup(root)
    try:
        for part in parts[:-1]:
            try:
                child = os.open(part, DIR_FLAGS, dir_fd=fd)
            except FileNotFoundError:
                if not create:
                    raise
                os.mkdir(part, 0o700 if private else 0o777, dir_fd=fd)
                child = os.open(part, DIR_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = child
            if private:
                os.fchmod(fd, 0o700)
    except BaseException:
        os.close(fd)
        raise
    return fd


def hash_at(ws, parent, name, rel):
    """parent 下一个普通文件的哈希，按 inode、大小与修改时间缓存（与导出清单共用一份缓存）。
    打不开、不是普通文件返回 None。"""
    try:
        fd = os.open(name, READ_FLAGS, dir_fd=parent)
    except OSError:
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            return None
        cache = ws.agent.digests
        key = (str(ws.root / rel), info.st_ino, info.st_size, info.st_mtime_ns)
        if key not in cache:
            if len(cache) > DELTA_DIGEST_LIMIT:
                cache.clear()
            h = hashlib.sha256()
            while chunk := os.read(fd, CHUNK):
                h.update(chunk)
            cache[key] = h.hexdigest()
        return cache[key]
    except OSError:
        return None
    finally:
        os.close(fd)


def names_in(fd):
    with os.scandir(fd) as entries:
        return [entry.name for entry in entries]


def tree(ws, root, wanted, state):
    """本目录里归增量同步管的东西：{相对路径: ("file", 大小, 权限, 哈希或 None) | ("link", 指向) |
    ("other",)}，以及其中的目录（相对路径的集合）。

    不归这里管的名字整棵不进来，也就永远不会被删。哈希只给清单里有、大小与权限又都对得上的文件算。
    管道、设备之类记成 other：源上没有就删，挡了路也删。
    """
    found, folders = {}, set()

    def visit(fd, prefix, depth):
        if depth > MAX_DEPTH:
            raise ws.error("目标目录层级过深，不能增量同步")
        for name in names_in(fd):
            rel = prefix + name
            if not managed(rel, state):
                continue
            try:
                info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            except FileNotFoundError:
                continue
            if stat.S_ISDIR(info.st_mode):
                try:
                    child = os.open(name, DIR_FLAGS, dir_fd=fd)
                except OSError:
                    # 刚才还是目录、现在打不开（被换掉了）：不往里走，当成挡路的东西。
                    found[rel] = ("other",)
                    continue
                folders.add(rel)
                try:
                    visit(child, rel + "/", depth + 1)
                finally:
                    os.close(child)
            elif stat.S_ISLNK(info.st_mode):
                found[rel] = ("link", os.readlink(name, dir_fd=fd))
            elif stat.S_ISREG(info.st_mode):
                mode = stat.S_IMODE(info.st_mode) & 0o777
                entry = wanted.get(rel)
                same = (
                    entry is not None
                    and "link" not in entry
                    and entry["size"] == info.st_size
                    and int(entry.get("mode", 0o644)) & 0o777 == mode
                )
                found[rel] = (
                    "file",
                    info.st_size,
                    mode,
                    hash_at(ws, fd, name, rel) if same else None,
                )
            else:
                found[rel] = ("other",)
            if len(found) > 2 * DIRECT_MAX_FILES:
                raise ws.error("目标目录里的文件过多，不能增量同步")

    visit(root, "", 0)
    return found, folders


def plan(ws):
    guard(ws)
    final = ws.data.get("final") is True
    manifest = ws.data.get("manifest")
    stage = ws.stage()
    files, meta = stage / "files", stage / "transfer.json"
    ws.validate_manifest(manifest, files)
    wanted = {entry["path"]: entry for entry in manifest}
    if not final and any(PurePosixPath(name).parts[:1] == (STATE_DIR,) for name in wanted):
        # 会话状态镜像只随最后一遍走（那时没有哪一轮还能改它）。
        raise ws.error("迁移参数无效")
    parents = {str(p) for name in wanted for p in PurePosixPath(name).parents if str(p) != "."}
    root = open_root(ws)
    try:
        have, folders = tree(ws, root, wanted, final)
    finally:
        os.close(root)
    need, remove, unchanged, size = [], [], 0, 0
    # 这里是文件、链接或管道，源上却是目录：挡着它下面的东西。
    blocking = {name for name in have if name in parents}
    for entry in manifest:
        name = entry["path"]
        current = have.get(name)
        if "link" in entry:
            kind = "link"
            if current == ("link", entry["link"]):
                unchanged += 1
                continue
        else:
            kind = "file"
            if current is not None and current[0] == "file" and current[3] == entry["hash"]:
                unchanged += 1
                continue
        if (current is not None and current[0] != kind) or name in folders:
            # 类型变了（文件 ↔ 链接，或这里原来是个目录、管道）：先删旧的，再落新的。
            # 预同步只增不删，这一项留给最后一遍。
            if not final:
                continue
            remove.append(name)
        elif not final and any(str(p) in blocking for p in PurePosixPath(name).parents):
            # 上面有东西挡着，要先删它才落得下去：也留给最后一遍。
            continue
        if kind == "file":
            size += entry["size"]
        need.append(entry)
    for name in have if final else ():
        if name in wanted:
            continue
        # 源上要的是目录、这里却是个文件或链接：挡路，必须删。其余源上没有的也删，只有凭据名的
        # 文件留着（它们本来就不随同步走，是这台节点自己的）；镜像目录里的不论叫什么都删。
        if (
            name in parents
            or PurePosixPath(name).parts[:1] == (STATE_DIR,)
            or not secret_name(name)
        ):
            remove.append(name)
    if not stage.exists():
        sweep_stages(ws.root.parent)
    # 同一个迁移标识重来一遍：上一次的半截不要。
    shutil.rmtree(stage, ignore_errors=True)
    stage.mkdir(mode=0o700, parents=True)
    files.mkdir()
    meta.write_text(
        json.dumps(
            {
                "bot_id": ws.bot,
                "target": str(ws.root),
                "manifest": need,
                "direct": ws.direct_limits(),
                "delta": {"remove": remove, "final": final},
            }
        )
    )
    return {
        "need": [entry["path"] for entry in need],
        "bytes": size,
        "remove": len(remove),
        "unchanged": unchanged,
    }


def remove_entry(parent, name, depth=0):
    """删掉 parent 下的一项：文件、链接、管道删它本身，目录沿着描述符往下删干净（不跟随链接）。
    不在了返回 False。"""
    try:
        info = os.stat(name, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        return False
    if not stat.S_ISDIR(info.st_mode):
        os.unlink(name, dir_fd=parent)
        return True
    if depth > MAX_DEPTH:
        raise OSError(errno.ELOOP, "directory too deep")
    fd = os.open(name, DIR_FLAGS, dir_fd=parent)
    try:
        for child in names_in(fd):
            remove_entry(fd, child, depth + 1)
    finally:
        os.close(fd)
    os.rmdir(name, dir_fd=parent)
    return True


def discard(root, parts):
    """删掉本目录里的一项（文件、链接，或挡路的整个目录）。不在了、或它上面哪一级已经不是目录
    （那一级自己会被删掉），都算没有东西可删。返回是否删了东西。"""
    try:
        parent = open_parent(root, parts)
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            return False
        raise
    try:
        return remove_entry(parent, parts[-1])
    finally:
        os.close(parent)


def prune(root, names):
    """删完文件之后，把因此变空的目录也收掉（清单不记空目录）；非空的不动。"""
    seen = {
        str(parent)
        for name in names
        for parent in PurePosixPath(name).parents
        if str(parent) != "."
    }
    for rel in sorted(seen, key=lambda item: -item.count("/")):
        parts = rel.split("/")
        try:
            parent = open_parent(root, parts)
        except OSError:
            continue
        try:
            os.rmdir(parts[-1], dir_fd=parent)
        except OSError:
            pass
        finally:
            os.close(parent)


def mark_syncing(ws, root):
    """动手之前在标记里记下「正同步到一半」（workspace-info 报成 partial）。最后一遍的
    Workspace.init 重写标记时去掉；整包复制把目录整个换掉，也就没有了。"""
    raw = read_at(root, MARKER, MARKER_LIMIT)
    data = {**parse_object(raw), "syncing": ws.data.get("transfer_id")}
    # 标记可能与别的实例用户共用（见 workspace.replace_file），权限照原来的。
    mode = stat.S_IMODE(os.stat(MARKER, dir_fd=root, follow_symlinks=False).st_mode)
    temporary = f".coreman-tmp-{os.urandom(8).hex()}"
    fd = os.open(
        temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | NOFOLLOW | CLOEXEC, 0o666, dir_fd=root
    )
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(json.dumps(data).encode())
            os.fchmod(f.fileno(), mode)
        os.replace(temporary, MARKER, src_dir_fd=root, dst_dir_fd=root)
    except BaseException:
        try:
            os.unlink(temporary, dir_fd=root)
        except OSError:
            pass
        raise


def clear_memory(root):
    """记忆以平台上的快照为准（随后由 deploy-memory 部署）：这里留着的旧记忆先清掉，与整目录
    替换的结果一致。"""
    try:
        fd = os.open(MEMORY_DIR, DIR_FLAGS, dir_fd=root)
    except OSError:
        return
    try:
        for name in names_in(fd):
            if not name.endswith(".md"):
                continue
            try:
                if stat.S_ISREG(os.stat(name, dir_fd=fd, follow_symlinks=False).st_mode):
                    os.unlink(name, dir_fd=fd)
            except OSError:
                continue
    finally:
        os.close(fd)


def apply(ws):
    final = ws.data.get("final") is True
    tolerant = ws.data.get("tolerant") is True
    transfer = ws.data.get("transfer_id")
    if final and transfer and ws.owned() and marker_data(ws.root).get("transfer_id") == transfer:
        # 平台重发：上一次已经做完了（标记最后写）。
        return {"applied": 0, "removed": 0, "skipped": 0}
    guard(ws)
    if final and tolerant:
        raise ws.error("迁移参数无效")
    stage = ws.stage()
    files, meta = stage / "files", stage / "transfer.json"
    if not meta.is_file():
        raise ws.error("迁移清单尚未建立")
    record = json.loads(meta.read_text())
    plan_record = record.get("delta")
    if (
        record["bot_id"] != ws.bot
        or record["target"] != str(ws.root)
        or not isinstance(plan_record, dict)
        or not isinstance(plan_record.get("remove"), list)
        or plan_record.get("final") is not final
        # 预同步只增不删：记着要删东西的不是预同步比对出来的。
        or (plan_record["remove"] and not final)
    ):
        raise ws.error("迁移清单或归属发生变化")
    entries = record["manifest"]
    ws.validate_manifest(entries, files, direct=record.get("direct") is True)
    # 名字先全部查完再动手：有一个不合格，整遍不做。
    doomed = [member(ws, name, final) for name in plan_record["remove"]]
    placed = {entry["path"]: member(ws, entry["path"], final) for entry in entries}
    ready, skipped = [], 0
    for entry in entries:
        if "link" in entry:
            continue
        # 暂存目录在工作目录之外，是守护进程自己建的：照整包复制的做法按路径核对。
        staged = ws.path(entry["path"], files, transfer=True)
        if (
            not staged.is_file()
            or staged.is_symlink()
            or staged.stat().st_size != entry["size"]
            or digest(staged) != entry["hash"]
        ):
            if tolerant:
                # 预同步：源文件在打包途中变了或没了，这一份不要，留着旧的等第二遍。
                skipped += 1
                continue
            raise ws.error("迁移文件不完整或校验失败")
        staged.chmod(int(entry.get("mode", 0o644)) & 0o777)
        ready.append((entry, staged))
    links = [entry for entry in entries if "link" in entry]
    root = open_root(ws)
    try:
        if doomed or ready or links:
            mark_syncing(ws, root)
        removed = sum(1 for parts in doomed if discard(root, parts))
        for entry, staged in ready:
            parts = placed[entry["path"]]
            private = parts[0] == STATE_DIR
            parent = open_parent(root, parts, create=True, private=private)
            try:
                os.replace(staged, parts[-1], dst_dir_fd=parent)
            finally:
                os.close(parent)
        for entry in links:
            parts = placed[entry["path"]]
            parent = open_parent(root, parts, create=True)
            try:
                try:
                    if os.readlink(parts[-1], dir_fd=parent) == entry["link"]:
                        continue
                    # 换掉一个指向别处的链接。
                    os.unlink(parts[-1], dir_fd=parent)
                except FileNotFoundError:
                    pass
                except OSError:
                    # 这里不是链接（比对之后被换成了别的）：最后一遍删掉它，预同步不删、跳过。
                    if not final:
                        skipped += 1
                        continue
                    remove_entry(parent, parts[-1])
                os.symlink(entry["link"], parts[-1], dir_fd=parent)
            finally:
                os.close(parent)
        prune(root, plan_record["remove"])
        if final:
            clear_memory(root)
    finally:
        os.close(root)
    if final:
        ws.init()
    shutil.rmtree(stage, ignore_errors=True)
    return {"applied": len(ready), "removed": removed, "skipped": skipped}
```

这个文件里每一处的理由：

- `open_root` 之后，目录里的东西只经 `open_parent`（逐级 `O_NOFOLLOW | O_DIRECTORY`）到达：某一级被换成了链接就打不开。删除时那算「没有东西可删」（那一级自己若该删，会作为单独的一项删掉链接本身）；落位时算失败，整遍抛错，平台退回整包复制。
- `plan` 一个字节都不改目录；要删什么记在暂存目录的 `transfer.json` 里。暂存目录在工作目录之外（`<项目主目录>/.coreman-transfer-<哈希>`，0700），与整包复制用的是同一个位置，这一份仍按路径读写。`apply` 不信任它记的名字：`member` 把「要删的」「要落的」逐个查一遍（不越界、归增量同步管），全部合格才开始动。
- 预同步只增不删有两道：`plan` 在 `final` 不为真时不往「要删的」里记任何东西，`apply` 在 `final` 不为真时见到记录里有要删的项就整遍不做（记录在暂存目录里，可能被改过）。理由见计划开头的 ruling 6：那一遍员工没有被隔离。
- `tree` 的第四个参数、`member` 的第三个参数都是 `final`：只有最后一遍把顶层的 `.coreman-state/` 算进来。最后一遍不带镜像时清单里没有它的项，目标那份就整个算「源上已经没有」被删掉。
- `mark_syncing` 在第一处改动之前写（这一遍没有任何东西要删、要落时不写）：这一遍中途失败、或预同步做完之后切换被取消，目录就是半新半旧的，`workspace-info` 据此报 `partial`（任务 4 让「使用已有目录」拒绝这样的目录）。
- 哈希缓存的键与导出清单用的 `cached_digest` 同形（路径、inode、大小、修改时间），两遍之间目标这边没动过的文件不用重算。

- [ ] **Step 4: `Agent` 上的开关**

`runtime_daemon/agent.py`：

把

```python
class Agent:
    # 是否跑遍历所有工作目录的定时任务；助理专用实例关掉（见 daemon.RuntimeAgent）。
    workspace_jobs = True

```

改成：

```python
class Agent:
    # 是否跑遍历所有工作目录的定时任务；助理专用实例关掉（见 daemon.RuntimeAgent）。
    workspace_jobs = True
    # 是否接受增量同步（workspace-delta）；守护进程按 config.json 与实例类型定（见
    # daemon.RuntimeAgent）。
    delta_sync = True

```

- [ ] **Step 5: 打包时边读边补零（宽容模式）**

`runtime_daemon/workspace.py` 的 `HashingReader`：

把

```python
    def __init__(self, f):
        self.f, self.hash = f, hashlib.sha256()

    def read(self, size=-1):
        data = self.f.read(size)
        self.hash.update(data)
        return data
```

改成：

```python
    def __init__(self, f, pad=False):
        self.f, self.hash, self.pad = f, hashlib.sha256(), pad

    def read(self, size=-1):
        data = self.f.read(size)
        if self.pad and 0 <= len(data) < size:
            # 宽容模式（增量同步的预同步）：文件在打包途中变短了就补零凑够长度，包不坏；
            # 哈希对不上，目标节点会丢掉这一份、留着旧的，等第二遍再补。
            data += bytes(size - len(data))
        self.hash.update(data)
        return data
```

- [ ] **Step 6: `pack` 的宽容模式**

`Workspace.pack` 的 `create` 分支（`source_file` 是第 3a 期加的：镜像里的文件经目录描述符打开；预同步不带镜像，走的是它末尾按路径打开的那一行）：

把

```python
        stage.mkdir(mode=0o700, parents=True, exist_ok=True)
        count = 0
        with tarfile.open(pack, "w:gz", compresslevel=PACK_LEVEL, format=tarfile.PAX_FORMAT) as tar:
            for entry in manifest:
                if "link" in entry:
                    continue
                info = tarfile.TarInfo(entry["path"])
                info.size, info.mode = entry["size"], 0o600
                with self.source_file(entry["path"]) as f:
                    reader = HashingReader(f)
                    try:
                        tar.addfile(info, reader)
                    except OSError as exc:  # 文件变短了：tarfile 读不够 size 个字节
                        raise self.error("源文件在复制时发生变化，请重试") from exc
                if reader.hash.hexdigest() != entry["hash"]:
                    raise self.error("源文件在复制时发生变化，请重试")
                count += 1
```

改成：

```python
        stage.mkdir(mode=0o700, parents=True, exist_ok=True)
        count = 0
        # 宽容模式只用于增量同步的预同步：员工还在干活，打包途中改掉、删掉的文件跳过不算失败，
        # 第二遍（隔离之后，不带这个参数）再补。
        tolerant = self.delta_mode and self.data.get("tolerant") is True
        with tarfile.open(pack, "w:gz", compresslevel=PACK_LEVEL, format=tarfile.PAX_FORMAT) as tar:
            for entry in manifest:
                if "link" in entry:
                    continue
                info = tarfile.TarInfo(entry["path"])
                info.size, info.mode = entry["size"], 0o600
                try:
                    source = self.source_file(entry["path"])
                except (OSError, self.error):
                    if tolerant:
                        continue
                    raise
                with source as f:
                    reader = HashingReader(f, pad=tolerant)
                    try:
                        tar.addfile(info, reader)
                    except OSError as exc:  # 文件变短了：tarfile 读不够 size 个字节
                        raise self.error("源文件在复制时发生变化，请重试") from exc
                if reader.hash.hexdigest() != entry["hash"] and not tolerant:
                    raise self.error("源文件在复制时发生变化，请重试")
                count += 1
```

- [ ] **Step 7: `unpack` 的宽容模式，以及 `delta` 入口**

`Workspace.unpack` 的结尾与紧接着的 `install`（在两者之间加 `delta`）：

把

```python
                done.add(member.name)
        if len(done) != len(wanted):
            raise mismatch
        pack.unlink()
        return {"extracted": len(done)}

    def install(self, files, replace=False):
```

改成：

```python
                done.add(member.name)
        # 增量同步的预同步（宽容模式）：源节点跳过了打包途中删掉的文件，包里可以少几项。
        partial = "delta" in record and self.data.get("tolerant") is True
        if len(done) != len(wanted) and not partial:
            raise mismatch
        pack.unlink()
        return {"extracted": len(done)}

    def delta(self):
        """增量同步（目标节点）：plan 拿源清单跟本目录比出要传、要删的；apply 把收到的落到位；
        abort 丢掉没做完的那一遍留下的暂存目录。"""
        from . import delta

        action = self.data.get("action")
        if action == "plan":
            return delta.plan(self)
        if action == "apply":
            return delta.apply(self)
        if action == "abort":
            # 这一遍没做完：暂存目录不要了。目录名由本目录、员工与迁移标识算出，删不到别人的。
            shutil.rmtree(self.stage(), ignore_errors=True)
            return {"removed": True}
        raise self.error("迁移参数无效")

    def install(self, files, replace=False):
```

- [ ] **Step 8: `workspace-info` 报告半截的目录；`dispatch` 认 `workspace-delta`**

`Workspace.info`：

把

```python
            # 可以接管。
            "marked": marker.exists() or marker.is_symlink(),
            "workspace_protocol": 1,
        }
```

改成：

```python
            # 可以接管。
            "marked": marker.exists() or marker.is_symlink(),
            # 被一遍还没收尾的增量同步动过（见 delta.mark_syncing）：内容半新半旧，不能直接拿来用。
            "partial": self.owned() and bool(marker_data(self.root).get("syncing")),
            "workspace_protocol": 1,
        }
```

`Workspace.dispatch` 的白名单：

把

```python
            "git_diff",
            "probe",
            "remove",
        }:
            raise self.error("不支持的工作区操作")
```

改成：

```python
            "git_diff",
            "probe",
            "remove",
            "delta",
        }:
            raise self.error("不支持的工作区操作")
```

- [ ] **Step 9: 跑测试确认通过，并跑回归**

Run: `uv run pytest tests/unit/test_runtime_workspace_delta.py tests/unit/test_runtime_delta_export.py tests/unit/test_runtime_workspace.py tests/unit/test_runtime_switch_transfer.py tests/unit/test_runtime_workspace_hostile.py tests/unit/test_runtime_direct_transfer.py tests/unit/test_runtime_state_transfer.py tests/unit/test_runtime_state_mirror.py tests/unit/test_runtime_daemon_errors.py tests/unit/test_runtime_daemon_assistant.py -q`
Expected: 全部 PASS，不需要改任何已有断言（不带 `tolerant` 的打包、解包和以前一样）。

- [ ] **Step 10: 静态检查**

Run: `uv run ruff check runtime_daemon tests/unit/test_runtime_workspace_delta.py && uv run ruff format --check runtime_daemon tests/unit/test_runtime_workspace_delta.py`

- [ ] **Step 11: Commit**

```bash
git add runtime_daemon/delta.py runtime_daemon/workspace.py runtime_daemon/agent.py tests/unit/test_runtime_workspace_delta.py
# 标题：feat(runtime): 目标节点按源清单比对并就地落位（workspace-delta），预同步时容忍途中变化的文件
git commit -F <提交信息文件>
```

---

### Task 3: 节点——修好 worktree 的路径、查技能文件在不在，并声明能力

节点一侧收尾的三件事。一是 `git worktree` 两头记的都是绝对路径：最后一遍落位之后，让主仓库 `git worktree repair` 改成目标这边的路径（开发模式的 `.coreman-worktrees/<会话>` 和员工自己建的都算），沿用整包复制已有的 `Workspace.repair_worktrees`。二是新命令 `workspace-skills`：平台问「这些技能的文件在不在这个目录里」，在的就不用重装（任务 5 用）。三是节点到这里才接得住完整的一遍同步，声明能力：`ping` 的 `workspace_delta`、心跳的 `workspace_delta_v1`，`config.json` 里可以单独关掉一台。

**Files:**
- Modify: `runtime_daemon/delta.py`（模块说明、import、常量、`plan`、`apply`、新增 `worktree_records` 与 `skills`）
- Modify: `runtime_daemon/workspace.py`（新增 `Workspace.skills`、`Workspace.dispatch`）
- Modify: `runtime_daemon/agent.py`（`ping` 的返回值）
- Modify: `runtime_daemon/daemon.py`（`RuntimeAgent.delta_sync`、`Daemon.delta_sync`、`Daemon.discover`）
- Create: `tests/unit/test_runtime_delta_worktrees.py`
- Test: `tests/unit/test_runtime_daemon_health.py`（追加）

**Interfaces:**
- Consumes（任务 2）：`runtime_daemon.delta` 的 `plan`、`apply`、`member`、`open_root`、`open_parent`、`read_at`、`guard`、`SUPPORTED`；`Agent.delta_sync`。已有的 `Workspace.repair_worktrees(manifest)`（按清单里的 `.git` 文件与 `<主仓库>/.git/worktrees/<名字>/gitdir` 找出工作树，经只读、不带凭证、关掉钩子的 Git 封装执行 `git worktree repair`，修不了不报错）。
- Produces: `plan` 在 `transfer.json` 的 `delta` 里多记一项 `worktrees`（源清单里与 worktree 有关的路径）；`apply` 在 `final` 时据此修路径。
- Produces（节点命令 `workspace-skills`）：请求 `working_dir`、`bot_id`、`skills: [{"id": str, "name": str, "kind": "git" | "mcp", "server"?: str}]`（最多 500 项）→ `{"present": [id]}`。Git 型看 `.agents/skills/<name>/SKILL.md` 是不是普通文件（逐级打开，路径上有链接算不在）；MCP 型看 `.mcp.json` 的 `mcpServers` 里有没有 `server`（没给就用 `name`）。格式不对报「技能列表无效」；目录不是本员工的，一个都不报。
- Produces: `ping` 多一项 `"workspace_delta": 1 | 0`；`Daemon.delta_sync() -> bool`；`RuntimeAgent.delta_sync`（属性，读 `Daemon.delta_sync()`）；心跳能力 `workspace_delta_v1`；节点配置键 `workspace_delta`（`false` 时不参与）。四种后端（`claude`、`codex`、`opencode`、`antigravity`）都声明；助理专用实例、缺少按目录描述符操作接口的平台不声明。

- [ ] **Step 1: 写失败的测试（worktree 与技能）**

新建 `tests/unit/test_runtime_delta_worktrees.py`：

```python
"""增量同步之后：git worktree 记的绝对路径改成目标这边的；查技能文件在不在目标目录里。"""

import json

import pytest

from runtime_daemon import worktree
from runtime_daemon.agent import OperationError
from runtime_daemon.workspace import WORKTREES_DIR
from tests.unit.runtime_delta_helpers import call, git, make_agent, sync


@pytest.fixture
def agent(tmp_path):
    return make_agent(tmp_path)


def test_ping_reports_the_capability(agent, monkeypatch):
    from runtime_daemon import delta

    assert agent.dispatch({"type": "ping"})["workspace_delta"] == 1
    monkeypatch.setattr(agent, "delta_sync", False, raising=False)
    assert agent.dispatch({"type": "ping"})["workspace_delta"] == 0
    monkeypatch.setattr(agent, "delta_sync", True, raising=False)
    monkeypatch.setattr(delta, "SUPPORTED", False)
    assert agent.dispatch({"type": "ping"})["workspace_delta"] == 0


def test_worktree_made_by_the_employee_travels_and_is_repaired_on_the_target(agent):
    call(agent, "init", "one")
    one = agent.root / "one"
    repo = one / "app"
    git(one, "init", "-q", "-b", "main", str(repo))
    (repo / "app.py").write_text("print(1)\n")
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", "init")
    # 员工自己建的 worktree（在工作目录里的任意位置）
    git(repo, "worktree", "add", "-q", "-b", "side", str(one / "side-tree"))
    (one / "side-tree/app.py").write_text("print('side')\n")
    call(agent, "init", "two")
    # 预同步不修路径：文件到了，记的还是源目录。
    sync(agent, "one", "two", final=False, tolerant=True)
    two = agent.root / "two"
    assert str(one) in (two / "side-tree/.git").read_text()
    sync(agent, "one", "two")
    assert (two / "side-tree/app.py").read_text() == "print('side')\n"
    # 两头的绝对路径都改成了目标这边的：在工作树里能正常用 Git，主仓库也认得它。
    assert git(two / "side-tree", "status", "--porcelain") == "M app.py"
    assert git(two / "side-tree", "branch", "--show-current") == "side"
    listed = git(two / "app", "worktree", "list", "--porcelain")
    assert str(two / "side-tree") in listed and str(one) not in listed
    assert str(two / "app") in (two / "side-tree/.git").read_text()
    # 源上的不受影响。
    assert git(one / "side-tree", "status", "--porcelain") == "M app.py"


def test_worktree_under_the_dev_mode_directory_travels_too(agent):
    """开发模式：工作目录本身是仓库，会话的 worktree 在 .coreman-worktrees/<会话>。"""
    one = agent.root / "one"
    git(agent.root, "init", "-q", "-b", "main", str(one))
    (one / "app.py").write_text("print(1)\n")
    git(one, "add", ".")
    git(one, "commit", "-q", "-m", "init")
    call(agent, "init", "one")
    tree = worktree.ensure(one, "s1")
    assert tree == one / WORKTREES_DIR / "s1"
    (tree / "app.py").write_text("print('session')\n")
    call(agent, "init", "two")
    sync(agent, "one", "two")
    moved = agent.root / "two" / WORKTREES_DIR / "s1"
    assert (moved / "app.py").read_text() == "print('session')\n"
    assert git(moved, "branch", "--show-current") == worktree.BRANCH_PREFIX + "s1"
    assert git(moved, "status", "--porcelain") == "M app.py"
    assert str(agent.root / "two") in (moved / ".git").read_text()
    assert str(moved) in git(agent.root / "two", "worktree", "list", "--porcelain")
    # 目标上的开发模式照常认这个 worktree，不会另建。
    assert worktree.ensure(agent.root / "two", "s1") == moved


def test_skills_reports_which_ones_are_present(agent, tmp_path):
    call(agent, "init", "two")
    two = agent.root / "two"
    (two / ".agents/skills/query").mkdir(parents=True)
    (two / ".agents/skills/query/SKILL.md").write_text("# query\n")
    (two / ".agents/skills/empty").mkdir()
    # 链接过去的不算在（让平台照旧重装）：目录是链接、文件是链接都一样。
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    (outside / "SKILL.md").write_text("# not in the working directory\n")
    (two / ".agents/skills/linked").symlink_to(outside)
    (two / ".agents/skills/filelink").mkdir()
    (two / ".agents/skills/filelink/SKILL.md").symlink_to(outside / "SKILL.md")
    (two / ".mcp.json").write_text(json.dumps({"mcpServers": {"docs-ab12cd34": {"url": "x"}}}))
    asked = [
        {"id": "1", "name": "query", "kind": "git"},
        {"id": "2", "name": "empty", "kind": "git"},
        {"id": "3", "name": "missing", "kind": "git"},
        {"id": "4", "name": "docs", "kind": "mcp", "server": "docs-ab12cd34"},
        {"id": "5", "name": "docs", "kind": "mcp"},
        {"id": "6", "name": "linked", "kind": "git"},
        {"id": "7", "name": "filelink", "kind": "git"},
    ]
    assert call(agent, "skills", "two", skills=asked)["present"] == ["1", "4"]
    for bad in (
        [{"id": "1", "name": "../x", "kind": "git"}],
        [{"id": "1", "name": "x", "kind": "shell"}],
        [{"id": "../1", "name": "x", "kind": "git"}],
        [{"id": "1", "name": "x", "kind": "mcp", "server": "a/b"}],
        ["query"],
        "query",
    ):
        with pytest.raises(OperationError, match="技能列表无效"):
            call(agent, "skills", "two", skills=bad)


def test_skills_reports_nothing_for_a_directory_that_is_not_this_employees(agent):
    (agent.root / "foreign/.agents/skills/query").mkdir(parents=True)
    (agent.root / "foreign/.agents/skills/query/SKILL.md").write_text("# query\n")
    asked = [{"id": "1", "name": "query", "kind": "git"}]
    assert call(agent, "skills", "foreign", skills=asked)["present"] == []
    assert call(agent, "skills", "nowhere", skills=asked)["present"] == []
    agent.assistant_only = True
    with pytest.raises(OperationError, match="不支持的工作区操作"):
        call(agent, "skills", "foreign", skills=asked)
```

- [ ] **Step 2: 写失败的测试（能力位）**

追加到 `tests/unit/test_runtime_daemon_health.py` 末尾（`healing_daemon`、`declare_capabilities` 是这个文件里已有的夹具与助手）：

```python


@pytest.mark.parametrize("provider", ["claude", "codex", "opencode", "antigravity"])
async def test_delta_sync_capability_is_declared_by_the_daemon_for_every_backend(
    healing_daemon, monkeypatch, provider
):
    """增量同步是守护进程自己的能力，只跟工作目录有关，四种后端都一样。"""
    declare_capabilities(healing_daemon, monkeypatch, provider, {})
    await healing_daemon.discover()
    assert healing_daemon.capabilities[provider]["workspace_delta_v1"] is True


async def test_ping_of_a_daemon_instance_reports_delta_sync(healing_daemon):
    await healing_daemon.discover()
    assert healing_daemon.agents["claude"].dispatch({"type": "ping"})["workspace_delta"] == 1


@pytest.mark.parametrize("reason", ["assistant-only", "switched-off", "no-primitives"])
async def test_node_can_stay_out_of_delta_sync(healing_daemon, monkeypatch, reason):
    # 助理专用实例不碰目录里的东西；config.json 里 workspace_delta 为 false 的节点由运维排除在外；
    # 缺少按目录描述符操作接口的平台上不做。
    from runtime_daemon import delta

    if reason == "assistant-only":
        healing_daemon.assistant_only = True
    elif reason == "switched-off":
        healing_daemon.config["workspace_delta"] = False
    else:
        monkeypatch.setattr(delta, "SUPPORTED", False)
    await healing_daemon.discover()
    assert healing_daemon.capabilities["claude"]["workspace_delta_v1"] is False
    assert healing_daemon.agents["claude"].dispatch({"type": "ping"})["workspace_delta"] == 0
    assert healing_daemon.agents["claude"].delta_sync is False
```

- [ ] **Step 3: 跑测试确认失败**

Run: `uv run pytest tests/unit/test_runtime_delta_worktrees.py tests/unit/test_runtime_daemon_health.py -q -k "delta or worktree or skills or ping_reports"`
Expected: 13 条全部 FAIL。`test_runtime_delta_worktrees.py`：两条 worktree 的——文件到了，但 `git worktree list` 与工作树的 `.git` 文件里仍是源目录的路径；两条技能的——`OperationError: 不支持的工作区操作`；`test_ping_reports_the_capability`——`KeyError: 'workspace_delta'`。`test_runtime_daemon_health.py` 里新加的 8 条：`KeyError: 'workspace_delta_v1'` / `KeyError: 'workspace_delta'`。这个文件里原有的测试不受影响。

- [ ] **Step 4: 记下与 worktree 有关的路径，最后一遍修好它们**

`runtime_daemon/delta.py`。模块说明里补一句：

把

```python
- apply：核对收到的文件，先删后落，就地更新本目录。final=True 是隔离之后的那一遍：照常写标记、
  整理指令文件与技能链接。
```

改成：

```python
- apply：核对收到的文件，先删后落，就地更新本目录。final=True 是隔离之后的那一遍：照常写标记、
  整理指令文件与技能链接，并修好 git worktree 记的绝对路径。
```

import：

把

```python
import json
import os
import shutil
import stat
from pathlib import PurePosixPath
```

改成：

```python
import json
import os
import re
import shutil
import stat
from pathlib import PurePosixPath
```

常量：

把

```python
MAX_DEPTH = 100
NO_BASELINE = "目标目录里没有本员工的副本，不能增量同步"
```

改成：

```python
MAX_DEPTH = 100
NO_BASELINE = "目标目录里没有本员工的副本，不能增量同步"
SKILL_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,99}")
SKILL_KEY = re.compile(r"[A-Za-z0-9-]{1,64}")
MAX_SKILLS = 500
MCP_CONFIG_LIMIT = 1024 * 1024
```

在 `plan` 之前加 `worktree_records`：

把

```python
    visit(root, "", 0)
    return found, folders


def plan(ws):
```

改成：

```python
    visit(root, "", 0)
    return found, folders


def worktree_records(manifest):
    """清单里与 git worktree 有关的路径：工作树里的 .git 文件，和主仓库里记着工作树位置的
    <主仓库>/.git/worktrees/<名字>/gitdir。最后一遍据此让主仓库把两头的绝对路径改成这里的。"""
    found = []
    for entry in manifest:
        if "link" in entry:
            continue
        parts = PurePosixPath(entry["path"]).parts
        if parts[-1] == ".git" or (
            len(parts) >= 4 and parts[-1] == "gitdir" and parts[-4:-2] == (".git", "worktrees")
        ):
            found.append(entry["path"])
    return found


def plan(ws):
```

`plan` 把它记进暂存目录：

把

```python
                "direct": ws.direct_limits(),
                "delta": {"remove": remove, "final": final},
            }
```

改成：

```python
                "direct": ws.direct_limits(),
                "delta": {
                    "remove": remove,
                    "final": final,
                    "worktrees": worktree_records(manifest),
                },
            }
```

`apply`：名字和别的一起先查，最后一遍收尾时修路径。两处：

把

```python
    doomed = [member(ws, name, final) for name in plan_record["remove"]]
    placed = {entry["path"]: member(ws, entry["path"], final) for entry in entries}
```

改成：

```python
    doomed = [member(ws, name, final) for name in plan_record["remove"]]
    placed = {entry["path"]: member(ws, entry["path"], final) for entry in entries}
    worktrees = plan_record.get("worktrees") or []
    if not isinstance(worktrees, list):
        raise ws.error("迁移清单或归属发生变化")
    for name in worktrees:
        member(ws, name, False)
```

把

```python
    if final:
        ws.init()
    shutil.rmtree(stage, ignore_errors=True)
    return {"applied": len(ready), "removed": removed, "skipped": skipped}
```

改成：

```python
    if final:
        ws.init()
        # git worktree 两头记的都是源节点的绝对路径：与整包复制一样让主仓库改成这里的
        # （开发模式的 .coreman-worktrees/ 和员工自己建的都算）。尽力而为，修不了不影响同步结果。
        ws.repair_worktrees([{"path": name} for name in worktrees])
    shutil.rmtree(stage, ignore_errors=True)
    return {"applied": len(ready), "removed": removed, "skipped": skipped}
```

- [ ] **Step 5: 查技能文件在不在**

追加到 `runtime_daemon/delta.py` 末尾：

```python


def skills(ws):
    """这些技能的文件在不在本目录里。Git 型看 .agents/skills/<名字>/SKILL.md，MCP 型看 .mcp.json
    里有没有这个服务。只读；逐级打开，路径上有链接的一律算不在（让平台照旧重装）。"""
    guard(ws)
    wanted = ws.data.get("skills")
    if not isinstance(wanted, list) or len(wanted) > MAX_SKILLS:
        raise ws.error("技能列表无效")
    asked = []
    for item in wanted:
        if not isinstance(item, dict):
            raise ws.error("技能列表无效")
        key, name, kind = item.get("id"), item.get("name"), item.get("kind")
        server = item.get("server", name)
        if (
            not isinstance(key, str)
            or not SKILL_KEY.fullmatch(key)
            or kind not in ("git", "mcp")
            or not all(isinstance(v, str) and SKILL_NAME.fullmatch(v) for v in (name, server))
        ):
            raise ws.error("技能列表无效")
        asked.append((key, name, kind, server))
    try:
        root = open_root(ws)
    except ws.error:
        # 不是本员工的目录：一个都不报，平台照旧全部重装。
        return {"present": []}
    servers, present = None, []
    try:
        for key, name, kind, server in asked:
            if kind == "git":
                found = False
                try:
                    parent = open_parent(root, (".agents", "skills", name, "SKILL.md"))
                except OSError:
                    parent = None
                if parent is not None:
                    try:
                        info = os.stat("SKILL.md", dir_fd=parent, follow_symlinks=False)
                        found = stat.S_ISREG(info.st_mode)
                    except OSError:
                        pass
                    finally:
                        os.close(parent)
            else:
                if servers is None:
                    config = parse_object(read_at(root, ".mcp.json", MCP_CONFIG_LIMIT))
                    servers = config.get("mcpServers")
                    servers = servers if isinstance(servers, dict) else {}
                found = isinstance(servers.get(server), dict)
            if found:
                present.append(key)
    finally:
        os.close(root)
    return {"present": present}
```

`runtime_daemon/workspace.py`，在 `delta` 方法之后加 `skills`：

把

```python
            shutil.rmtree(self.stage(), ignore_errors=True)
            return {"removed": True}
        raise self.error("迁移参数无效")

    def install(self, files, replace=False):
```

改成：

```python
            shutil.rmtree(self.stage(), ignore_errors=True)
            return {"removed": True}
        raise self.error("迁移参数无效")

    def skills(self):
        """换机后这些技能的文件在不在本目录里（在的不用重装）。"""
        from . import delta

        return delta.skills(self)

    def install(self, files, replace=False):
```

`Workspace.dispatch` 的白名单：

把

```python
            "probe",
            "remove",
            "delta",
        }:
            raise self.error("不支持的工作区操作")
```

改成：

```python
            "probe",
            "remove",
            "delta",
            "skills",
        }:
            raise self.error("不支持的工作区操作")
```

- [ ] **Step 6: `ping` 报告能力**

`runtime_daemon/agent.py` 的 `dispatch`。`ping` 分支开头的 import：

把

```python
        if kind == "ping":
            from . import state_mirror

            return {
```

改成：

```python
        if kind == "ping":
            from . import delta, state_mirror

            return {
```

返回值里加一项（放在 `workspace_probe` 之后；它后面是第 3a 期的 `workspace_state`、`session_mirror`，不动）：

把

```python
                # 换机前可探测两台节点是否共用同一个工作目录（共享盘），是就不复制文件。
                "workspace_probe": 1,
```

改成：

```python
                # 换机前可探测两台节点是否共用同一个工作目录（共享盘），是就不复制文件。
                "workspace_probe": 1,
                # 换机可只传有变化的文件（workspace-delta、workspace-skills）：目标留着上次的副本
                # 当基准。
                "workspace_delta": 1 if delta.SUPPORTED and self.delta_sync is True else 0,
```

- [ ] **Step 7: 守护进程声明心跳能力，按节点可关**

`runtime_daemon/daemon.py`。`RuntimeAgent` 里加一个属性（覆盖 `Agent.delta_sync`）：

把

```python
            self.http.proxies.update(
                {"http": daemon.config["control_proxy"], "https": daemon.config["control_proxy"]}
            )

    def active_tasks(self) -> list[dict]:
```

改成：

```python
            self.http.proxies.update(
                {"http": daemon.config["control_proxy"], "https": daemon.config["control_proxy"]}
            )

    @property
    def delta_sync(self) -> bool:
        """增量同步：助理专用实例不做；config.json 里 workspace_delta 设为 false 的节点不参与
        （平台对它照旧整包复制）。"""
        return self.daemon.delta_sync()

    def active_tasks(self) -> list[dict]:
```

`Daemon` 里加方法（放在 `discover` 之前）：

把

```python
        LOG.warning("Restarting %s driver: %s", provider, reason)
        await asyncio.to_thread(self.stop_driver, provider)

    async def discover(self) -> None:
```

改成：

```python
        LOG.warning("Restarting %s driver: %s", provider, reason)
        await asyncio.to_thread(self.stop_driver, provider)

    def delta_sync(self) -> bool:
        """本节点是否参与增量同步：助理专用实例不参与，config.json 可以单独关掉一台，缺少按目录
        描述符操作接口的平台上不做。能力位与每个请求都按它判断。"""
        from runtime_daemon import delta

        return (
            delta.SUPPORTED
            and not self.assistant_only
            and self.config.get("workspace_delta", True) is not False
        )

    async def discover(self) -> None:
```

在 `discover` 里声明（放在第 3a 期的 `state_mirror_v1` 那一行之后）：

把

```python
            cap["state_mirror_v1"] = self.mirror_enabled(provider)
```

改成：

```python
            cap["state_mirror_v1"] = self.mirror_enabled(provider)
            # 也是守护进程自己的能力，只跟工作目录有关，不分后端：换运行时可以只收有变化的文件
            # （见 delta.py）。
            cap["workspace_delta_v1"] = self.delta_sync()
```

助理专用实例本来就不接名单之外的节点命令（`ASSISTANT_ONLY_OPERATIONS`），`workspace-delta`、`workspace-skills`、`workspace-export` 都不在名单上：这里不用加任何东西，`delta.guard` 是第二道。

- [ ] **Step 8: 跑测试确认通过，并跑回归**

Run: `uv run pytest tests/unit/test_runtime_delta_worktrees.py tests/unit/test_runtime_workspace_delta.py tests/unit/test_runtime_delta_export.py tests/unit/test_runtime_daemon_health.py tests/unit/test_runtime_switch_transfer.py tests/unit/test_runtime_daemon_errors.py tests/unit/test_runtime_daemon_assistant.py tests/unit/test_runtime_daemon_state_mirror.py tests/unit/test_runtime_antigravity.py tests/unit/test_runtime_seats.py -q`
Expected: 全部 PASS，不需要改任何已有断言。

- [ ] **Step 9: 静态检查**

Run: `uv run ruff check runtime_daemon tests/unit/test_runtime_delta_worktrees.py tests/unit/test_runtime_daemon_health.py && uv run ruff format --check runtime_daemon tests/unit/test_runtime_delta_worktrees.py tests/unit/test_runtime_daemon_health.py`

- [ ] **Step 10: Commit**

```bash
git add runtime_daemon/delta.py runtime_daemon/workspace.py runtime_daemon/agent.py runtime_daemon/daemon.py tests/unit/test_runtime_delta_worktrees.py tests/unit/test_runtime_daemon_health.py
# 标题：feat(runtime): 增量同步后修好 git worktree 的路径，新增 workspace-skills，节点声明 workspace_delta
git commit -F <提交信息文件>
```

---

### Task 4: 平台——开关、能力位、隔离之后的一遍增量同步

平台一侧的主体。设置项 `workspace_delta_sync`（默认 `off`）、心跳能力位、节点命令白名单、新列 `bots.workspace_eta`，以及新模块 `coreman/core/bots/workspace_delta.py`：`run_pass` 做一遍同步，`sync_fenced` 在 `prepare_switch` 原来调 `copy_files` 的位置先试增量——开关开着、两端节点都报 `workspace_delta`、目标目录里有本员工的副本才做，用不上或没做成就返回 `None`，照旧整包复制。这个任务只有隔离之内的一遍；预同步在任务 6。

会话状态镜像（第 3a 期）在这条路上的做法与整包复制对齐：两端都报 `workspace_state` 且镜像开关开着时，这一遍的每一步都带 `state_mirror`（源节点挑哪些会话镜像带走、45 秒的时限都是第 3a 期的原代码）；带到目标的会话由清单里的 `manifest.json` 算出（`carried_mirrors`），交给后面的 `copy_sessions`，它照旧先问源节点、再问目标节点（`session-mirror-status`），三方都认可的会话才不逐个搬；带着镜像打包时节点报「源文件在复制时发生变化」就不带镜像重来一遍。

**Files:**
- Create: `coreman/core/bots/workspace_delta.py`
- Create: `migrations/versions/0147_bot_workspace_eta.py`
- Modify: `coreman/core/db/models/bots.py`
- Modify: `coreman/core/settings_schema.py`、`coreman/api/routers/runtime_protocol.py`、`coreman/core/relay/agent_client.py`
- Modify: `coreman/core/bots/workspace_transfer.py`（新增 `node_call`、`prepare_switch`）
- Create: `tests/unit/test_workspace_delta.py`
- Test: `tests/unit/test_agent_client.py`、`tests/unit/test_settings_schema.py`、`tests/api/test_settings.py`、`tests/api/test_workspace_migration.py`（追加）

**Interfaces:**
- Consumes（节点约定，任务 1～3）：`ping` 的 `workspace_delta`；`workspace-export` 带 `delta`；`workspace-delta` 的 `plan` / `apply` / `abort`（`plan`、`apply` 都带 `final`）；`workspace-info` 的 `partial`。
- Consumes（第 3a 期，已在代码里）：`coreman.core.runtime_nodes.state_mirror.enabled(session)`；`workspace_transfer` 的 `SOURCE_CHANGED`、`MirrorChanged`、`carried_mirrors(manifest)`、`copy_files(..., with_state=...) -> set[tuple[str, str]]`；`prepare_switch` 里的 `mirroring`、`mirrors`、`mirror_visible`；`copy_sessions(..., mirror_visible=..., carried=...)`。
- Produces（`coreman/core/bots/workspace_delta.py`）：`SETTING_KEY = "workspace_delta_sync"`、`PING_CAPABILITY = "workspace_delta"`、`RUNTIME_CAPABILITY = "workspace_delta_v1"`、`MIN_SAMPLE_BYTES`、`ETA_OVERHEAD_SECONDS`、`ETA_STEP`；`clock() -> float`（计时用，测试替换它）；`@dataclass(frozen=True) class Pass(files, size, removed, skipped, seconds, transfer_seconds, mirrors)`；`async enabled(session) -> bool`；`supported(source_ping, target_ping) -> bool`；`estimate_seconds(pending: int, sample: Pass | None) -> int | None`；`async run_pass(bot, source, target, directory, cipher, *, transfer_id, source_ping, target_ping, final, with_state, planned=None) -> Pass`；`async discard_stage(bot, target, directory, cipher, transfer_id) -> None`；`async sync_fenced(session, bot, source, target, directory, cipher, operation_id, *, capability, baseline, presynced, with_state) -> set[tuple[str, str]] | None`。
- Produces: 列 `bots.workspace_eta`（`timestamptz`，可空）。只在它估的那一遍进行时有值：`prepare_switch` 开始隔离时清空；增量改走整包复制、切换完成、切换失败、作业断了（`release_fence`）都清空。读它的一方（任务 7）另外只在员工处于 `migrating`、时间还没到时才用。
- Produces: `agent_client.OPERATIONS` 多 `workspace-delta`、`workspace-skills`；`SLOW_OPERATIONS` 多 `workspace-delta`；`LARGE_RESPONSES = {"workspace-export", "workspace-delta"}`；带 `delta: true` 的 `workspace-export` 也按慢操作的超时（950 秒）。
- Produces: 「使用已有目录」换到一个 `partial` 的目录时拒绝（409）。
- Produces: `workspace_transfer.node_call(relay, cipher, operation, payload=None)`——经 `workspace_transfer` 模块里 `call_agent` 那个名字调节点。`workspace_delta` 对节点的调用一律写成 `transfer.node_call(...)`（`transfer` 即 `workspace_transfer` 模块）：测试只要替换 `workspace_transfer.call_agent` 这一个名字就接管了全部节点调用，现有的假节点（它断言每个操作都登记在 `agent_client.OPERATIONS` 里）不用改就能看到本模块发的每一条命令。不要在 `workspace_delta` 里 `from ... import call_agent`。

- [ ] **Step 1: 写失败的测试（纯判断）**

新建 `tests/unit/test_workspace_delta.py`：

```python
"""增量同步（平台一侧）的纯判断：两端节点够不够格、第二遍估多久、设置项与心跳能力位。"""

from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from coreman.api.routers.runtime_protocol import Capability
from coreman.core.relay import agent_client
from coreman.core.settings_schema import SETTING_DEFAULTS, SettingsPatch

NEW = {"workspace_delta": 1, "workspace_pack": 1}


@pytest.mark.parametrize(
    "source,target,expected",
    [
        (NEW, NEW, True),
        (NEW, {"workspace_pack": 1}, False),
        ({"workspace_pack": 1}, NEW, False),
        (NEW, {"workspace_delta": 0, "workspace_pack": 1}, False),
        # 要传的文件走整包通道：不会整包传的节点不算。
        (NEW, {"workspace_delta": 1}, False),
        ({}, {}, False),
    ],
)
def test_both_nodes_must_report_the_capability(source, target, expected):
    from coreman.core.bots.workspace_delta import supported

    assert supported(source, target) is expected


def sample(size, transfer_seconds):
    from coreman.core.bots.workspace_delta import Pass

    return Pass(
        files=1,
        size=size,
        removed=0,
        skipped=0,
        seconds=transfer_seconds + 1,
        transfer_seconds=transfer_seconds,
        mirrors=frozenset(),
    )


def test_estimate_uses_the_measured_speed_of_the_first_pass():
    from coreman.core.bots.workspace_delta import estimate_seconds

    mib = 1024 * 1024
    # 第一遍 10 秒传了 100MB（10MB/s）：还剩 200MB 要 20 秒，加收尾 10 秒。
    assert estimate_seconds(200 * mib, sample(100 * mib, 10.0)) == 30
    # 按 5 秒向上取整。
    assert estimate_seconds(1 * mib, sample(100 * mib, 10.0)) == 15
    assert estimate_seconds(0, sample(100 * mib, 10.0)) == 10
    assert estimate_seconds(33 * mib, sample(100 * mib, 10.0)) == 15


@pytest.mark.parametrize("case", ["no-first-pass", "too-small", "no-time"])
def test_no_estimate_without_a_usable_sample(case):
    """没做第一遍、第一遍传得太少、或没测到时间：不估，提示沿用原来那句。"""
    from coreman.core.bots import workspace_delta

    first = {
        "no-first-pass": lambda: None,
        "too-small": lambda: sample(workspace_delta.MIN_SAMPLE_BYTES - 1, 3.0),
        "no-time": lambda: sample(10 * 1024 * 1024, 0.0),
    }[case]()
    assert workspace_delta.estimate_seconds(50 * 1024 * 1024, first) is None
    assert workspace_delta.MIN_SAMPLE_BYTES == 256 * 1024


def test_setting_defaults_to_off_and_accepts_two_values():
    assert SETTING_DEFAULTS["workspace_delta_sync"] == "off"
    for value in ("off", "on"):
        assert SettingsPatch(workspace_delta_sync=value).changes() == {
            "workspace_delta_sync": value
        }
    with pytest.raises(ValidationError):
        SettingsPatch(workspace_delta_sync="observe")


def test_heartbeat_keeps_the_capability_flag():
    from coreman.core.bots import workspace_delta

    stored = Capability.model_validate({"workspace_delta_v1": True}).model_dump()
    assert stored["workspace_delta_v1"] is True
    assert Capability.model_validate({}).workspace_delta_v1 is False
    assert workspace_delta.RUNTIME_CAPABILITY == "workspace_delta_v1"


async def test_module_sends_every_node_call_through_the_one_name_tests_replace(monkeypatch):
    """本模块不自己导入 call_agent：替换 workspace_transfer.call_agent 的假节点（它断言操作都
    登记过）就能看到这里发的每一条命令。"""
    from coreman.core.bots import workspace_delta, workspace_transfer

    assert not hasattr(workspace_delta, "call_agent")
    assert workspace_transfer.call_agent is agent_client.call_agent
    seen = []

    async def fake(relay, cipher, operation, payload=None):
        seen.append((relay, operation, payload))
        return {"success": True}

    monkeypatch.setattr(workspace_transfer, "call_agent", fake)
    await workspace_delta.discard_stage(
        SimpleNamespace(id="b1"), "relay", "/srv/demo-bot", None, "t-1"
    )
    assert [(relay, op, p["action"]) for relay, op, p in seen] == [
        ("relay", "workspace-delta", "abort")
    ]
```

- [ ] **Step 2: 写失败的测试（节点命令白名单、超时、响应上限）**

追加到 `tests/unit/test_agent_client.py` 末尾：

```python


def test_delta_sync_operations_are_registered():
    """没登记的操作 call_agent 根本不发：新增的节点命令必须在名单里。"""
    assert {"workspace-delta", "workspace-skills"} <= agent_client.OPERATIONS
    # 比对要给目标目录里没缓存过的文件算哈希，落位要核对收到的每个文件。
    assert "workspace-delta" in agent_client.SLOW_OPERATIONS
    assert "workspace-skills" not in agent_client.SLOW_OPERATIONS


@pytest.mark.parametrize(
    "operation,payload,seconds",
    [
        ("workspace-delta", {"action": "plan"}, 950),
        # 增量同步的清单要给 .git 在内的每个文件算哈希。
        ("workspace-export", {"delta": True}, 950),
        ("workspace-export", {}, 130),
        ("workspace-export", {"delta": "yes"}, 130),
        ("workspace-skills", {}, 130),
    ],
)
async def test_delta_sync_operations_get_the_time_they_need(
    monkeypatch, operation, payload, seconds
):
    seen = []

    def handler(req):
        seen.append(req.extensions["timeout"])
        return httpx.Response(200, json={"success": True})

    _fake_http(monkeypatch, handler)
    await agent_client.call_agent(_relay(), None, operation, payload)
    assert seen[0]["read"] == seconds


async def test_delta_plan_may_answer_with_a_long_list_of_paths(monkeypatch):
    """比对结果是要传的路径（最多 20 万条）：响应上限与换机清单一样，别的操作仍是 4MB。"""
    body = {"success": True, "need": ["x" * 100] * 50000}
    _fake_http(monkeypatch, lambda r: httpx.Response(200, json=body))
    result = await agent_client.call_agent(_relay(), None, "workspace-delta", {"action": "plan"})
    assert len(result["need"]) == 50000
    with pytest.raises(agent_client.AgentError, match="Agent 响应超过上限"):
        await agent_client.call_agent(_relay(), None, "workspace-info")
```

- [ ] **Step 3: 写失败的测试（设置项）**

`tests/unit/test_settings_schema.py`：`test_patch_partial_and_bounds` 里那个设置键的集合断言：

把

```python
        "auto_switch_mode",
        "session_state_mirror",
        "prompt_org_context",
```

改成：

```python
        "auto_switch_mode",
        "session_state_mirror",
        "workspace_delta_sync",
        "prompt_org_context",
```

追加到 `tests/api/test_settings.py` 末尾：

```python


async def test_workspace_delta_sync_defaults_to_off_and_only_accepts_on_or_off(
    admin_client: httpx.AsyncClient,
) -> None:
    url = "/api/admin/settings"
    assert (await admin_client.get(url)).json()["data"]["workspace_delta_sync"] == "off"
    for bad in (None, "observe", True):
        assert (await admin_client.put(url, json={"workspace_delta_sync": bad})).status_code == 422
    r = await admin_client.put(url, json={"workspace_delta_sync": "on"})
    assert r.status_code == 200 and r.json()["data"]["workspace_delta_sync"] == "on"
```

- [ ] **Step 4: 写失败的测试（换运行时）**

追加到 `tests/api/test_workspace_migration.py` 末尾（与上面的最后一个测试之间空两行）。`_real_agents`、`_direct`、`_assistant_agents`、`_switch`、`_copy_switch`、`_mirrored_claude_session`、`_turn_on_state_mirror` 都是这个文件里已有的助手：源、目标各一个真实的节点 Agent，平台对节点的调用直接落到它们身上，`seen` 记下每次调用，并断言每个操作都登记在 `agent_client.OPERATIONS` 里。

```python


# ---- 增量同步（workspace_delta_sync）----


async def _delta_agents(db_session, tmp_path, monkeypatch, *, setting="on"):
    """`_real_agents` 加上：目标节点上已经有本员工上次留下的副本（基准），开关按 `setting` 设。

    源目录与基准各有几样东西：没变的、变了的、只有基准上有的（源上已删）、只有源上有的，
    以及基准自己的依赖目录与 .env（不随同步走，也不该被删）。
    """
    from coreman.core.db.models import Setting

    bot, old, target, agents, seen = await _real_agents(db_session, tmp_path, monkeypatch)
    if setting is not None:
        db_session.add(Setting(key="workspace_delta_sync", value=setting))
    source = tmp_path / "source" / bot.bot_key
    baseline = tmp_path / "destination" / bot.bot_key
    agents[target.id].dispatch(
        {"type": "workspace-init", "working_dir": str(baseline), "bot_id": str(bot.id)}
    )
    for folder in (source, baseline):
        (folder / "same.txt").write_text("没变")
        (folder / "big.bin").write_bytes(b"\x01" * (300 * 1024))
    (source / "changed.txt").write_text("新内容")
    (baseline / "changed.txt").write_text("旧内容")
    (source / "added.txt").write_text("源上新加的")
    (baseline / "stale.txt").write_text("源上已经删了")
    (baseline / "node_modules").mkdir()
    (baseline / "node_modules/dep.js").write_text("module.exports = 1\n")
    (baseline / ".env").write_text("LOCAL=1\n")
    await db_session.commit()
    seen.clear()
    return bot, old, target, agents, seen


def _workspace_steps(seen):
    return [(op, p.get("action")) for op, p in seen if op.startswith("workspace-")]


# 开关关着时这个场景（目标目录里有本员工的副本）发给节点的每一次调用，连 ping 在内：今天的原样。
# 每项是（操作, 带了哪些字段, 其中不随每次运行变的值）；目录写成 source / target，清单写成路径。
_COPIED = [
    ".claude/skills",
    ".gitignore",
    "AGENTS.md",
    "CLAUDE.md",
    "added.txt",
    "big.bin",
    "changed.txt",
    "same.txt",
]
_PROBE = ("action", "bot_id", "token", "working_dir")
FULL_COPY_CALLS = [
    ("ping", (), {}),
    ("workspace-info", ("bot_id", "working_dir"), {"working_dir": "target"}),
    ("ping", (), {}),
    ("ping", (), {}),
    ("workspace-probe", _PROBE, {"action": "create", "working_dir": "source"}),
    ("workspace-probe", _PROBE, {"action": "check", "working_dir": "target"}),
    ("workspace-probe", _PROBE, {"action": "remove", "working_dir": "source"}),
    ("ping", (), {}),
    ("read-memory", ("bot_id", "working_dir"), {"working_dir": "source"}),
    ("ping", (), {}),
    (
        "workspace-export",
        ("bot_id", "git", "working_dir"),
        {"git": True, "working_dir": "source"},
    ),
    (
        "workspace-import",
        ("bot_id", "manifest", "transfer_id", "working_dir"),
        {"paths": _COPIED, "working_dir": "target"},
    ),
    (
        "workspace-pack",
        ("action", "bot_id", "manifest", "transfer_id", "working_dir"),
        {"action": "create", "paths": _COPIED, "working_dir": "source"},
    ),
    (
        "workspace-pack",
        ("action", "bot_id", "length", "offset", "transfer_id", "working_dir"),
        {"action": "read", "offset": 0, "working_dir": "source"},
    ),
    (
        "workspace-unpack",
        ("action", "bot_id", "data", "offset", "transfer_id", "working_dir"),
        {"action": "write", "offset": 0, "working_dir": "target"},
    ),
    (
        "workspace-unpack",
        ("action", "bot_id", "hash", "size", "transfer_id", "working_dir"),
        {"action": "extract", "working_dir": "target"},
    ),
    (
        "workspace-pack",
        ("action", "bot_id", "transfer_id", "working_dir"),
        {"action": "remove", "working_dir": "source"},
    ),
    (
        "workspace-finish",
        ("bot_id", "content", "manifest", "replace", "repos", "transfer_id", "working_dir"),
        {"paths": _COPIED, "replace": True, "repos": [], "working_dir": "target"},
    ),
    ("ping", (), {}),
]
_STABLE = (
    "action",
    "git",
    "replace",
    "repos",
    "offset",
    "limits",
    "delta",
    "tolerant",
    "final",
    "state_mirror",
)


def _call_shapes(seen, bot, tmp_path):
    """`seen` 里每次调用的形状，写法与 FULL_COPY_CALLS 相同；顺带核对员工标识与迁移标识。"""
    places = {
        str(tmp_path / "source" / bot.bot_key): "source",
        str(tmp_path / "destination" / bot.bot_key): "target",
    }
    shapes = []
    for operation, payload in seen:
        kept = {key: payload[key] for key in _STABLE if key in payload}
        if "working_dir" in payload:
            kept["working_dir"] = places.get(payload["working_dir"], payload["working_dir"])
        if "manifest" in payload:
            kept["paths"] = sorted(entry["path"] for entry in payload["manifest"])
        shapes.append((operation, tuple(sorted(payload)), kept))
    assert {p["bot_id"] for _, p in seen if "bot_id" in p} == {str(bot.id)}
    assert len({p["transfer_id"] for _, p in seen if "transfer_id" in p}) <= 1
    return shapes


async def test_delta_sync_ships_only_what_changed_and_keeps_the_baseline(
    client, db_session, monkeypatch, tmp_path
):
    bot, old, target, agents, seen = await _delta_agents(db_session, tmp_path, monkeypatch)
    response = await _copy_switch(client, db_session, bot, target)
    assert response.status_code == 200, response.text
    await db_session.refresh(bot)
    assert bot.relay_server_id == target.id and bot.workspace_state == "ready"
    assert _workspace_steps(seen) == [
        ("workspace-info", None),
        ("workspace-probe", "create"),
        ("workspace-probe", "check"),
        ("workspace-probe", "remove"),
        ("workspace-export", None),
        ("workspace-delta", "plan"),
        ("workspace-pack", "create"),
        ("workspace-pack", "read"),
        ("workspace-unpack", "write"),
        ("workspace-unpack", "extract"),
        ("workspace-pack", "remove"),
        ("workspace-delta", "apply"),
    ]
    export = next(p for op, p in seen if op == "workspace-export")
    assert export["delta"] is True and "git" not in export and "state_mirror" not in export
    packed = next(p for op, p in seen if op == "workspace-pack" and p["action"] == "create")
    assert sorted(e["path"] for e in packed["manifest"]) == ["added.txt", "changed.txt"]
    planned = next(p for op, p in seen if op == "workspace-delta" and p["action"] == "plan")
    applied = next(p for op, p in seen if op == "workspace-delta" and p["action"] == "apply")
    # 隔离之后的这一遍是严格的最后一遍；比对与落位说的是同一遍。
    assert planned["final"] is True and applied["final"] is True
    assert "tolerant" not in planned and "tolerant" not in applied
    moved = tmp_path / "destination" / bot.bot_key
    assert (moved / "changed.txt").read_text() == "新内容"
    assert (moved / "added.txt").read_text() == "源上新加的"
    assert (moved / "same.txt").read_text() == "没变"
    assert not (moved / "stale.txt").exists()
    # 基准自己的依赖目录与 .env 还在（整包复制会把它们连目录一起换掉）。
    assert (moved / "node_modules/dep.js").exists() and (moved / ".env").exists()
    assert not list((tmp_path / "destination").glob(".coreman-transfer-*"))
    assert not list((tmp_path / "source").glob(".coreman-transfer-*"))
    info = agents[target.id].dispatch(
        {"type": "workspace-info", "working_dir": str(moved), "bot_id": str(bot.id)}
    )
    assert info["owned"] is True and info["partial"] is False


@pytest.mark.parametrize("why", ["setting-off", "no-setting", "old-target", "old-source"])
async def test_delta_sync_is_not_used_without_the_setting_or_the_capability(
    client, db_session, monkeypatch, tmp_path, why
):
    """开关关着（默认）、或任一端节点不报 workspace_delta：发给节点的命令和今天完全一样。"""
    from coreman.core.bots import workspace_transfer

    setting = {"setting-off": "off", "no-setting": None}.get(why, "on")
    bot, old, target, agents, seen = await _delta_agents(
        db_session, tmp_path, monkeypatch, setting=setting
    )
    stale = target.id if why == "old-target" else old.id if why == "old-source" else None
    real = workspace_transfer.call_agent

    async def call(relay, cipher, operation, payload=None):
        result = await real(relay, cipher, operation, payload)
        if operation == "ping" and relay.id == stale:
            result = {k: v for k, v in result.items() if k != "workspace_delta"}
        return result

    monkeypatch.setattr(workspace_transfer, "call_agent", call)
    monkeypatch.setattr(memory_transfer, "call_agent", call)
    response = await _copy_switch(client, db_session, bot, target)
    assert response.status_code == 200, response.text
    expected = list(FULL_COPY_CALLS)
    if why == "old-source":
        # 开关开着、目标支持：要先问源节点一次才知道它不支持，多的只有复制之前的这一条 ping。
        at = [operation for operation, _, _ in expected].index("workspace-export")
        expected.insert(at, ("ping", (), {}))
    # 操作、顺序、每次带的字段与参数都和今天一样。
    assert _call_shapes(seen, bot, tmp_path) == expected
    moved = tmp_path / "destination" / bot.bot_key
    assert (moved / "changed.txt").read_text() == "新内容"
    # 整目录替换：基准上不随迁移的东西没了，和今天一样。
    assert not (moved / "node_modules").exists() and not (moved / ".env").exists()


async def test_delta_sync_needs_a_baseline_on_the_target(client, db_session, monkeypatch, tmp_path):
    """目标目录是空的（第一次换到这台）：没有可比的基准，照旧整包复制。"""
    import shutil

    bot, old, target, agents, seen = await _delta_agents(db_session, tmp_path, monkeypatch)
    shutil.rmtree(tmp_path / "destination" / bot.bot_key)
    response = await _copy_switch(client, db_session, bot, target)
    assert response.status_code == 200, response.text
    operations = [op for op, _ in seen]
    assert "workspace-delta" not in operations and "workspace-finish" in operations
    assert not any("delta" in p for _, p in seen)
    assert (tmp_path / "destination" / bot.bot_key / "added.txt").exists()


@pytest.mark.parametrize("step", ["export", "plan", "pack", "apply", "garbled-plan"])
async def test_delta_sync_failure_falls_back_to_the_full_copy(
    client, db_session, monkeypatch, tmp_path, step
):
    """增量这一遍哪一步没做成都一样：同一次切换里改走整包复制，结果与今天的整包复制相同。"""
    from coreman.core.bots import workspace_transfer

    bot, old, target, agents, seen = await _delta_agents(db_session, tmp_path, monkeypatch)
    real = workspace_transfer.call_agent
    broke = []

    async def call(relay, cipher, operation, payload=None):
        payload = payload or {}
        hit = payload.get("delta") is True and (
            (step == "export" and operation == "workspace-export")
            or (step == "pack" and operation == "workspace-pack" and payload["action"] == "create")
            or (step in ("plan", "apply") and payload.get("action") == step)
        )
        if hit:
            seen.append((operation, payload))
            broke.append(operation)
            raise workspace_transfer.AgentError(
                "Agent 未完成操作", code="operation_failed", detail="迁移文件不完整或校验失败"
            )
        result = await real(relay, cipher, operation, payload)
        if step == "garbled-plan" and payload.get("action") == "plan":
            broke.append(operation)
            return {**result, "need": "everything"}
        return result

    monkeypatch.setattr(workspace_transfer, "call_agent", call)
    monkeypatch.setattr(memory_transfer, "call_agent", call)
    response = await _copy_switch(client, db_session, bot, target)
    assert response.status_code == 200, response.text
    assert len(broke) == 1
    operations = [op for op, _ in seen]
    assert operations.index(broke[0]) < operations.index("workspace-finish")
    # 没做完的那一遍留下的暂存目录让目标节点删掉了。
    assert ("workspace-delta", "abort") in _workspace_steps(seen)
    # 改走的整包复制和开关关着时一样：没有任何增量的字段。
    after = seen[operations.index("workspace-import") :]
    assert not any({"delta", "tolerant", "final"} & set(p) for _, p in after)
    await db_session.refresh(bot)
    assert bot.relay_server_id == target.id and bot.workspace_state == "ready"
    moved = tmp_path / "destination" / bot.bot_key
    assert (moved / "changed.txt").read_text() == "新内容" and not (moved / "stale.txt").exists()
    # 目标目录被整个换掉：增量做到一半留下的东西不会被当成好的副本。
    assert not (moved / "node_modules").exists() and not (moved / ".env").exists()
    info = agents[target.id].dispatch(
        {"type": "workspace-info", "working_dir": str(moved), "bot_id": str(bot.id)}
    )
    assert info["partial"] is False
    assert not list((tmp_path / "destination").glob(".coreman-transfer-*"))


async def test_half_applied_delta_pass_is_replaced_by_the_full_copy(
    client, db_session, monkeypatch, tmp_path
):
    """落位做到一半节点断了（目标目录已经半新半旧、标着 partial）：整包复制照样把它整个换掉。"""
    from coreman.core.bots import workspace_transfer

    bot, old, target, agents, seen = await _delta_agents(db_session, tmp_path, monkeypatch)
    moved = tmp_path / "destination" / bot.bot_key
    marker = moved / ".coreman-workspace.json"
    real = workspace_transfer.call_agent

    async def call(relay, cipher, operation, payload=None):
        payload = payload or {}
        if operation == "workspace-delta" and payload.get("action") == "apply":
            seen.append((operation, payload))
            (moved / "changed.txt").write_text("写了一半")
            marker.write_text(
                json.dumps({**json.loads(marker.read_text()), "syncing": payload["transfer_id"]})
            )
            raise workspace_transfer.AgentError("Agent 连接失败（ReadTimeout）")
        return await real(relay, cipher, operation, payload)

    monkeypatch.setattr(workspace_transfer, "call_agent", call)
    monkeypatch.setattr(memory_transfer, "call_agent", call)
    response = await _copy_switch(client, db_session, bot, target)
    assert response.status_code == 200, response.text
    steps = _workspace_steps(seen)
    assert steps.index(("workspace-delta", "apply")) < steps.index(("workspace-finish", None))
    assert (moved / "changed.txt").read_text() == "新内容" and not (moved / "stale.txt").exists()
    assert not (moved / "node_modules").exists()
    assert "syncing" not in json.loads(marker.read_text())


async def test_delta_sync_pulls_directly_between_nodes_in_the_same_zone(
    client, db_session, monkeypatch, tmp_path
):
    bot, old, target, agents, seen = await _delta_agents(db_session, tmp_path, monkeypatch)
    nodes = _direct(monkeypatch, tmp_path, agents, ["office", "office"])
    try:
        response = await _copy_switch(client, db_session, bot, target)
    finally:
        for node in nodes:
            node.close()
    assert response.status_code == 200, response.text
    steps = _workspace_steps(seen)
    assert ("workspace-unpack", "fetch") in steps and ("workspace-delta", "apply") in steps
    assert ("workspace-pack", "read") not in steps and ("workspace-finish", None) not in steps
    export = next(p for op, p in seen if op == "workspace-export")
    assert export["limits"] == "direct" and export["delta"] is True
    assert (tmp_path / "destination" / bot.bot_key / "changed.txt").read_text() == "新内容"


async def test_delta_sync_carries_the_session_mirror_like_the_full_copy(
    client, db_session, monkeypatch, tmp_path
):
    """会话状态镜像开着：.coreman-state/ 随这一遍到目标，每一步都带参数；目标上过期的镜像不留；
    镜像到了、两端都认可的会话不再逐个搬。"""
    from coreman.core.chat import sessions
    from runtime_daemon import state_mirror as node_mirror

    bot, old, target, agents, seen = await _delta_agents(db_session, tmp_path, monkeypatch)
    calls: list = []
    _record_relays(monkeypatch, calls)
    sid = await _mirrored_claude_session(db_session, bot, agents[old.id])
    await _turn_on_state_mirror(db_session)
    moved = tmp_path / "destination" / bot.bot_key
    stale = moved / ".coreman-state/claude/22222222-2222-4222-8222-222222222222"
    stale.mkdir(parents=True)
    (stale / "manifest.json").write_text("{}")
    seen.clear()
    calls.clear()
    response = await _copy_switch(client, db_session, bot, target)
    assert response.status_code == 200, response.text
    await db_session.refresh(bot)
    steps = [p for op, p in seen if op.startswith("workspace-") and op != "workspace-info"]
    steps = [p for p in steps if "delta" in p]
    # 增量这一遍的每一步都带着这个参数，两端节点才放行镜像目录。
    assert len(steps) >= 6 and all(p.get("state_mirror") is True for p in steps)
    assert (moved / ".coreman-state/claude" / sid / "manifest.json").exists()
    assert not stale.exists()
    operations = [op for op, _ in seen]
    assert "workspace-finish" not in operations
    assert "session-export" not in operations and "session-import" not in operations
    # 先问源节点，再问目标节点，都在文件落位之后。
    asked = [relay for op, _, relay in calls if op == "session-mirror-status"]
    assert asked == [old.id, target.id]
    assert operations.index("session-mirror-status") > max(
        i for i, (op, p) in enumerate(seen) if op == "workspace-delta" and p["action"] == "apply"
    )
    (row,) = await sessions.list_for_bot(db_session, bot.id)
    await db_session.refresh(row)
    assert str(row.relay_session_id) == sid and str(row.inherited_from) == sid
    # 目标上的下一轮开始前，会话从带过来的镜像恢复。
    assert node_mirror.restore(agents[target.id], bot.working_dir, sid) == "restored"


async def test_a_pass_that_is_not_the_last_never_carries_the_mirror(
    db_session, monkeypatch, tmp_path
):
    """镜像只随最后一遍走：不是最后一遍的，调用方要了也不带（那时会话还可能在被重写）。"""
    from coreman.core.bots import workspace_delta, workspace_transfer

    bot, old, target, agents, seen = await _delta_agents(db_session, tmp_path, monkeypatch)
    await _mirrored_claude_session(db_session, bot, agents[old.id])
    moved = tmp_path / "destination" / bot.bot_key
    pings = [await workspace_transfer.call_agent(relay, None, "ping") for relay in (old, target)]
    assert all(ping["workspace_state"] == 1 for ping in pings)
    seen.clear()
    result = await workspace_delta.run_pass(
        bot,
        old,
        target,
        str(moved),
        None,
        transfer_id=str(uuid.uuid4()),
        source_ping=pings[0],
        target_ping=pings[1],
        final=False,
        with_state=True,
    )
    assert result.mirrors == frozenset() and result.files == 2
    assert not any("state_mirror" in p for _, p in seen)
    assert all(p.get("tolerant") is True for op, p in seen if op.startswith("workspace-"))
    assert not (moved / ".coreman-state").exists()


async def test_stale_mirror_on_the_target_is_cleared_even_when_no_mirror_travels(
    client, db_session, monkeypatch, tmp_path
):
    """镜像开关关着：增量同步也不留目标上次的镜像（整包复制会把它连目录一起换掉），会话照旧逐个搬。"""
    bot, old, target, agents, seen = await _delta_agents(db_session, tmp_path, monkeypatch)
    sid = await _mirrored_claude_session(db_session, bot, agents[old.id])
    moved = tmp_path / "destination" / bot.bot_key
    stale = moved / ".coreman-state/claude" / sid
    stale.mkdir(parents=True)
    (stale / "manifest.json").write_text("{}")
    seen.clear()
    response = await _copy_switch(client, db_session, bot, target)
    assert response.status_code == 200, response.text
    assert not any("state_mirror" in p for _, p in seen)
    assert not (moved / ".coreman-state").exists()
    operations = [op for op, _ in seen]
    assert "session-mirror-status" not in operations and "session-import" in operations
    await db_session.refresh(bot)
    assert (agents[target.id].claude_project_dir(bot.working_dir) / f"{sid}.jsonl").exists()


async def test_delta_sync_retries_without_the_mirror_when_it_changes_while_packing(
    client, db_session, monkeypatch, tmp_path
):
    """与整包复制同一条规则：带着镜像打包时节点报「源文件在复制时发生变化」，不带镜像重来一遍；
    重来的仍是增量，镜像没到目标，会话照旧逐个搬。"""
    from coreman.core.bots import workspace_transfer

    bot, old, target, agents, seen = await _delta_agents(db_session, tmp_path, monkeypatch)
    sid = await _mirrored_claude_session(db_session, bot, agents[old.id])
    await _turn_on_state_mirror(db_session)
    real = workspace_transfer.call_agent
    raised: list[bool] = []

    async def call(relay, cipher, operation, payload=None):
        if (
            operation == "workspace-pack"
            and (payload or {}).get("action") == "create"
            and (payload or {}).get("state_mirror") is True
        ):
            seen.append((operation, payload))
            raised.append(True)
            raise workspace_transfer.AgentError(
                "Agent 未完成操作",
                code="operation_failed",
                detail="源文件在复制时发生变化，请重试",
            )
        return await real(relay, cipher, operation, payload)

    monkeypatch.setattr(workspace_transfer, "call_agent", call)
    monkeypatch.setattr(memory_transfer, "call_agent", call)
    seen.clear()
    response = await _copy_switch(client, db_session, bot, target)
    assert response.status_code == 200, response.text
    assert raised == [True]
    exports = [p for op, p in seen if op == "workspace-export"]
    assert [p.get("delta") for p in exports] == [True, True]
    assert exports[0].get("state_mirror") is True and "state_mirror" not in exports[1]
    second = [i for i, (op, _) in enumerate(seen) if op == "workspace-export"][1]
    after = seen[second:]
    assert not any("state_mirror" in p for _, p in after)
    operations = [op for op, _ in after]
    assert "workspace-finish" not in operations and "workspace-delta" in operations
    # 两遍用的是不同的迁移标识，前一遍的暂存目录让目标节点删掉了。
    plans = [
        p["transfer_id"] for op, p in seen if op == "workspace-delta" and p["action"] == "plan"
    ]
    assert len(set(plans)) == 2
    assert ("workspace-delta", "abort") in _workspace_steps(seen[:second])
    assert "session-mirror-status" not in operations and "session-import" in operations
    moved = tmp_path / "destination" / bot.bot_key
    assert not (moved / ".coreman-state").exists()
    await db_session.refresh(bot)
    assert (agents[target.id].claude_project_dir(bot.working_dir) / f"{sid}.jsonl").exists()


async def test_other_pack_failures_fall_back_to_the_full_copy_with_its_own_mirror_rule(
    client, db_session, monkeypatch, tmp_path
):
    """别的打包失败不重试增量：改走整包复制（镜像照整包复制的规矩带）。"""
    from coreman.core.bots import workspace_transfer

    bot, old, target, agents, seen = await _delta_agents(db_session, tmp_path, monkeypatch)
    sid = await _mirrored_claude_session(db_session, bot, agents[old.id])
    await _turn_on_state_mirror(db_session)
    real = workspace_transfer.call_agent

    async def call(relay, cipher, operation, payload=None):
        payload = payload or {}
        if operation == "workspace-pack" and payload.get("delta") and payload["action"] == "create":
            raise workspace_transfer.AgentError(
                "Agent 未完成操作", code="operation_failed", detail="迁移超过大小限制"
            )
        return await real(relay, cipher, operation, payload)

    monkeypatch.setattr(workspace_transfer, "call_agent", call)
    monkeypatch.setattr(memory_transfer, "call_agent", call)
    seen.clear()
    response = await _copy_switch(client, db_session, bot, target)
    assert response.status_code == 200, response.text
    exports = [p for op, p in seen if op == "workspace-export"]
    assert [p.get("delta") for p in exports] == [True, None]
    assert exports[1].get("state_mirror") is True
    operations = [op for op, _ in seen]
    assert "workspace-finish" in operations and "session-export" not in operations
    moved = tmp_path / "destination" / bot.bot_key
    assert (moved / ".coreman-state/claude" / sid / "manifest.json").exists()


async def test_assistant_switch_ignores_delta_sync(client, db_session, tmp_path, monkeypatch):
    """个人助理换运行时不带目录内容：开关开着也一样，不出清单、不比对。"""
    from coreman.core.db.models import Setting

    bot, _, target, agents, seen = await _assistant_agents(
        client, db_session, tmp_path, monkeypatch
    )
    db_session.add(Setting(key="workspace_delta_sync", value="on"))
    await db_session.commit()
    response = await _switch(client, bot, target)
    assert response.status_code == 200, response.text
    operations = {op for op, _ in seen}
    assert not operations & {"workspace-export", "workspace-delta", "workspace-skills"}


async def test_existing_mode_refuses_a_directory_left_half_synced(
    client, db_session, monkeypatch, tmp_path
):
    """「使用已有目录」要的是员工上次留下的样子：被没收尾的增量同步动过的目录不能直接用。"""
    bot, old, target, agents, seen = await _delta_agents(db_session, tmp_path, monkeypatch)
    source, moved = tmp_path / "source" / bot.bot_key, tmp_path / "destination" / bot.bot_key
    base = {"bot_id": str(bot.id), "delta": True}
    (source / "latest").symlink_to("same.txt")
    export = agents[old.id].dispatch(
        {"type": "workspace-export", "working_dir": str(source), **base}
    )
    here = {
        "type": "workspace-delta",
        "working_dir": str(moved),
        "transfer_id": str(uuid.uuid4()),
        **base,
    }
    # 一遍预同步只落了一个链接（文件没传到，宽容模式下跳过）之后切换被取消：目录标着同步到一半。
    agents[target.id].dispatch({**here, "action": "plan", "manifest": export["manifest"]})
    agents[target.id].dispatch({**here, "action": "apply", "tolerant": True})
    assert (moved / "latest").is_symlink() and (moved / "changed.txt").read_text() == "旧内容"
    info = agents[target.id].dispatch(
        {"type": "workspace-info", "working_dir": str(moved), "bot_id": str(bot.id)}
    )
    assert info["partial"] is True
    await login_existing(client, db_session, await db_session.get(User, bot.created_by))
    response = await _switch(client, bot, target, workspace_mode="existing")
    assert response.status_code == 409, response.text
    assert "增量同步" in response.json()["message"]
    await db_session.refresh(bot)
    assert bot.relay_server_id == old.id and bot.workspace_state == "ready"
    # 复制当前文件仍然可以（增量或整包都会把它补齐），做完目录不再是半截的。
    response = await _copy_switch(client, db_session, bot, target)
    assert response.status_code == 200, response.text
    assert (moved / "added.txt").exists() and not (moved / "stale.txt").exists()
    info = agents[target.id].dispatch(
        {"type": "workspace-info", "working_dir": str(moved), "bot_id": str(bot.id)}
    )
    assert info["partial"] is False


@pytest.mark.parametrize("ending", ["done", "fallback", "failed"])
async def test_estimate_never_outlives_the_pass_it_was_made_for(
    db_engine, client, db_session, monkeypatch, tmp_path, ending
):
    """预计时间只在它估的那一遍进行时有：换成了、改走整包复制、切换失败，都撤掉。"""
    from coreman.core.bots import workspace_delta, workspace_transfer
    from coreman.core.db.models import Bot
    from coreman.core.db.session import make_session_factory

    bot, old, target, agents, seen = await _delta_agents(db_session, tmp_path, monkeypatch)
    # 真的估计要有预同步的样本（任务 6）；这里直接给一个，只看它什么时候被撤掉。
    monkeypatch.setattr(workspace_delta, "estimate_seconds", lambda pending, sample: 30)
    real = workspace_transfer.call_agent
    factory = make_session_factory(db_engine)
    estimates: dict[str, object] = {}

    async def estimate():
        async with factory() as other:
            return (await other.get(Bot, bot.id)).workspace_eta

    async def call(relay, cipher, operation, payload=None):
        payload = payload or {}
        if operation == "workspace-delta" and payload.get("action") == "apply":
            estimates["pass"] = await estimate()
            if ending == "fallback":
                raise workspace_transfer.AgentError("Agent 连接失败（ReadTimeout）")
        if operation == "workspace-import":
            estimates["full-copy"] = await estimate()
        if operation == "ping" and ending == "failed" and "pass" in estimates:
            # 文件同步完了，之后部署记忆时节点连不上：这次切换失败。
            raise workspace_transfer.AgentError("Agent 连接失败（ReadTimeout）")
        return await real(relay, cipher, operation, payload)

    monkeypatch.setattr(workspace_transfer, "call_agent", call)
    monkeypatch.setattr(memory_transfer, "call_agent", call)
    response = await _copy_switch(client, db_session, bot, target)
    assert (response.status_code == 200) is (ending != "failed"), response.text
    assert estimates["pass"] is not None
    if ending == "fallback":
        assert estimates["full-copy"] is None
    await db_session.refresh(bot)
    assert bot.workspace_state == "ready" and bot.workspace_eta is None
    assert bot.relay_server_id == (old.id if ending == "failed" else target.id)


async def test_estimate_is_withdrawn_when_the_switch_job_is_lost(db_session):
    from coreman.core.bots import workspace_transfer

    bot, old, _ = await seed_bot(db_session)
    bot.workspace_state, bot.workspace_operation_id = "migrating", uuid.uuid4()
    bot.workspace_eta = utcnow() + timedelta(seconds=90)
    await db_session.commit()
    assert await workspace_transfer.release_fence(db_session, bot.id, "切换中断，请重试") is True
    await db_session.commit()
    await db_session.refresh(bot)
    assert bot.workspace_state == "ready" and bot.workspace_eta is None


async def test_delta_switch_fetches_a_session_still_held_by_an_earlier_instance(
    db_session, monkeypatch, tmp_path
):
    """只改绑定之后还没接过来的会话（原生记录在更早的实例上），再换到第三台时文件走的是增量：
    搬会话那一步原样照做——不从正要离开的实例导出它（那里至多是一份更旧的副本），从记号里的
    实例取、留着这个会话、去掉记号。"""
    from coreman.core.bots import switch_relay as domain
    from coreman.core.bots import workspace_transfer
    from coreman.core.db.models import Setting

    bot, old, target, agents, seen, plain, actor = await _rebound_then(
        db_session, tmp_path, monkeypatch
    )
    await _stale_copy_on(agents, target, bot, plain)
    source_dir = bot.working_dir
    third = await _third_node(db_session, tmp_path, agents)
    # 第三台上有本员工上次留下的副本，增量同步开着。
    baseline = tmp_path / "third" / bot.bot_key
    agents[third.id].dispatch(
        {"type": "workspace-init", "working_dir": str(baseline), "bot_id": str(bot.id)}
    )
    (baseline / "stale.txt").write_text("源上已经删了")
    (Path(source_dir) / "added.txt").write_text("源上新加的")
    db_session.add(Setting(key="workspace_delta_sync", value="on"))
    await db_session.commit()
    original = workspace_transfer.call_agent
    exported: list[tuple[uuid.UUID, int]] = []

    async def noting(relay, cipher, operation, payload=None):
        if operation == "session-export" and plain in (payload or {}).get("sessions", []):
            exported.append((relay.id, len(seen)))
        return await original(relay, cipher, operation, payload)

    monkeypatch.setattr(workspace_transfer, "call_agent", noting)
    seen.clear()

    result = await domain.switch_relay(
        db_session, bot=bot, target=third, model=None, actor=actor, member_ids=set(), ip=None
    )
    await db_session.commit()

    assert result.rebind is False
    await db_session.refresh(bot)
    assert bot.relay_server_id == third.id and bot.working_dir == str(baseline)
    # 文件走的是增量，不是整包。
    steps = _workspace_steps(seen)
    assert ("workspace-delta", "apply") in steps and ("workspace-finish", None) not in steps
    assert (baseline / "added.txt").exists() and not (baseline / "stale.txt").exists()
    # 这个会话只导出了一次：从原生记录所在的 old，在文件落位之后；正要离开的 target 上那份
    # 旧的没被导出。
    ((holder, at),) = exported
    assert holder == old.id
    assert at > max(i for i, (op, _) in enumerate(seen) if op == "workspace-delta")
    copied = agents[third.id].claude_project_dir(bot.working_dir) / f"{plain}.jsonl"
    assert copied.read_text() == NEWEST
    # 留着原来的会话、原生续，记号去掉了。
    rows = await _sessions_by_key(db_session, bot)
    assert str(rows["u2"].relay_session_id) == plain and rows["u2"].lineage == []
    assert str(rows["u2"].inherited_from) == plain
    assert await _raw_note_is_null(db_session, bot, "u2") is True
```

`FULL_COPY_CALLS` 是开关关着时今天的原样：写计划时在第 3b 期建成之后、没有本任务改动的代码上实际跑出来的（操作、顺序、每次调用带的字段，以及动作、目录、清单里的路径这些不随运行变的参数）。实现时这条用例在 `[setting-off]` 上对不上的话，说明基线又变了：先在**没有本任务改动**的代码上跑一次，把常量改成那时的实际值，再开始实现——它要钉住的是「本任务前后一致」。

- [ ] **Step 5: 跑测试确认失败**

Run: `uv run pytest tests/unit/test_workspace_delta.py tests/unit/test_agent_client.py tests/unit/test_settings_schema.py tests/api/test_settings.py tests/api/test_workspace_migration.py -q -k "delta or settings or patch or mirror_on_the_target or half or pack_failures or estimate or not_the_last"`
Expected: 39 failed, 24 passed（选中的 63 条里有这些文件原有的用例）。本任务新加的用例里这时就 PASS 的钉住的是今天的结果，改完之后必须仍然 PASS：`test_delta_sync_is_not_used_without_the_setting_or_the_capability` 的 `[setting-off]`、`[no-setting]`、`[old-target]`，`test_delta_sync_needs_a_baseline_on_the_target`，`test_assistant_switch_ignores_delta_sync`，`test_stale_mirror_on_the_target_is_cleared_even_when_no_mirror_travels`，`test_delta_sync_operations_get_the_time_they_need` 里两组 130 秒的 `workspace-export`。失败的 39 条：

- `test_workspace_delta.py` 全部 13 条：`ModuleNotFoundError: No module named 'coreman.core.bots.workspace_delta'`（纯判断的）、`KeyError: 'workspace_delta_sync'`、`KeyError: 'workspace_delta_v1'`。
- `test_agent_client.py` 5 条：名单里没有这两个操作（`AssertionError`）；`AgentError: 实例未启用、未绑定运行时节点或操作不支持`（`workspace-delta`、`workspace-skills` 发不出去）；带 `delta` 的 `workspace-export` 是 `assert 130 == 950`。
- 设置 2 条：集合断言多出 `workspace_delta_sync`；接口返回里没有这个键。
- `test_workspace_migration.py` 19 条：要用新模块的是 `ImportError: cannot import name 'workspace_delta' from 'coreman.core.bots'`；其余的换运行时照旧整包复制，断言在调用序列上失败（没有 `workspace-delta`：`assert [...] == [...]`、`assert 0 == 1`、`ValueError: ... is not in list`）；`[old-source]` 是序列里少一条 `ping`；`test_existing_mode_refuses_a_directory_left_half_synced` 是 `assert 200 == 409`；`test_estimate_is_withdrawn_when_the_switch_job_is_lost` 是预计时间还留着（模型上还没有这一列，赋的值只在内存里）。

- [ ] **Step 6: 迁移与模型**

先确认编号：`ls migrations/versions | tail -3` 和 `git ls-tree --name-only origin/main migrations/versions/ | tail -3`。写计划时最新的是 `0146`（第 3b 期的 `chat_sessions.rebound_from`，主干合进来之后的编号），所以下面用 `0147`；被占了就取下一个空号，文件名、`revision`、`down_revision` 三处一起换。新建 `migrations/versions/0147_bot_workspace_eta.py`：

```python
"""`bots.workspace_eta`: when a runtime switch in progress is expected to finish. Set once the
second (fenced) pass of an incremental workspace sync knows how much is left to transfer; the
gateway uses it to tell people roughly how long their queued message will wait.

Additive only: the previous version never reads the column.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0147"
down_revision = "0146"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.add_column("bots", sa.Column("workspace_eta", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column("bots", "workspace_eta")
```

`coreman/core/db/models/bots.py`：

把

```python
    workspace_target_relay_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    workspace_target_dir: Mapped[str | None] = mapped_column(Text)
```

改成：

```python
    workspace_target_relay_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    workspace_target_dir: Mapped[str | None] = mapped_column(Text)
    # 换运行时估计什么时候换好（增量同步第二遍开始后才有）；网关据此在提示里说大约还要多久。
    workspace_eta: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
```

- [ ] **Step 7: 设置项、心跳能力位、节点命令白名单**

`coreman/core/settings_schema.py`（两处）：

把

```python
    "session_state_mirror": "off",
    # 提示词段落：默认值由 CoreMan 提供，管理台可逐段覆盖。
```

改成：

```python
    "session_state_mirror": "off",
    # 换运行时的增量同步：目标节点留着上次的副本当基准，只传有变化的文件；管理台发起的切换分两遍
    # （第一遍员工照常工作）。要先在一对节点上人工验证过（见
    # docs/features/runtime-auto-switch.md）再开。
    "workspace_delta_sync": "off",
    # 提示词段落：默认值由 CoreMan 提供，管理台可逐段覆盖。
```

把

```python
    session_state_mirror: Literal["off", "on"] | None = None
```

改成：

```python
    session_state_mirror: Literal["off", "on"] | None = None
    workspace_delta_sync: Literal["off", "on"] | None = None
```

`coreman/api/routers/runtime_protocol.py` 的 `Capability`（没列在这个模型里的键会在心跳入库时被丢掉）：

把

```python
    state_mirror_v1: StrictBool = False
    seats: list[SeatState] = Field(default_factory=list, max_length=21)
```

改成：

```python
    state_mirror_v1: StrictBool = False
    # 守护进程换运行时可以只收有变化的文件（见 runtime_daemon/delta.py）。旧节点没有，
    # 平台对它照旧整包复制。
    workspace_delta_v1: StrictBool = False
    seats: list[SeatState] = Field(default_factory=list, max_length=21)
```

`coreman/core/relay/agent_client.py`（四处）。允许的操作：

把

```python
    "workspace-git-diff",
    "workspace-probe",
    # 个人助理停用或换走之后删它的工作目录（只有助理专用实例接）。
```

改成：

```python
    "workspace-git-diff",
    "workspace-probe",
    # 增量同步（节点 ping 报 workspace_delta 才发）：目标比对并就地落位；换机后查技能文件在不在。
    "workspace-delta",
    "workspace-skills",
    # 个人助理停用或换走之后删它的工作目录（只有助理专用实例接）。
```

慢操作，以及响应可能很大的操作：

把

```python
    "workspace-clone",
    "workspace-pack",
    "workspace-unpack",
}
```

改成：

```python
    "workspace-clone",
    "workspace-pack",
    "workspace-unpack",
    # 增量同步：比对要给目标目录里没缓存过的文件算哈希，落位要逐个核对收到的文件。
    "workspace-delta",
}

# 响应可能很大的操作：换机清单最多 20 万条（局域网直连），增量同步的比对结果是其中要传的路径；
# 其他操作的响应都很小。控制通道单次响应上限 128MB。
LARGE_RESPONSES = {"workspace-export", "workspace-delta"}
```

`call_agent` 里的超时与上限：

把

```python
    timeout = 950 if operation in SLOW_OPERATIONS else 130
    # 换机清单最多 20 万条（局域网直连），其他操作的响应都很小；控制通道单次响应上限 128MB。
    limit = 120 * 1024 * 1024 if operation == "workspace-export" else 4 * 1024 * 1024
```

改成：

```python
    # 增量同步的清单要给 .git 在内的每个文件算哈希（整包复制时可克隆的仓库不用算），按慢操作等。
    slow = operation in SLOW_OPERATIONS or (
        operation == "workspace-export" and (payload or {}).get("delta") is True
    )
    timeout = 950 if slow else 130
    limit = 120 * 1024 * 1024 if operation in LARGE_RESPONSES else 4 * 1024 * 1024
```

- [ ] **Step 8: 编排模块**

新建 `coreman/core/bots/workspace_delta.py`：

```python
"""换运行时的增量同步（平台一侧的编排）。

员工换走之后，原来那台节点上的工作目录原样留着。再换回去时它就是基准：源节点出清单，目标节点
拿清单跟自己那份比，只有新增和变了的文件经现有的整包通道传过去，源上已经没有的由目标删掉
（节点一侧见 runtime_daemon/delta.py）。

设置项 `workspace_delta_sync` 为 `on`、两端节点 `ping` 都报 `workspace_delta`、目标目录里已经
有本员工的副本，三样都满足才走这条路；否则、或者中途任何一步没做成，照旧整包复制
（workspace_transfer.copy_files）——它把目标目录整个换掉，增量做到一半留下的东西不碍事。
个人助理不走（它的目录在沙箱里，换运行时本来就不带内容）。

对节点的调用一律经 `transfer.node_call`（它调的是 workspace_transfer 模块里 `call_agent` 那个
名字），不在这里另外导入 `call_agent`：测试替换那一个名字就接管全部节点调用。
"""

from __future__ import annotations

import contextlib
import math
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.assistants.records import is_assistant
from coreman.core.bots import workspace_transfer as transfer
from coreman.core.crypto import Cipher
from coreman.core.db.models import Bot, RelayServer, Setting
from coreman.core.errors import ApiError
from coreman.core.logging import get_logger
from coreman.core.relay.agent_client import AgentError
from coreman.core.timeutils import utcnow

log = get_logger(__name__)

SETTING_KEY = "workspace_delta_sync"
# 节点 ping 里的能力位（换机时现问，按实例）；心跳里对应的是 workspace_delta_v1。
PING_CAPABILITY = "workspace_delta"
RUNTIME_CAPABILITY = "workspace_delta_v1"
# 第一遍至少传了这么多，测出来的速度才拿来估第二遍。
MIN_SAMPLE_BYTES = 256 * 1024
# 文件之外的收尾（部署记忆、会话、改绑定）估这么多秒；估出来的数按 5 秒取整。
ETA_OVERHEAD_SECONDS = 10
ETA_STEP = 5


def clock() -> float:
    """一遍同步各段的计时（time.monotonic()）：测试替换它就能拨钟，不动整个进程的时钟。"""
    return time.monotonic()


@dataclass(frozen=True)
class Pass:
    """一遍同步的结果。"""

    files: int  # 传了几项（文件与链接）
    size: int  # 其中文件的总字节数
    removed: int  # 目标上删了几项
    skipped: int  # 预同步时途中变了、留给第二遍的
    seconds: float  # 整遍用时
    transfer_seconds: float  # 其中打包与传输用时
    mirrors: frozenset[tuple[str, str]]  # 会话状态镜像随这一遍到了目标的会话（后端, 会话 id）


async def enabled(session: AsyncSession) -> bool:
    """全平台开关，直接读库：换运行时是低频流程，改了立刻生效。"""
    row = await session.get(Setting, SETTING_KEY, populate_existing=True)
    return row is not None and row.value == "on"


def supported(source: dict[str, Any], target: dict[str, Any]) -> bool:
    """两端节点都能增量同步（要传的文件走整包通道，所以也都要能整包传）。"""
    return all(
        ping.get(PING_CAPABILITY) == 1 and bool(ping.get("workspace_pack"))
        for ping in (source, target)
    )


def estimate_seconds(pending: int, sample: Pass | None) -> int | None:
    """第二遍大约还要多久：按第一遍测出来的速度估。第一遍没做、或传得太少测不准时返回 None。"""
    if sample is None or sample.size < MIN_SAMPLE_BYTES or sample.transfer_seconds <= 0:
        return None
    seconds = pending / (sample.size / sample.transfer_seconds) + ETA_OVERHEAD_SECONDS
    return max(ETA_STEP, math.ceil(seconds / ETA_STEP) * ETA_STEP)


async def run_pass(
    bot: Bot,
    source: RelayServer,
    target: RelayServer,
    directory: str,
    cipher: Cipher | None,
    *,
    transfer_id: str,
    source_ping: dict[str, Any],
    target_ping: dict[str, Any],
    final: bool,
    with_state: bool,
    planned: Callable[[int, int], Awaitable[None]] | None = None,
) -> Pass:
    """一遍同步：源出清单 → 目标比对 → 只传有变化的 → 目标就地落位。

    `final=False` 是预同步：员工还在改文件，打包途中变了的跳过不算失败。`final=True` 是隔离之后
    那一遍：任何文件对不上都失败，做完目标写标记、整理指令文件、修好 worktree 的路径。
    `planned(字节数, 项数)` 在算出要传多少之后、开始传之前调用。

    会话状态镜像只随最后一遍走（那时手上的轮次都结束了，没有谁还会改它），而且要两端都报
    `workspace_state`：这一遍的每一步都带 `state_mirror`，源节点照整包复制的规矩挑会话镜像。
    带着镜像打包时节点报「源文件在复制时发生变化」，抛 `transfer.MirrorChanged`。
    """
    started = clock()
    src: dict[str, Any] = {"working_dir": bot.working_dir, "bot_id": str(bot.id), "delta": True}
    dst: dict[str, Any] = {
        "working_dir": directory,
        "bot_id": str(bot.id),
        "transfer_id": transfer_id,
        "delta": True,
    }
    route = transfer.direct_route(source_ping, target_ping)
    if route is not None:
        src["limits"] = dst["limits"] = "direct"
    state = bool(
        final
        and with_state
        and source_ping.get("workspace_state")
        and target_ping.get("workspace_state")
    )
    if state:
        src["state_mirror"] = dst["state_mirror"] = True
    if not final:
        src["tolerant"] = dst["tolerant"] = True
    chunk_size = min(
        int(source_ping.get("workspace_chunk") or transfer.CHUNK_SIZE),
        int(target_ping.get("workspace_chunk") or transfer.CHUNK_SIZE),
        transfer.MAX_CHUNK,
    )
    export = await transfer.node_call(source, cipher, "workspace-export", src)
    manifest = export.get("manifest")
    limit = transfer.DIRECT_MAX_FILES if route else transfer.MAX_FILES
    if not isinstance(manifest, list) or len(manifest) > limit:
        raise ApiError(502, 502, "源文件清单无效")
    plan = await transfer.node_call(
        target,
        cipher,
        "workspace-delta",
        {**dst, "action": "plan", "final": final, "manifest": manifest},
    )
    wanted = plan.get("need")
    if not isinstance(wanted, list):
        raise ApiError(502, 502, "目标节点的比对结果无效")
    names = set(wanted)
    need = [entry for entry in manifest if entry["path"] in names]
    if len(need) != len(names):
        # 目标要的东西不在源清单里：比对结果不可信，这一遍不做。
        raise ApiError(502, 502, "目标节点的比对结果无效")
    size = sum(int(entry["size"]) for entry in need if "link" not in entry)
    if planned is not None:
        await planned(size, len(need))
    moving = clock()
    try:
        await transfer.transfer_pack(
            source, target, cipher, src, dst, need, chunk_size, route=route
        )
    except AgentError as exc:
        if state and exc.detail == transfer.SOURCE_CHANGED:
            raise transfer.MirrorChanged from exc
        raise
    moved = clock() - moving
    applied = await transfer.node_call(
        target,
        cipher,
        "workspace-delta",
        {
            **dst,
            "action": "apply",
            "final": final,
            "content": transfer.instruction_content(bot),
        },
    )
    # 最后一遍是严格的：清单里的每一项要么目标上原来就一样（比对时按哈希认的），要么这一遍落了位
    # （落位前核对过哈希）。源节点说带了镜像（state_included），清单里列着的会话镜像就都到了。
    mirrors = (
        transfer.carried_mirrors(manifest)
        if state and export.get("state_included") is True
        else set()
    )
    return Pass(
        files=len(need),
        size=size,
        removed=int(applied.get("removed") or 0),
        skipped=int(applied.get("skipped") or 0),
        seconds=clock() - started,
        transfer_seconds=moved,
        mirrors=frozenset(mirrors),
    )


async def discard_stage(
    bot: Bot, target: RelayServer, directory: str, cipher: Cipher | None, transfer_id: str
) -> None:
    """一遍没做完：让目标节点把暂存目录删掉。删不掉不要紧，节点会把过期的暂存目录扫掉。"""
    with contextlib.suppress(AgentError, TimeoutError):
        await transfer.node_call(
            target,
            cipher,
            "workspace-delta",
            {
                "working_dir": directory,
                "bot_id": str(bot.id),
                "transfer_id": transfer_id,
                "delta": True,
                "action": "abort",
            },
        )


async def sync_fenced(
    session: AsyncSession,
    bot: Bot,
    source: RelayServer,
    target: RelayServer,
    directory: str,
    cipher: Cipher | None,
    operation_id: uuid.UUID,
    *,
    capability: dict[str, Any],
    baseline: bool,
    presynced: Pass | None,
    with_state: bool,
) -> set[tuple[str, str]] | None:
    """隔离之后的那一遍。返回会话状态镜像随文件到了目标的会话（与 copy_files 的返回值同义）。

    用不上这条路（开关关着、节点不支持、目标没有基准）或中途没做成时返回 None，调用方照旧整包
    复制——整包复制会把目标目录整个换掉，增量做到一半留下的东西不碍事。
    `baseline`：目标目录里已经有本员工的副本。`presynced` 是预同步的结果，用来估这一遍要多久。
    带着镜像的一遍因为源文件途中变了没做成时，不带镜像再做一遍（与整包复制同一条规则）。
    """
    if (
        not baseline
        or is_assistant(bot)
        or capability.get(PING_CAPABILITY) != 1
        or not await enabled(session)
    ):
        return None
    before = round(presynced.seconds) if presynced is not None else None
    transfer_id: str | None = None
    try:
        source_ping = await transfer.require_workspace(source, cipher)
        if not supported(source_ping, capability):
            return None
        bot.workspace_phase = (
            "同步改动的文件" if before is None else f"同步改动的文件（预同步已用 {before} 秒）"
        )
        await session.commit()

        async def planned(size: int, count: int) -> None:
            seconds = estimate_seconds(size, presynced)
            if seconds is None:
                return
            # 网关据此在「正在换运行时」的提示里说大约还要多久。
            bot.workspace_eta = utcnow() + timedelta(seconds=seconds)
            bot.workspace_phase = f"同步改动的文件（{count} 项，预计 {seconds} 秒）"
            await session.commit()

        result: Pass | None = None
        for attempt, state in enumerate((with_state, False)):
            # 暂存目录按迁移标识分开：重来一遍、或这条路没做成改走整包复制时，各自的暂存互不相干。
            transfer_id = str(uuid.uuid5(operation_id, f"delta-{attempt}"))
            try:
                result = await run_pass(
                    bot,
                    source,
                    target,
                    directory,
                    cipher,
                    transfer_id=transfer_id,
                    source_ping=source_ping,
                    target_ping=capability,
                    final=True,
                    with_state=state,
                    planned=planned,
                )
                break
            except transfer.MirrorChanged:
                # 镜像不能让本来能成的同步失败：丢掉这一遍的暂存，不带镜像重来（只这一次）。
                log.warning("workspace_state_changed_retry", bot_id=str(bot.id), route="delta")
                await discard_stage(bot, target, directory, cipher, transfer_id)
        if result is None:
            raise ApiError(409, 409, transfer.SOURCE_CHANGED)
    except (ApiError, AgentError, ValueError, KeyError, TypeError) as exc:
        log.warning(
            "workspace_delta_fallback",
            bot_id=str(bot.id),
            error=type(exc).__name__,
            detail=getattr(exc, "detail", None),
        )
        if transfer_id is not None:
            await discard_stage(bot, target, directory, cipher, transfer_id)
        if bot.workspace_eta is not None:
            # 估的是增量这一遍；改走整包复制就不作数了，提示回到原来那句。
            bot.workspace_eta = None
            await session.commit()
        return None
    spent = round(result.seconds)
    log.info(
        "workspace_delta_synced",
        bot_id=str(bot.id),
        files=result.files,
        size=result.size,
        removed=result.removed,
        mirrors=len(result.mirrors),
        presync_seconds=before,
        fenced_seconds=spent,
    )
    bot.workspace_phase = (
        f"文件已同步（{spent} 秒）"
        if before is None
        else f"文件已同步（预同步 {before} 秒，隔离内 {spent} 秒）"
    )
    await session.commit()
    return set(result.mirrors)
```

这个模块里每一处的理由：

- `sync_fenced` 开头的四个条件里只有最后一个读库（一行设置），而且排在最后：没有基准、目标节点不支持的切换一条查询都不多；目标节点的 `ping`（`capability`）是 `prepare_switch` 本来就问过的那一次。源节点支不支持要现问一次 `ping`，所以只在前面几条都满足之后才问。开关关着时它直接返回 `None`，之后就是原来那一次 `copy_files` 调用。
- `run_pass` 里 `state` 要 `final` 为真：会话镜像在员工干活时不断被重写，预同步带它没有意义；最后一遍在隔离并等手上的轮次结束之后，源节点挑镜像之前还会等刚结束的一轮镜像完（第 3a 期的 `state_files`）。
- `len(need) != len(names)`：`need` 只能由源清单里的项组成。目标节点答了清单之外的路径（或重复、不是字符串的东西——`set()` 对不可哈希的值抛 `TypeError`），这一遍不做。
- `MirrorChanged` 只在这一遍确实带着镜像（`state`）时抛：与 `copy_files_once` 里的判断一致。`sync_fenced` 的循环最多两轮，第二轮不带镜像，不可能再抛它；`result is None` 那一行只为类型收窄。
- 整体超时（`prepare_switch` 的 25 分钟）抛的 `TimeoutError` 不在 `sync_fenced` 捕获的异常里：超时不退回整包复制，照今天的超时处理。节点调用自己的超时在 `call_agent` 里已经转成 `AgentError`。
- 不在这里判断「镜像带没带到」之外的任何会话问题：返回的集合交给 `copy_sessions(carried=...)`，它照第 3a 期的规则先问源节点哪些会话的镜像与原生文件一致、再问目标节点哪些它打得开，都在这一遍落位之后。

- [ ] **Step 9: `prepare_switch` 接上**

`coreman/core/bots/workspace_transfer.py`。先在 `require_workspace` 之后加 `node_call`（`workspace_delta` 的节点调用都经它）：

把

```python
    if result.get("workspace_protocol") != 1:
        raise ApiError(409, 409, "请先升级运行时，以支持工作目录管理")
    return result

```

改成：

```python
    if result.get("workspace_protocol") != 1:
        raise ApiError(409, 409, "请先升级运行时，以支持工作目录管理")
    return result


async def node_call(
    relay: RelayServer,
    cipher: Cipher | None,
    operation: str,
    payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """给 workspace_delta 用的节点调用：经本模块里 `call_agent` 这个名字发出去，测试替换它就接管
    换运行时的全部节点调用（workspace_delta 自己不导入 call_agent）。"""
    return await call_agent(relay, cipher, operation, payload)

```

`prepare_switch`。开始隔离的地方：在函数里导入 `workspace_delta`（它顶层导入了本模块，反过来只能在函数里导入），并清掉上一次留下的预计时间：

把

```python
    operation_id = uuid.uuid4()
    bot.workspace_state, bot.workspace_error = "migrating", None
    bot.workspace_phase = "等待进行中的任务结束" if drain else "检查目标目录"
```

改成：

```python
    # workspace_delta 顶层导入了本模块，反过来只能在函数里导入。
    from coreman.core.bots import workspace_delta

    operation_id = uuid.uuid4()
    bot.workspace_eta = None
    bot.workspace_state, bot.workspace_error = "migrating", None
    bot.workspace_phase = "等待进行中的任务结束" if drain else "检查目标目录"
```

预计时间不留到它估的那一遍之外（换成了、切换失败、作业断了都撤掉；改走整包复制的在 `sync_fenced` 里撤）。三处：

把

```python
            bot.workspace_phase = "完成切换"
            return status, same_directory or shared, carried
```

改成：

```python
            bot.workspace_phase = "完成切换"
            bot.workspace_eta = None
            return status, same_directory or shared, carried
```

把

```python
        bot.workspace_state, bot.workspace_phase = "ready", "迁移失败，原绑定已保留"
        bot.workspace_error = failure_message(exc)
```

改成：

```python
        bot.workspace_state, bot.workspace_phase = "ready", "迁移失败，原绑定已保留"
        bot.workspace_error = failure_message(exc)
        bot.workspace_eta = None
```

把

```python
    bot.workspace_state, bot.workspace_phase = "ready", "切换中断，原绑定已保留"
    bot.workspace_error = reason
```

改成：

```python
    bot.workspace_state, bot.workspace_phase = "ready", "切换中断，原绑定已保留"
    bot.workspace_error = reason
    bot.workspace_eta = None
```

「使用已有目录」不接受半截的目录：

把

```python
                    if not info.get("exists") or not claimable(info):
                        raise ApiError(409, 409, "目标目录不存在或属于其他员工，请选择复制当前文件")
```

改成：

```python
                    if not info.get("exists") or not claimable(info):
                        raise ApiError(409, 409, "目标目录不存在或属于其他员工，请选择复制当前文件")
                    if info.get("partial") is True:
                        # 被一遍没收尾的增量同步动过：既不是员工上次留下的样子，也不是现在的。
                        raise ApiError(
                            409,
                            409,
                            "目标目录里是一次没做完的增量同步留下的内容，不能直接使用，"
                            "请选择复制当前文件",
                        )
```

复制文件的那个分支：

把

```python
            elif old:
                mirrors = await copy_files(
                    bot,
                    old,
                    target,
                    directory,
                    cipher,
                    operation_id,
                    occupied=occupied,
                    capability=capability,
                    with_state=mirroring,
                )
                mirror_visible = mirroring and bool(mirrors)
```

改成：

```python
            elif old:
                # 目标目录里有本员工上次留下的副本、两端节点都支持时只传有变化的文件；用不上或
                # 没做成（返回 None）照旧整包复制。
                mirrors = await workspace_delta.sync_fenced(
                    session,
                    bot,
                    old,
                    target,
                    directory,
                    cipher,
                    operation_id,
                    capability=capability,
                    baseline=occupied and bool(info.get("owned")),
                    presynced=None,
                    with_state=mirroring,
                )
                if mirrors is None:
                    mirrors = await copy_files(
                        bot,
                        old,
                        target,
                        directory,
                        cipher,
                        operation_id,
                        occupied=occupied,
                        capability=capability,
                        with_state=mirroring,
                    )
                mirror_visible = mirroring and bool(mirrors)
```

- [ ] **Step 10: 跑测试确认通过，并跑回归**

Run: `uv run pytest tests/unit/test_workspace_delta.py tests/unit/test_agent_client.py tests/unit/test_settings_schema.py tests/api/test_settings.py tests/api/test_workspace_migration.py tests/integration/test_switch_jobs.py tests/integration/test_rate_limit_switch.py tests/integration/test_migrations.py tests/integration/test_state_mirror_platform.py tests/api/test_bots_extra.py tests/api/test_memory_transfer.py -q`
Expected: 全部 PASS，除本任务 Step 3 改的那一处集合断言外不需要改任何已有断言。`test_ordinary_cross_node_switch_keeps_its_node_command_sequence`、`test_cross_node_copy_ships_one_pack_when_both_runtimes_support_it`、`test_cross_storage_switch_is_unchanged_while_the_setting_is_off` 钉住开关关着时发给节点的命令没有变。

- [ ] **Step 11: 整个 `tests/unit` 目录跑一遍**

Run: `uv run pytest tests/unit -q`
Expected: 全部 PASS。这一步是为了 `tests/unit/test_assistant_sealed_ledger.py`（按语法树登记 `coreman/` 下每一处对封存内容列的读写）和 `tests/unit/test_migration_rules.py`：写计划时在原型上跑过，本任务的代码不需要往台账里登记。它们报错的话，说明实现时多写了对 `Task.payload`、`ChatLog.*`、`OutboxItem.payload` 之类的引用——按报错里的说明登记，并在汇报里写明。

- [ ] **Step 12: 静态检查**

Run: `uv run ruff check coreman migrations tests/unit/test_workspace_delta.py tests/unit/test_agent_client.py tests/unit/test_settings_schema.py tests/api/test_settings.py tests/api/test_workspace_migration.py && uv run ruff format --check coreman migrations tests/unit/test_workspace_delta.py tests/unit/test_agent_client.py tests/unit/test_settings_schema.py tests/api/test_settings.py tests/api/test_workspace_migration.py && uv run mypy coreman`

- [ ] **Step 13: Commit**

```bash
git add coreman/core/bots/workspace_delta.py coreman/core/bots/workspace_transfer.py coreman/core/db/models/bots.py coreman/core/settings_schema.py coreman/api/routers/runtime_protocol.py coreman/core/relay/agent_client.py migrations/versions/0147_bot_workspace_eta.py tests/unit/test_workspace_delta.py tests/unit/test_agent_client.py tests/unit/test_settings_schema.py tests/api/test_settings.py tests/api/test_workspace_migration.py
# 标题：feat(runtime): 换运行时可只传有变化的文件（workspace_delta_sync，默认关），做不成退回整包复制
git commit -F <提交信息文件>
```

---

### Task 5: 平台——文件到了的技能不重装

今天换到另一个目录之后，装过的技能一律标失败再排队重装。技能的文件都在工作目录里（Git 型在 `.agents/skills/<名字>/`，MCP 型是 `.mcp.json` 里的一项），复制过去之后目标目录里已经有了。开关开着时，文件复制完就问目标节点哪些技能在（`workspace-skills`），在的且状态是 `installed` 的不动；其余（文件没到的、之前就装坏了的）照旧。开关关着、目标节点不支持、问不到、答得不像样，都和今天一样全部重装。增量同步与整包复制（开关开着但这次没有基准）都适用：两条路都按哈希核对过到目标的每个文件。

**Files:**
- Modify: `coreman/core/bots/workspace_delta.py`（import、常量、新增 `skills_present`）
- Modify: `coreman/core/bots/workspace_transfer.py`（`prepare_switch` 的签名、说明、复制文件之后）
- Modify: `coreman/core/bots/switch_relay.py`
- Test: `tests/api/test_workspace_migration.py`（追加）

**Interfaces:**
- Consumes（任务 3）：节点命令 `workspace-skills`。（任务 4）：`workspace_delta.enabled`、`PING_CAPABILITY`、`transfer.node_call`；测试助手 `_delta_agents`。已有的 `coreman.core.knowledge.skill_policy.mcp_server_name(skill, bot_id)`。
- Produces: `async workspace_delta.skills_present(session, bot, target, directory, cipher, capability) -> set[uuid.UUID]`（技能 id）；`prepare_switch(..., notes: dict[str, Any] | None = None)`，复制过文件时写 `notes["skills_present"]`。

- [ ] **Step 1: 写失败的测试**

追加到 `tests/api/test_workspace_migration.py` 末尾（与上面的最后一个测试之间空两行）：

```python


@pytest.mark.parametrize(
    "case",
    ["delta", "full-copy", "setting-off", "old-target", "node-error", "garbled-answer"],
)
async def test_skills_whose_files_arrived_are_not_reinstalled(
    client, db_session, monkeypatch, tmp_path, case
):
    import shutil

    from coreman.core.bots import switch_relay as switch_module
    from coreman.core.bots import workspace_transfer
    from coreman.core.db.models import BotSkill, Skill, SkillSource

    bot, old, target, agents, seen = await _delta_agents(
        db_session, tmp_path, monkeypatch, setting="off" if case == "setting-off" else "on"
    )
    if case == "full-copy":
        # 第一次换到这台：没有基准，走整包复制；文件一样是按哈希核对过才落位的。
        shutil.rmtree(tmp_path / "destination" / bot.bot_key)
    source_row = SkillSource(key="tools", label="Tools", git_url="https://github.com/example/s.git")
    db_session.add(source_row)
    await db_session.flush()
    skills = {
        name: Skill(name=name, source_id=source_row.id, enabled=True)
        for name in ("query", "gone", "broken")
    }
    # 需要 OAuth 的 MCP 技能：.mcp.json 里的服务名按员工取。
    skills["docs"] = Skill(
        name="docs", source_id=source_row.id, enabled=True, install_type="mcp", mcp_oauth=True
    )
    db_session.add_all(skills.values())
    await db_session.flush()
    db_session.add_all(
        [
            BotSkill(bot_id=bot.id, skill_id=skills["query"].id, status="installed"),
            BotSkill(bot_id=bot.id, skill_id=skills["gone"].id, status="installed"),
            # 之前就装坏了的：文件在也照旧重装。
            BotSkill(
                bot_id=bot.id, skill_id=skills["broken"].id, status="failed", installed_at=utcnow()
            ),
            BotSkill(bot_id=bot.id, skill_id=skills["docs"].id, status="installed"),
        ]
    )
    await db_session.commit()
    source = tmp_path / "source" / bot.bot_key
    for name in ("query", "broken"):
        (source / ".agents/skills" / name).mkdir(parents=True)
        (source / ".agents/skills" / name / "SKILL.md").write_text(f"# {name}\n")
    server = f"docs-{bot.id.hex[:8]}"
    (source / ".mcp.json").write_text(json.dumps({"mcpServers": {server: {"url": "https://x"}}}))
    reinstalled = []

    async def reinstall(session, cipher, *, bot, rows, actor):
        reinstalled.extend(row.skill_id for row in rows)

    monkeypatch.setattr(switch_module, "reinstall_after_switch", reinstall)
    real = workspace_transfer.call_agent

    async def call(relay, cipher, operation, payload=None):
        if operation == "workspace-skills" and case == "node-error":
            seen.append((operation, payload or {}))
            raise workspace_transfer.AgentError("Agent 连接失败（ReadTimeout）")
        result = await real(relay, cipher, operation, payload)
        if operation == "ping" and relay.id == target.id and case == "old-target":
            result = {k: v for k, v in result.items() if k != "workspace_delta"}
        if operation == "workspace-skills" and case == "garbled-answer":
            result = {**result, "present": "all"}
        return result

    monkeypatch.setattr(workspace_transfer, "call_agent", call)
    monkeypatch.setattr(memory_transfer, "call_agent", call)
    seen.clear()
    response = await _copy_switch(client, db_session, bot, target)
    assert response.status_code == 200, response.text

    async def status(name):
        row = await db_session.get(BotSkill, (bot.id, skills[name].id), populate_existing=True)
        return row.status, row.error_message

    asked = [p for op, p in seen if op == "workspace-skills"]
    if case in ("delta", "full-copy"):
        # 文件在、原来就装好的两个不动；文件没到的、之前就装坏了的照旧重装。
        assert await status("query") == ("installed", None)
        assert await status("docs") == ("installed", None)
        assert sorted(reinstalled) == sorted([skills["gone"].id, skills["broken"].id])
        # 只问原来装好的；MCP 型带上按员工取的服务名。
        (payload,) = asked
        assert payload["working_dir"] == str(tmp_path / "destination" / bot.bot_key)
        assert sorted((item["name"], item["kind"]) for item in payload["skills"]) == [
            ("docs", "mcp"),
            ("gone", "git"),
            ("query", "git"),
        ]
        assert next(i for i in payload["skills"] if i["name"] == "docs")["server"] == server
        # 问在文件落位之后。
        operations = [op for op, _ in seen]
        placed = "workspace-finish" if case == "full-copy" else "workspace-delta"
        assert operations.index("workspace-skills") > operations.index(placed)
    else:
        # 开关关着、目标不支持、问不到、答得不像样：和今天一样，装过的全部重装。
        assert (await status("query"))[0] == "failed"
        assert sorted(reinstalled) == sorted(skill.id for skill in skills.values())
        assert len(asked) == (0 if case in ("setting-off", "old-target") else 1)
    assert (await status("gone"))[0] == "failed"
```

- [ ] **Step 2: 跑测试确认失败**

Run: `uv run pytest tests/api/test_workspace_migration.py -q -k skills_whose_files`
Expected: 4 failed, 2 passed。`[delta]`、`[full-copy]` FAIL（`assert ('failed', '实例已切换…') == ('installed', None)`：文件到了的技能仍被标失败重装）；`[node-error]`、`[garbled-answer]` FAIL（`assert 0 == 1`：还没有人问目标节点）；`[setting-off]`、`[old-target]` PASS——它们钉住的是今天的结果，改完之后必须仍然 PASS。

- [ ] **Step 3: 问目标节点哪些技能在**

`coreman/core/bots/workspace_delta.py`。import 与常量（三处）：

把

```python
import contextlib
import math
import time
import uuid
```

改成：

```python
import contextlib
import math
import re
import time
import uuid
```

把

```python
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.assistants.records import is_assistant
from coreman.core.bots import workspace_transfer as transfer
from coreman.core.crypto import Cipher
from coreman.core.db.models import Bot, RelayServer, Setting
from coreman.core.errors import ApiError
from coreman.core.logging import get_logger
```

改成：

```python
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.assistants.records import is_assistant
from coreman.core.bots import workspace_transfer as transfer
from coreman.core.crypto import Cipher
from coreman.core.db.models import Bot, BotSkill, RelayServer, Setting, Skill
from coreman.core.errors import ApiError
from coreman.core.knowledge.skill_policy import mcp_server_name
from coreman.core.logging import get_logger
```

把

```python
ETA_OVERHEAD_SECONDS = 10
ETA_STEP = 5
```

改成：

```python
ETA_OVERHEAD_SECONDS = 10
ETA_STEP = 5
# 节点只认这样的技能名与服务名（与 install-skill 同一条规则）；别的不问，照旧重装。
SKILL_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,99}")
# 一次最多问这么多个（节点的上限）；装得更多的不问，照旧全部重装。
MAX_SKILLS = 500
```

追加到 `coreman/core/bots/workspace_delta.py` 末尾：

```python


async def skills_present(
    session: AsyncSession,
    bot: Bot,
    target: RelayServer,
    directory: str,
    cipher: Cipher | None,
    capability: dict[str, Any],
) -> set[uuid.UUID]:
    """换过去之后，哪些装着的技能文件已经在目标目录里：它们随文件到了（内容与源一致），不用重装。

    开关关着、目标节点不支持、问不到或答得不像样时返回空集合，调用方照旧全部重装。
    """
    if capability.get(PING_CAPABILITY) != 1 or not await enabled(session):
        return set()
    rows = (
        await session.execute(
            select(Skill)
            .join(BotSkill, BotSkill.skill_id == Skill.id)
            .where(
                BotSkill.bot_id == bot.id,
                BotSkill.status == "installed",
                Skill.deleted_at.is_(None),
            )
        )
    ).scalars()
    asked: list[dict[str, str]] = []
    for skill in rows:
        item = {"id": str(skill.id), "name": skill.name, "kind": skill.install_type}
        if skill.install_type == "mcp":
            item["server"] = mcp_server_name(skill, bot.id)
        if all(SKILL_NAME.fullmatch(item[key]) for key in ("name", "server") if key in item):
            asked.append(item)
    if not asked or len(asked) > MAX_SKILLS:
        return set()
    try:
        result = await transfer.node_call(
            target,
            cipher,
            "workspace-skills",
            {"working_dir": directory, "bot_id": str(bot.id), "skills": asked},
        )
    except (AgentError, TimeoutError) as exc:
        log.info("workspace_skills_check_failed", bot_id=str(bot.id), error=type(exc).__name__)
        return set()
    known = {item["id"] for item in asked}
    present = result.get("present")
    if not isinstance(present, list):
        return set()
    return {uuid.UUID(key) for key in present if isinstance(key, str) and key in known}
```

- [ ] **Step 4: `prepare_switch` 把结果交给调用方**

`coreman/core/bots/workspace_transfer.py` 的 `prepare_switch`。签名（新参数加在最后；引用的两行是返回类型与说明的第一行）：

把

```python
) -> tuple[str, bool, set[uuid.UUID]]:
    """Caller owns bot row lock. Intermediate commits persist fence and recovered memory.
```

改成：

```python
    notes: dict[str, Any] | None = None,
) -> tuple[str, bool, set[uuid.UUID]]:
    """Caller owns bot row lock. Intermediate commits persist fence and recovered memory.
```

说明（加在讲 `rebound` 的那一段之后，那是说明的最后一段）：

把

```python
    导出，从记号里的实例取（`fetch_rebound`）；没有就不多查也不多问。
```

改成：

```python
    导出，从记号里的实例取（`fetch_rebound`）；没有就不多查也不多问。

    `notes`：调用方给一个字典，这里把换过去之后文件已经在目标目录里的技能记进
    `notes["skills_present"]`（见 workspace_delta.skills_present），调用方据此不再重装它们。
```

复制文件之后（参数叫 `notes` 而不是 `report`：这个函数后面已经有一个叫 `report` 的内部函数）：

把

```python
                        capability=capability,
                        with_state=mirroring,
                    )
                mirror_visible = mirroring and bool(mirrors)
```

改成：

```python
                        capability=capability,
                        with_state=mirroring,
                    )
                mirror_visible = mirroring and bool(mirrors)
                if notes is not None:
                    notes["skills_present"] = await workspace_delta.skills_present(
                        session, bot, target, directory, cipher, capability
                    )
```

- [ ] **Step 5: 在的技能不标失败**

`coreman/core/bots/switch_relay.py`（只改绑定的那条快路 `rebind_bound` 在 `prepare_switch` 之前就返回，走不到这里：它换的是同一份目录，技能本来就不重装）。import：

把

```python
import asyncio
import uuid
from dataclasses import dataclass

```

改成：

```python
import asyncio
import uuid
from dataclasses import dataclass
from typing import Any

```

`switch_relay` 函数里三处：

把

```python
    # 还是原来那个目录（同一节点同一路径，或共享盘上的同一份）：换完之后旧目录照常在用，不能删。
    reused = True
    requested_directory = target_directory
```

改成：

```python
    # 还是原来那个目录（同一节点同一路径，或共享盘上的同一份）：换完之后旧目录照常在用，不能删。
    reused = True
    # prepare_switch 往里记：换过去之后文件已经在目标目录里的技能（增量同步的开关开着时才有）。
    notes: dict[str, Any] = {}
    requested_directory = target_directory
```

把

```python
                rebound=pending,
            )
        except ApiError as exc:
            raise SwitchError(exc.status_code, exc.message) from exc
```

改成：

```python
                rebound=pending,
                notes=notes,
            )
        except ApiError as exc:
            raise SwitchError(exc.status_code, exc.message) from exc
```

把

```python
            for item in installed:
                item.status = "failed"
                item.error_message = "实例已切换，原授权仍保留，请重新安装以确认目标实例代码。"
```

改成：

```python
            present = notes.get("skills_present") or set()
            for item in installed:
                if item.status == "installed" and item.skill_id in present:
                    # 文件随这次复制到了目标目录，内容与源一致：不用重装。
                    continue
                item.status = "failed"
                item.error_message = "实例已切换，原授权仍保留，请重新安装以确认目标实例代码。"
```

- [ ] **Step 6: 跑测试确认通过，并跑回归**

Run: `uv run pytest tests/api/test_workspace_migration.py tests/api/test_bot_skills.py tests/integration/test_switch_jobs.py -q`
Expected: 全部 PASS，不需要改任何已有断言（`test_copy_moves_real_files_and_memory_before_binding` 等钉住开关关着时装过的技能全部重装）。

- [ ] **Step 7: 整个 `tests/unit` 目录跑一遍**

Run: `uv run pytest tests/unit -q`
Expected: 全部 PASS（本任务新加了对 `BotSkill`、`Skill` 的查询，这两张表不在封存台账里；报错的话按报错登记并在汇报里写明）。

- [ ] **Step 8: 静态检查**

Run: `uv run ruff check coreman tests/api/test_workspace_migration.py && uv run ruff format --check coreman tests/api/test_workspace_migration.py && uv run mypy coreman`

- [ ] **Step 9: Commit**

```bash
git add coreman/core/bots/workspace_delta.py coreman/core/bots/workspace_transfer.py coreman/core/bots/switch_relay.py tests/api/test_workspace_migration.py
# 标题：feat(runtime): 换运行时后文件已经在目标目录里的技能不再重装（增量同步的开关开着时）
git commit -F <提交信息文件>
```

---

### Task 6: 平台——两遍：管理台发起的切换在隔离之前先同步一遍

管理台（与命令行）发起的后台切换作业（载荷 `origin: "admin"`）在隔离之前先跑一遍 `presync`：员工照常接任务，途中变了的文件留给第二遍，这一遍只增不删。做之前先提交一次把行锁放掉，做完重新加锁，核对员工还在原处、重新占上目标目录。隔离之后那一遍只补这期间的变化，并用第一遍测出来的速度估还要多久，记到 `bots.workspace_eta`。预同步没做成、用不上，都不影响切换。

**额度引发的切换不做预同步**——限流切换卡片排的作业、额度用完时平台自己排的作业（`origin: "auto"`）、不带 `background` 的同步调用，都只做隔离内那一遍（仍是增量）。理由在第 2b 期建成的代码里：预同步期间员工的 `workspace_state` 是 `ready`，新消息照常被认领——可这时员工的账号已经没额度了，卡片来源的切换下这些消息会再撞一次限、再收一张限流卡；自动切换下它们在开轮前被 `ensure_capacity` 看到「已有切换作业」而每 15 秒放回队列一次，又因为员工不在 `migrating`，网关不会说「正在换运行时」，使用者全程没有回音。今天这两种切换一开始就隔离，之后来的消息立刻得到那句提示。所以预同步只留给「员工还能干活」的那一种：管理员主动挪一个正常工作的员工。

预同步期间员工没有被隔离。隔离原本挡住的每一样东西（对话与定时任务、技能安装、后台阶段、记忆、节点的镜像队列、管理台的编辑与删除）这期间怎么办，逐项列在计划开头「预同步期间，隔离原本挡住的每一样东西怎么办」一表里：预同步不缩短任何等待，之后照旧隔离、照旧等，最后一遍补齐。

**Files:**
- Modify: `coreman/core/bots/workspace_delta.py`（模块说明、import、常量、新增 `presync`）
- Modify: `coreman/core/bots/workspace_transfer.py`（`prepare_switch`、`release_fence`）
- Modify: `coreman/core/bots/switch_relay.py`（`switch_relay` 的签名、说明、调 `prepare_switch` 处）
- Modify: `coreman/runtime/worker/relay_switch.py`（调 `switch_relay` 处）
- Test: `tests/api/test_workspace_migration.py`、`tests/integration/test_switch_jobs.py`（追加）

**Interfaces:**
- Consumes（任务 4）：`run_pass`、`discard_stage`、`supported`、`enabled`、`Pass`、`clock`、`sync_fenced(..., presynced=...)`、`transfer.node_call`。已有的 `workspace_transfer.shared_directory`、`coreman.core.bots.workspace.reserve_workspace`。
- Produces: `workspace_delta.PRESYNC_PHASE == "预同步文件（员工照常工作）"`、`PRESYNC_TIMEOUT == 1200`；`async presync(session, bot, source, target, directory, cipher, *, cancelled=None) -> Pass | None`。
- Produces: `prepare_switch(..., presync: bool = False)`、`switch_relay(..., presync: bool = False)`：为真且是后台作业（`drain=True`）、「复制当前文件」、换到另一个目录时，隔离之前先做预同步。切换作业只在 `origin == "admin"` 时传真；`switch_relay` 只在只改绑定的现场确认没有结果（`ready is None`）时才把它传给 `prepare_switch`。
- `presync` 的约定：调用方持有员工的行锁。用不上（开关关着、助理、员工不是 `ready`）时不提交、不调节点，返回 `None`。要做时先提交一次（放掉行锁，之后的节点调用都不在持锁时做），做完重新加锁；取消、或这期间员工被动过（换了实例、目录、模型，不再是 `ready`，或被删了）时抛 `ApiError(409)`，此时 `workspace_state` 仍是 `ready`、绑定不变、`workspace_phase` 已清掉。节点不支持、目标没有本员工的副本、是共享盘、超时、任何一步出错：返回 `None`。

- [ ] **Step 1: 写失败的测试**

追加到 `tests/api/test_workspace_migration.py` 末尾（与上面的最后一个测试之间空两行）：

```python


def _ticking_clock(monkeypatch):
    """每看一次钟走一秒：各段用时都是确定的正数，不依赖真实的时钟。"""
    from coreman.core.bots import workspace_delta

    ticks = iter(range(1, 100000))
    monkeypatch.setattr(workspace_delta, "clock", lambda: float(next(ticks)))


async def _background_switch(db_session, bot, target, **kw):
    """后台切换作业做的那一步（worker 里的 RelaySwitchHandler 就是这样调的）。"""
    from coreman.core.bots import switch_relay

    result = await switch_relay.switch_relay(
        db_session,
        bot=bot,
        target=target,
        model=None,
        actor=await db_session.get(User, bot.created_by),
        member_ids=set(),
        ip=None,
        cipher=None,
        drain=True,
        **kw,
    )
    await db_session.commit()
    return result


async def test_two_pass_sync_fences_only_for_the_second_pass(
    db_engine, db_session, monkeypatch, tmp_path
):
    """管理台发起的后台切换：第一遍员工照常工作（只增不删），隔离之后只补这期间的变化。"""
    from coreman.core.bots import workspace_delta, workspace_transfer
    from coreman.core.db.models import Bot
    from coreman.core.db.session import make_session_factory

    bot, old, target, agents, seen = await _delta_agents(db_session, tmp_path, monkeypatch)
    _ticking_clock(monkeypatch)
    monkeypatch.setattr(workspace_delta, "MIN_SAMPLE_BYTES", 1)
    source = tmp_path / "source" / bot.bot_key
    moved = tmp_path / "destination" / bot.bot_key
    real = workspace_transfer.call_agent
    states: list[tuple[str, str, str | None, bool, object]] = []
    factory = make_session_factory(db_engine)

    async def call(relay, cipher, operation, payload=None):
        payload = payload or {}
        if operation == "workspace-delta":
            # 另开一个会话看库里此刻的状态（切换流程自己的事务还没提交的看不到）。
            async with factory() as other:
                row = await other.get(Bot, bot.id)
                states.append(
                    (
                        payload["action"],
                        row.workspace_state,
                        row.workspace_phase,
                        (moved / "stale.txt").exists(),
                        row.workspace_eta,
                    )
                )
        result = await real(relay, cipher, operation, payload)
        if operation == "workspace-delta" and payload["action"] == "apply":
            if not payload["final"]:
                # 第一遍做完之后员工又改了一个文件。
                (source / "late.txt").write_text("第一遍之后写的")
        return result

    monkeypatch.setattr(workspace_transfer, "call_agent", call)
    monkeypatch.setattr(memory_transfer, "call_agent", call)
    result = await _background_switch(db_session, bot, target, presync=True)
    assert result.new_relay_id == target.id
    assert [(action, state) for action, state, *_ in states] == [
        ("plan", "ready"),
        ("apply", "ready"),
        ("plan", "migrating"),
        ("apply", "migrating"),
    ]
    assert states[0][2] == workspace_delta.PRESYNC_PHASE
    assert states[2][2].startswith("同步改动的文件（预同步已用")
    # 第一遍不删东西：源上已经没有的文件到最后一遍比对时还在，最后一遍才删。
    assert states[2][3] is True and not (moved / "stale.txt").exists()
    packs = [
        sorted(e["path"] for e in p["manifest"])
        for op, p in seen
        if op == "workspace-pack" and p["action"] == "create"
    ]
    assert packs == [["added.txt", "changed.txt"], ["late.txt"]]
    for action in ("plan", "apply"):
        flags = [
            (p.get("tolerant"), p.get("final"))
            for op, p in seen
            if op == "workspace-delta" and p["action"] == action
        ]
        assert flags == [(True, False), (None, True)]
    assert (moved / "late.txt").read_text() == "第一遍之后写的"
    await db_session.refresh(bot)
    assert bot.relay_server_id == target.id and bot.workspace_state == "ready"
    assert bot.workspace_phase is None
    # 第二遍算出要传多少之后（落位之前）记下了预计时间；比对时还没有，换完就撤掉。
    assert [eta is not None for *_, eta in states] == [False, False, False, True]
    assert bot.workspace_eta is None


async def test_session_mirror_travels_with_the_second_pass_only(db_session, monkeypatch, tmp_path):
    """第一遍时会话还在跑、镜像还会被重写：镜像只随隔离之后那一遍走，问镜像状态也在那之后。"""
    bot, old, target, agents, seen = await _delta_agents(db_session, tmp_path, monkeypatch)
    sid = await _mirrored_claude_session(db_session, bot, agents[old.id])
    await _turn_on_state_mirror(db_session)
    moved = tmp_path / "destination" / bot.bot_key
    stale = moved / ".coreman-state/claude/22222222-2222-4222-8222-222222222222"
    stale.mkdir(parents=True)
    (stale / "manifest.json").write_text("{}")
    seen.clear()
    await _background_switch(db_session, bot, target, presync=True)
    first_apply = next(
        i for i, (op, p) in enumerate(seen) if op == "workspace-delta" and p["action"] == "apply"
    )
    last_apply = max(
        i for i, (op, p) in enumerate(seen) if op == "workspace-delta" and p["action"] == "apply"
    )
    assert first_apply < last_apply
    # 第一遍的每一步都不带镜像参数。
    assert not any("state_mirror" in p for _, p in seen[: first_apply + 1])
    second = [p for op, p in seen[first_apply + 1 : last_apply + 1] if "delta" in p]
    assert second and all(p.get("state_mirror") is True for p in second)
    operations = [op for op, _ in seen]
    assert operations.index("session-mirror-status") > last_apply
    assert "session-export" not in operations
    assert (moved / ".coreman-state/claude" / sid / "manifest.json").exists()
    assert not stale.exists()


@pytest.mark.parametrize("case", ["automatic", "card", "setting-off"])
async def test_only_switches_started_from_the_console_presync(
    db_engine, db_session, monkeypatch, tmp_path, case
):
    """额度引发的切换（自动、限流卡片）不做预同步：一开始就隔离，只有隔离内那一遍。"""
    from coreman.core.bots import workspace_transfer
    from coreman.core.db.models import Bot
    from coreman.core.db.session import make_session_factory

    bot, old, target, agents, seen = await _delta_agents(
        db_session, tmp_path, monkeypatch, setting="off" if case == "setting-off" else "on"
    )
    real = workspace_transfer.call_agent
    states: list[str] = []
    factory = make_session_factory(db_engine)

    async def call(relay, cipher, operation, payload=None):
        if operation == "workspace-export":
            async with factory() as other:
                states.append((await other.get(Bot, bot.id)).workspace_state)
        return await real(relay, cipher, operation, payload)

    monkeypatch.setattr(workspace_transfer, "call_agent", call)
    monkeypatch.setattr(memory_transfer, "call_agent", call)
    kw = {"automatic": {"automatic": True}, "card": {}, "setting-off": {"presync": True}}[case]
    await _background_switch(db_session, bot, target, **kw)
    assert states == ["migrating"]
    applies = [p for op, p in seen if op == "workspace-delta" and p["action"] == "apply"]
    assert [p["final"] for p in applies] == ([] if case == "setting-off" else [True])
    await db_session.refresh(bot)
    assert bot.relay_server_id == target.id and bot.workspace_eta is None


@pytest.mark.parametrize("outcome", ["rebound", "called-off"])
async def test_console_switch_to_an_instance_that_sees_the_same_directory_never_presyncs(
    db_session, monkeypatch, tmp_path, outcome
):
    """管理台发起的切换，目标看得到同一份工作目录：现场确认排在任何预同步之前，能只改绑定就只
    改绑定；锁住员工之后条件又不成立了（技能安装在排队）就照原来的流程换——还是同一份目录，
    没有东西可预同步。"""
    from coreman.core.bots import workspace_delta
    from coreman.core.db.models import Setting, Task

    bot, old, target, agents, seen, mirrored, plain = await _rebind_scene(
        db_session, tmp_path, monkeypatch
    )
    db_session.add(Setting(key="workspace_delta_sync", value="on"))
    if outcome == "called-off":
        db_session.add(Task(bot_id=bot.id, kind="skill_install", status="queued", payload={}))
    await db_session.commit()
    asked: list[str] = []
    real = workspace_delta.presync

    async def presync(session, bot, source, target, directory, cipher, **kw):
        asked.append(directory)
        return await real(session, bot, source, target, directory, cipher, **kw)

    monkeypatch.setattr(workspace_delta, "presync", presync)
    result = await _background_switch(db_session, bot, target, presync=True)
    assert result.rebind is (outcome == "rebound")
    assert asked == []
    operations = [op for op, _ in seen]
    assert operations[: len(REBIND_OPERATIONS)] == REBIND_OPERATIONS
    assert not {"workspace-export", "workspace-delta", "workspace-pack"} & set(operations)
    await db_session.refresh(bot)
    assert bot.relay_server_id == target.id and bot.workspace_state == "ready"
    assert bot.workspace_phase is None


@pytest.mark.parametrize("automatic", [True, False])
async def test_quota_driven_switch_whose_incremental_pass_fails_completes_with_the_full_copy(
    db_session, monkeypatch, tmp_path, automatic
):
    """自动切换（与限流卡片）的作业：增量没做成，同一次隔离里改走今天的整包复制，照样换成。"""
    from coreman.core.bots import workspace_transfer

    bot, old, target, agents, seen = await _delta_agents(db_session, tmp_path, monkeypatch)
    real = workspace_transfer.call_agent

    async def call(relay, cipher, operation, payload=None):
        if operation == "workspace-delta" and (payload or {}).get("action") == "plan":
            seen.append((operation, payload or {}))
            raise workspace_transfer.AgentError(
                "Agent 未完成操作",
                code="operation_failed",
                detail="目标目录里的文件过多，不能增量同步",
            )
        return await real(relay, cipher, operation, payload)

    monkeypatch.setattr(workspace_transfer, "call_agent", call)
    monkeypatch.setattr(memory_transfer, "call_agent", call)
    result = await _background_switch(db_session, bot, target, automatic=automatic)
    assert result.new_relay_id == target.id
    steps = _workspace_steps(seen)
    assert steps.index(("workspace-delta", "plan")) < steps.index(("workspace-finish", None))
    assert ("workspace-delta", "apply") not in steps
    moved = tmp_path / "destination" / bot.bot_key
    assert (moved / "changed.txt").read_text() == "新内容" and not (moved / "stale.txt").exists()
    await db_session.refresh(bot)
    assert bot.relay_server_id == target.id and bot.workspace_state == "ready"


async def test_presync_can_be_cancelled_without_ever_fencing(db_session, monkeypatch, tmp_path):
    import asyncio

    from coreman.core.bots import workspace_transfer
    from coreman.core.errors import ApiError

    bot, old, target, agents, seen = await _delta_agents(db_session, tmp_path, monkeypatch)
    real = workspace_transfer.call_agent
    cancelled = asyncio.Event()
    never = asyncio.Event()

    async def call(relay, cipher, operation, payload=None):
        if operation == "workspace-export":
            cancelled.set()
            await never.wait()
        return await real(relay, cipher, operation, payload)

    monkeypatch.setattr(workspace_transfer, "call_agent", call)
    monkeypatch.setattr(memory_transfer, "call_agent", call)
    directory = str(tmp_path / "destination" / bot.bot_key)
    with pytest.raises(ApiError, match="切换已取消"):
        await asyncio.wait_for(
            workspace_transfer.prepare_switch(
                db_session,
                bot,
                target,
                None,
                directory=directory,
                drain=True,
                cancelled=cancelled,
                presync=True,
            ),
            30,
        )
    await db_session.commit()
    await db_session.refresh(bot)
    assert bot.workspace_state == "ready" and bot.relay_server_id == old.id
    assert bot.workspace_phase is None and bot.workspace_operation_id is None
    # 这一遍留在目标节点的暂存目录让它删掉了。
    assert ("workspace-delta", "abort") in _workspace_steps(seen)


@pytest.mark.parametrize("change", ["directory", "model", "busy", "deleted"])
async def test_presync_stops_when_the_employee_was_changed_meanwhile(
    db_engine, db_session, monkeypatch, tmp_path, change
):
    """预同步期间员工没被隔离，别的操作可以动它：动过就不接着换（换过去会盖掉那次改动）。"""
    from coreman.core.bots import workspace_transfer
    from coreman.core.db.models import Bot
    from coreman.core.db.session import make_session_factory
    from coreman.core.errors import ApiError

    bot, old, target, agents, seen = await _delta_agents(db_session, tmp_path, monkeypatch)
    bot_id = bot.id
    real = workspace_transfer.call_agent
    factory = make_session_factory(db_engine)

    async def call(relay, cipher, operation, payload=None):
        result = await real(relay, cipher, operation, payload)
        if operation == "workspace-delta" and (payload or {}).get("action") == "apply":
            async with factory() as other:
                row = await other.get(Bot, bot_id)
                if change == "directory":
                    row.working_dir = row.working_dir + "-renamed"
                elif change == "model":
                    row.model = "claude-opus-5-5"
                elif change == "busy":
                    row.workspace_state = "busy"
                else:
                    await other.delete(row)
                await other.commit()
        return result

    monkeypatch.setattr(workspace_transfer, "call_agent", call)
    monkeypatch.setattr(memory_transfer, "call_agent", call)
    directory = str(tmp_path / "destination" / bot.bot_key)
    with pytest.raises(ApiError, match="迁移状态已变化"):
        await workspace_transfer.prepare_switch(
            db_session, bot, target, None, directory=directory, drain=True, presync=True
        )
    await db_session.rollback()
    assert sum(1 for op, p in seen if op == "workspace-delta") == 2  # 只有第一遍
    async with factory() as other:
        row = await other.get(Bot, bot_id)
        if change == "deleted":
            assert row is None
        else:
            # 没有隔离过，别人改的东西原样留着；「预同步」那句进度清掉了。
            assert row.relay_server_id == old.id and row.workspace_phase is None
            assert row.workspace_state == ("busy" if change == "busy" else "ready")
            assert row.workspace_operation_id is None


@pytest.mark.parametrize("failure", ["node-error", "timeout", "garbled"])
async def test_failed_presync_still_switches_with_one_fenced_pass(
    db_session, monkeypatch, tmp_path, failure
):
    import asyncio

    from coreman.core.bots import workspace_delta, workspace_transfer

    bot, old, target, agents, seen = await _delta_agents(db_session, tmp_path, monkeypatch)
    real = workspace_transfer.call_agent
    failed = []
    never = asyncio.Event()
    if failure == "timeout":
        monkeypatch.setattr(workspace_delta, "PRESYNC_TIMEOUT", 0.2)

    async def call(relay, cipher, operation, payload=None):
        if operation == "workspace-delta" and not failed:
            failed.append(operation)
            seen.append((operation, payload or {}))
            if failure == "node-error":
                raise workspace_transfer.AgentError("Agent 连接失败（ReadTimeout）")
            if failure == "timeout":
                await never.wait()
            return {"success": True, "need": [{"not": "a path"}]}
        return await real(relay, cipher, operation, payload)

    monkeypatch.setattr(workspace_transfer, "call_agent", call)
    monkeypatch.setattr(memory_transfer, "call_agent", call)
    directory = str(tmp_path / "destination" / bot.bot_key)
    status, reused, _ = await workspace_transfer.prepare_switch(
        db_session, bot, target, None, directory=directory, drain=True, presync=True
    )
    assert reused is False
    applies = [p for op, p in seen if op == "workspace-delta" and p["action"] == "apply"]
    assert [p["final"] for p in applies] == [True]
    assert (tmp_path / "destination" / bot.bot_key / "added.txt").exists()
    # 没有可用的样本：不估时间。
    assert bot.workspace_eta is None


@pytest.mark.parametrize("why", ["not-ready", "assistant", "no-baseline", "old-node", "shared"])
async def test_presync_is_skipped_when_it_does_not_apply(
    client, db_session, monkeypatch, tmp_path, why
):
    """用不上预同步的几种情况：一个字节都不往目标写，接着照常进隔离。"""
    import shutil

    from coreman.core.bots import workspace_delta, workspace_transfer

    if why == "assistant":
        bot, old, target, agents, seen = await _assistant_agents(
            client, db_session, tmp_path, monkeypatch
        )
        from coreman.core.db.models import Setting

        db_session.add(Setting(key="workspace_delta_sync", value="on"))
        await db_session.commit()
    else:
        bot, old, target, agents, seen = await _delta_agents(db_session, tmp_path, monkeypatch)
    directory = str(tmp_path / "destination" / bot.bot_key)
    real = workspace_transfer.call_agent

    async def call(relay, cipher, operation, payload=None):
        result = await real(relay, cipher, operation, payload)
        if operation == "ping" and why == "old-node" and relay.id == old.id:
            result = {k: v for k, v in result.items() if k != "workspace_delta"}
        if operation == "workspace-probe" and why == "shared" and payload["action"] == "check":
            # 目标说在它的目录里看得到源节点刚建的探测文件：两边是同一份目录。
            result = {**result, "found": True}
        return result

    monkeypatch.setattr(workspace_transfer, "call_agent", call)
    if why == "not-ready":
        # 初始化失败的员工靠切换离开这个状态：不做预同步，直接进隔离。
        bot.workspace_state = "failed"
        await db_session.commit()
    if why == "no-baseline":
        shutil.rmtree(directory)
    seen.clear()
    assert await workspace_delta.presync(db_session, bot, old, target, directory, None) is None
    operations = [op for op, _ in seen]
    assert not {"workspace-export", "workspace-delta", "workspace-pack"} & set(operations)
    if why in ("not-ready", "assistant"):
        # 连节点都不问。
        assert operations == []
    await db_session.commit()
    await db_session.refresh(bot)
    assert bot.workspace_phase is None
    assert bot.workspace_state == ("failed" if why == "not-ready" else "ready")


async def test_presync_does_not_hold_the_employee_row_across_node_calls(
    db_engine, db_session, monkeypatch, tmp_path
):
    """预同步期间员工照常工作：节点调用发出去的时候，别的会话拿得到员工这一行的锁。"""
    from sqlalchemy import select

    from coreman.core.bots import workspace_delta, workspace_transfer
    from coreman.core.db.models import Bot
    from coreman.core.db.session import make_session_factory

    bot, old, target, agents, seen = await _delta_agents(db_session, tmp_path, monkeypatch)
    real = workspace_transfer.call_agent
    factory = make_session_factory(db_engine)
    locked: list[str] = []

    async def call(relay, cipher, operation, payload=None):
        async with factory() as other:
            row = await other.scalar(
                select(Bot).where(Bot.id == bot.id).with_for_update(skip_locked=True)
            )
            if row is None:
                locked.append(operation)
        return await real(relay, cipher, operation, payload)

    monkeypatch.setattr(workspace_transfer, "call_agent", call)
    await db_session.refresh(bot, with_for_update=True)
    directory = str(tmp_path / "destination" / bot.bot_key)
    result = await workspace_delta.presync(db_session, bot, old, target, directory, None)
    assert result is not None and result.files == 2 and not result.mirrors
    assert locked == []
    # 做完重新加了锁：调用方（switch_relay）接着在锁里进隔离。
    async with factory() as other:
        row = await other.scalar(
            select(Bot).where(Bot.id == bot.id).with_for_update(skip_locked=True)
        )
        assert row is None


async def test_reaper_clears_the_presync_phase_of_a_lost_switch_job(db_session):
    from coreman.core.bots import workspace_delta, workspace_transfer

    bot, old, _ = await seed_bot(db_session)
    bot.workspace_phase = workspace_delta.PRESYNC_PHASE
    await db_session.commit()
    assert await workspace_transfer.release_fence(db_session, bot.id, "切换中断，请重试") is False
    await db_session.commit()
    await db_session.refresh(bot)
    assert bot.workspace_state == "ready" and bot.relay_server_id == old.id
    assert bot.workspace_phase == "切换中断，原绑定已保留"
    assert bot.workspace_error == "切换中断，请重试"
    # 别的 ready 员工（没在预同步）不受影响。
    bot.workspace_phase, bot.workspace_error = None, None
    await db_session.commit()
    assert await workspace_transfer.release_fence(db_session, bot.id, "切换中断，请重试") is False
    await db_session.commit()
    await db_session.refresh(bot)
    assert bot.workspace_phase is None and bot.workspace_error is None
```

追加到 `tests/integration/test_switch_jobs.py` 末尾（`_job`、`build_ctx`、`RelaySwitchHandler` 都已在这个文件里）：

```python


@pytest.mark.parametrize(
    "origin,expected",
    [("admin", True), ("auto", False), ("card", False)],
)
async def test_only_console_jobs_ask_for_a_presync(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    origin: str,
    expected: bool,
):
    """预同步期间员工照常接任务：只有管理台发起的切换这样做，额度引发的（自动、限流卡片）
    一开始就隔离。"""
    from coreman.core.bots import auto_switch_act
    from coreman.runtime.worker import relay_switch

    bot, _, _ = await seed_bot(db_session, model="claude-sonnet-5-5")
    target = await add_node_relay(db_session, name="target")
    user = await db_session.get(User, bot.created_by)
    job = await _job(db_session, bot, user, target.id)
    payload = {**job.payload, "origin": origin}
    if origin == "card":
        payload.pop("origin")
    job.payload = payload
    await db_session.commit()
    asked: list[dict] = []

    async def fake_switch(session, **kw):  # type: ignore[no-untyped-def]
        asked.append(kw)
        raise switch_relay.SwitchError(409, "到此为止")

    async def nothing(*args, **kw):  # type: ignore[no-untyped-def]
        return None

    monkeypatch.setattr(relay_switch, "switch_relay", fake_switch)
    monkeypatch.setattr(auto_switch_act, "recheck", nothing)
    monkeypatch.setattr(auto_switch_act, "relay_done", nothing)
    await RelaySwitchHandler().run(build_ctx(db_engine, job))
    (kw,) = asked
    assert kw["drain"] is True and kw["presync"] is expected
    assert kw["automatic"] is (origin == "auto")
```

- [ ] **Step 2: 跑测试确认失败**

Run: `uv run pytest tests/api/test_workspace_migration.py tests/integration/test_switch_jobs.py -q -k "two_pass or second_pass or presync or reaper_clears or quota_driven"`
Expected: 23 failed, 4 passed。这时就 PASS 的四条钉住的是今天的结果（额度引发的切换一开始就隔离、增量不成就整包），改完之后必须仍然 PASS：`test_only_switches_started_from_the_console_presync` 的 `[automatic]`、`[card]`，`test_quota_driven_switch_whose_incremental_pass_fails_completes_with_the_full_copy` 的两组。失败的原因：`TypeError: switch_relay() got an unexpected keyword argument 'presync'`（凡是经 `_background_switch(..., presync=True)` 的，含只改绑定那两组）、`TypeError: prepare_switch() got an unexpected keyword argument 'presync'`、`AttributeError: module 'coreman.core.bots.workspace_delta' has no attribute 'presync'` / `'PRESYNC_PHASE'` / `'PRESYNC_TIMEOUT'`、`KeyError: 'presync'`（切换作业的 3 条：作业还没把这个参数传给 `switch_relay`）。

- [ ] **Step 3: 预同步**

`coreman/core/bots/workspace_delta.py`。模块说明里补一段：

把

```python
拿清单跟自己那份比，只有新增和变了的文件经现有的整包通道传过去，源上已经没有的由目标删掉
（节点一侧见 runtime_daemon/delta.py）。

```

改成：

```python
拿清单跟自己那份比，只有新增和变了的文件经现有的整包通道传过去，源上已经没有的由目标删掉
（节点一侧见 runtime_daemon/delta.py）。

分两遍：第一遍（`presync`）在隔离之前做，员工照常干活，只增不删；第二遍（`sync_fenced`）在隔离、
等手上这一轮结束之后做，补第一遍之后的变化并删掉源上已经没有的，所以隔离多久只看这段时间改了
多少。第一遍只在管理台发起的切换里做：额度引发的切换（限流卡片、自动切换）时员工已经干不了活，
不隔离只会让新来的消息再撞一次限或者没有回音，它们只做第二遍。

```

import（三处）：

把

```python
from __future__ import annotations

import contextlib
import math
```

改成：

```python
from __future__ import annotations

import asyncio
import contextlib
import math
```

把

```python
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.assistants.records import is_assistant
from coreman.core.bots import workspace_transfer as transfer
from coreman.core.crypto import Cipher
```

改成：

```python
from sqlalchemy import select
from sqlalchemy.exc import InvalidRequestError
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.assistants.records import is_assistant
from coreman.core.bots import workspace_transfer as transfer
from coreman.core.bots.workspace import reserve_workspace
from coreman.core.crypto import Cipher
```

常量：

把

```python
RUNTIME_CAPABILITY = "workspace_delta_v1"
# 第一遍至少传了这么多，测出来的速度才拿来估第二遍。
```

改成：

```python
RUNTIME_CAPABILITY = "workspace_delta_v1"
# 预同步期间员工不隔离，工作目录面板上显示这一句。
PRESYNC_PHASE = "预同步文件（员工照常工作）"
PRESYNC_TIMEOUT = 20 * 60
# 第一遍至少传了这么多，测出来的速度才拿来估第二遍。
```

在 `discard_stage` 之后、`sync_fenced` 之前加：

把

```python
                "action": "abort",
            },
        )


async def sync_fenced(
```

改成：

```python
                "action": "abort",
            },
        )


async def presync(
    session: AsyncSession,
    bot: Bot,
    source: RelayServer,
    target: RelayServer,
    directory: str,
    cipher: Cipher | None,
    *,
    cancelled: asyncio.Event | None = None,
) -> Pass | None:
    """隔离之前先同步一遍，员工照常工作。调用方持有员工的行锁；用不上这条路时什么都不做。

    要做的话先提交一次（把行锁放掉，员工继续接任务；之后的节点调用都不在持锁时做），做完重新
    加锁并核对员工还在原处。没做成返回 None（隔离之后那一遍会把该传的都传了）；取消了、或这期间
    员工被别的操作动过，抛 409，这时员工没有被隔离，绑定也没变。

    这一遍不带会话状态镜像，目标节点只增不删。目标目录就是源目录本身（共享盘）时绝不能做：
    两边是同一份，员工还在往里写。
    """
    if is_assistant(bot) or bot.workspace_state != "ready" or not await enabled(session):
        return None
    origin = (bot.relay_server_id, bot.working_dir, bot.model)
    bot.workspace_phase = PRESYNC_PHASE
    await session.commit()
    transfer_id = str(uuid.uuid4())
    started: list[bool] = []

    async def first_pass() -> Pass | None:
        source_ping = await transfer.node_call(source, cipher, "ping")
        target_ping = await transfer.node_call(target, cipher, "ping")
        if not supported(source_ping, target_ping):
            return None
        info = await transfer.node_call(
            target, cipher, "workspace-info", {"working_dir": directory, "bot_id": str(bot.id)}
        )
        if not info.get("exists") or info.get("empty") or not info.get("owned"):
            return None
        if await transfer.shared_directory(bot, source, target, directory, cipher):
            return None
        started.append(True)
        return await run_pass(
            bot,
            source,
            target,
            directory,
            cipher,
            transfer_id=transfer_id,
            source_ping=source_ping,
            target_ping=target_ping,
            final=False,
            with_state=False,
        )

    result: Pass | None = None
    stopped = False
    work = asyncio.ensure_future(first_pass())
    waiter = asyncio.ensure_future(cancelled.wait()) if cancelled is not None else None
    try:
        async with asyncio.timeout(PRESYNC_TIMEOUT):
            await asyncio.wait(
                {work} if waiter is None else {work, waiter},
                return_when=asyncio.FIRST_COMPLETED,
            )
        if work.done():
            result = work.result()
        else:
            stopped = True
    except (ApiError, AgentError, TimeoutError, ValueError, KeyError, TypeError) as exc:
        log.warning(
            "workspace_presync_failed",
            bot_id=str(bot.id),
            error=type(exc).__name__,
            detail=getattr(exc, "detail", None),
        )
    finally:
        for pending in (work, waiter):
            if pending is not None and not pending.done():
                pending.cancel()
        await asyncio.gather(work, *([waiter] if waiter else []), return_exceptions=True)
    if result is None and started:
        await discard_stage(bot, target, directory, cipher, transfer_id)
    try:
        await session.refresh(bot, with_for_update=True)
    except InvalidRequestError as exc:
        # 这期间员工被删掉了。
        raise ApiError(409, 409, "迁移状态已变化，请刷新后重试") from exc
    moved = (bot.relay_server_id, bot.working_dir, bot.model) != origin
    if bot.workspace_phase == PRESYNC_PHASE:
        bot.workspace_phase = None
    if stopped or moved or bot.workspace_state != "ready":
        await session.commit()
        raise ApiError(
            409, 409, "切换已取消，原绑定已保留" if stopped else "迁移状态已变化，请刷新后重试"
        )
    # 提交时放掉了目标目录的占用检查锁：重新占上，和没做预同步时进入隔离的状态一样。
    await reserve_workspace(session, target.id, directory, bot_id=bot.id)
    if result is not None:
        log.info(
            "workspace_presynced",
            bot_id=str(bot.id),
            files=result.files,
            size=result.size,
            skipped=result.skipped,
            seconds=round(result.seconds, 1),
        )
    return result


async def sync_fenced(
```

这个函数里每一处的理由：

- 第一条 `if` 只读内存里的行和一行设置，不提交、不调节点：开关关着时 `prepare_switch` 的流程与今天逐行相同。
- 提交放在任何节点调用之前：调用方（`switch_relay`）进来时持有员工的行锁，预同步可能要二十分钟，不能带着它等节点。提交同时放掉了 `target_path` 取的目标目录占用锁，最后的 `reserve_workspace` 把它重新占上。
- 节点够不够格、目标有没有本员工的副本、是不是共享盘，都在 `first_pass` 里（已经放掉锁之后）问。`shared_directory` 说两边是同一份目录时一定不做：那是员工正在用的目录。它出错、节点不支持探测（抛 `ApiError`）也不做。
- `origin` 里有 `model`：`switch_relay` 进 `prepare_switch` 之前已经按当时的模型算好了换过去用的模型，预同步期间有人改了模型的话，接着换会把那次改动盖掉。
- 员工被删时 `session.refresh` 抛 `InvalidRequestError`，转成同一句 409。
- 取消与超时都会取消还在跑的 `first_pass`；已经开始的那一遍在目标节点留下的暂存目录由 `discard_stage` 删掉（`started` 为空说明连比对都没开始，不发这条命令——目标可能是不认识它的旧节点）。

- [ ] **Step 4: `prepare_switch` 在隔离之前调它**

`coreman/core/bots/workspace_transfer.py` 的 `prepare_switch`。签名与说明（都接在任务 5 加的那两处后面）：

把

```python
    notes: dict[str, Any] | None = None,
) -> tuple[str, bool, set[uuid.UUID]]:
```

改成：

```python
    notes: dict[str, Any] | None = None,
    presync: bool = False,
) -> tuple[str, bool, set[uuid.UUID]]:
```

把

```python
    `notes["skills_present"]`（见 workspace_delta.skills_present），调用方据此不再重装它们。
```

改成：

```python
    `notes["skills_present"]`（见 workspace_delta.skills_present），调用方据此不再重装它们。

    `presync=True`（管理台发起的后台切换）：隔离之前先增量同步一遍，员工照常工作（见
    workspace_delta.presync）。额度引发的切换不传它：那时员工已经干不了活，一开始就隔离。
```

隔离之前：

把

```python
    operation_id = uuid.uuid4()
    bot.workspace_eta = None
    bot.workspace_state, bot.workspace_error = "migrating", None
```

改成：

```python
    presynced = None
    if presync and drain and old is not None and not same_directory and mode == "copy":
        # 增量同步的第一遍：隔离之前做，员工照常工作（用不上时什么都不做，见 workspace_delta）。
        presynced = await workspace_delta.presync(
            session, bot, old, target, directory, cipher, cancelled=cancelled
        )
    operation_id = uuid.uuid4()
    bot.workspace_eta = None
    bot.workspace_state, bot.workspace_error = "migrating", None
```

把预同步的结果交给隔离之后那一遍：

把

```python
                    baseline=occupied and bool(info.get("owned")),
                    presynced=None,
                    with_state=mirroring,
```

改成：

```python
                    baseline=occupied and bool(info.get("owned")),
                    presynced=presynced,
                    with_state=mirroring,
```

- [ ] **Step 5: 切换作业断在预同步时换掉那句进度**

同一个文件的 `release_fence`（reaper 和切换作业的异常处理都调它）：

把

```python
    bot = await session.get(Bot, bot_id, with_for_update=True, populate_existing=True)
    if bot is None or bot.workspace_state != "migrating":
        return False
    bot.workspace_state, bot.workspace_phase = "ready", "切换中断，原绑定已保留"
```

改成：

```python
    from coreman.core.bots.workspace_delta import PRESYNC_PHASE

    bot = await session.get(Bot, bot_id, with_for_update=True, populate_existing=True)
    if bot is not None and bot.workspace_state == "ready" and bot.workspace_phase == PRESYNC_PHASE:
        # 断在增量同步的第一遍：那时还没隔离，只把「预同步」这句进度换掉。
        bot.workspace_phase, bot.workspace_error = "切换中断，原绑定已保留", reason
        return False
    if bot is None or bot.workspace_state != "migrating":
        return False
    bot.workspace_state, bot.workspace_phase = "ready", "切换中断，原绑定已保留"
```

- [ ] **Step 6: `switch_relay` 把开关传下去，切换作业只为管理台发起的打开它**

`coreman/core/bots/switch_relay.py`。签名与说明开头（新参数加在最后；引用的是返回类型与说明的第一行）：

把

```python
) -> SwitchResult:
    """把机器人换到 `target` 上（可同时指定模型），成功返回换前换后的快照。

```

改成：

```python
    presync: bool = False,
) -> SwitchResult:
    """把机器人换到 `target` 上（可同时指定模型），成功返回换前换后的快照。

    `presync=True`（管理台发起的后台切换）：要搬文件时，隔离之前先增量同步一遍，员工照常工作
    （见 workspace_delta.presync）；额度引发的切换不传。

```

调 `prepare_switch` 处。这个函数前面先试只改绑定的快路：取锁之前的现场确认 `ready = await rebind.ready(...)`，锁住员工后 `rebind_bound(...)` 改成了就已经返回，走不到这里——所以最后是只改绑定的切换不会先预同步。走到这里而 `ready` 不为空，说明现场确认过目标看得到同一份目录、只是锁里没能只改绑定：目录是同一份，不预同步：

把

```python
                rebound=pending,
                notes=notes,
            )
```

改成：

```python
                rebound=pending,
                notes=notes,
                # 取锁之前的现场确认说过「目标看得到同一份目录」（ready）却没能只改绑定的：
                # 目录是同一份，没有东西可预同步。
                presync=presync and ready is None,
            )
```

`coreman/runtime/worker/relay_switch.py`，调 `switch_relay` 处：

把

```python
                    automatic=auto,
                )
```

改成：

```python
                    automatic=auto,
                    # 管理台发起的切换：员工还在正常干活，隔离之前先同步一遍文件。额度引发的
                    # （限流卡片、自动切换）不做：那时员工已经干不了活，一开始就隔离。
                    presync=admin,
                )
```

- [ ] **Step 7: 跑测试确认通过，并跑回归**

Run: `uv run pytest tests/api/test_workspace_migration.py tests/integration/test_switch_jobs.py tests/integration/test_rate_limit_switch.py tests/integration/test_auto_switch_act.py tests/integration/test_auto_switch_turns.py tests/integration/test_cron_handler.py tests/api/test_switch_jobs_api.py -q`
Expected: 全部 PASS，不需要改任何已有断言。

- [ ] **Step 8: 整个 `tests/unit` 目录跑一遍**

Run: `uv run pytest tests/unit -q`
Expected: 全部 PASS。

- [ ] **Step 9: 静态检查**

Run: `uv run ruff check coreman tests/api/test_workspace_migration.py tests/integration/test_switch_jobs.py && uv run ruff format --check coreman tests/api/test_workspace_migration.py tests/integration/test_switch_jobs.py && uv run mypy coreman`

- [ ] **Step 10: Commit**

```bash
git add coreman/core/bots/workspace_delta.py coreman/core/bots/workspace_transfer.py coreman/core/bots/switch_relay.py coreman/runtime/worker/relay_switch.py tests/api/test_workspace_migration.py tests/integration/test_switch_jobs.py
# 标题：feat(runtime): 管理台发起的切换在隔离之前先同步一遍文件，隔离只覆盖之后的变化
git commit -F <提交信息文件>
```

---

### Task 7: 网关——「正在换运行时」的提示带上大约还要多久

第 0 期加的提示是「正在换运行时，换好后自动处理这条消息，不用重发。」每个会话每次迁移说一次。现在第二遍同步开始后平台知道大约还要多久（`bots.workspace_eta`）：这时来的消息改说「预计还要大约 N 秒，换好后自动处理这条消息」，N 按 5 秒向上取整、最少 5 秒。这是按第一遍的速度估的，文案把它说成预计，不把「N 秒后处理」当成承诺；没有估计、估的时间已经过了，或员工不在迁移中，都用原来那句。只改绑定的切换（第 3b 期）不隔离员工，根本不会出这句提示。

这句提示只有一个出处：`coreman/runtime/gateway_common/inbound.py` 的 `_notice_migrating`（员工处于 `migrating` 时到达的消息）。第 2b 期加的几条等待路径不发它：自动切换的作业还在排队或进行时被认领的消息，由 `capacity.py` 每 15 秒放回队列（只在载荷上记 `queued_migrating`，不出声）；等额度的消息另有自己的说明。本任务不动那些路径。预计时间只在做过预同步的切换里才有（管理台发起的），所以额度引发的切换提示不变。

**Files:**
- Modify: `coreman/runtime/gateway_common/inbound.py`（import、新增 `_switch_seconds`、`_notice_migrating`）
- Modify: `coreman/core/i18n/messages.py`（`zh`、`ja`）
- Test: `tests/integration/test_busy_choice.py`（追加）

**Interfaces:**
- Consumes（任务 4）：列 `bots.workspace_eta`（任务 6 之后才会被写入）。
- Produces: 文案键 `switch_in_progress_eta`（参数 `seconds`）；`async inbound._switch_seconds(session, bot_id) -> int | None`。`_notice_migrating` 的签名不变。`inbound` 模块顶层多一个名字 `utcnow`（`coreman.core.timeutils.utcnow`），测试替换它来定住时间。

- [ ] **Step 1: 写失败的测试**

`tests/integration/test_busy_choice.py`。文件开头的 import 加上 `pytest`：

把

```python
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from sqlalchemy import select, update
```

改成：

```python
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import select, update
```

追加到 `tests/integration/test_busy_choice.py` 末尾（与上面的最后一个测试之间空两行）：

```python


NOON = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    "seconds,expected",
    [(None, None), (42, 45), (40, 40), (3, 5), (0, None), (-30, None)],
)
async def test_migration_notice_says_how_long_when_an_estimate_exists(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    seconds: int | None,
    expected: int | None,
) -> None:
    from coreman.runtime.gateway_common import inbound

    monkeypatch.setattr(inbound, "utcnow", lambda: NOON, raising=False)
    bot, _, _ = await seed_bot(db_session)
    bot.workspace_state, bot.workspace_operation_id = "migrating", uuid.uuid4()
    if seconds is not None:
        bot.workspace_eta = NOON + timedelta(seconds=seconds)
    await db_session.commit()
    await _say(db_session, bot, "在吗")
    notice = await db_session.scalar(
        select(OutboxItem).where(OutboxItem.dedupe_key.startswith("migrating:"))
    )
    assert notice is not None
    text = (
        msg("switch_in_progress")
        if expected is None
        else msg("switch_in_progress_eta", seconds=expected)
    )
    assert notice.payload["markdown"] == text
    if expected is not None:
        # 说的是预计，不是保证；「换好后自动处理」那半句与原来一样。
        assert f"预计还要大约 {expected} 秒" in text and "换好后自动处理这条消息" in text


async def test_migration_notice_with_an_estimate_on_feishu_quotes_with_text(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coreman.runtime.gateway_common import inbound

    monkeypatch.setattr(inbound, "utcnow", lambda: NOON, raising=False)
    bot, _, _ = await seed_bot(db_session)
    bot.workspace_state = "migrating"
    bot.workspace_eta = NOON + timedelta(seconds=18)
    await db_session.commit()
    snapshot = SimpleNamespace(id=bot.id, bot_key=bot.bot_key, welcome_message=None)
    message = SimpleNamespace(
        platform="feishu", chat_id="oc_demo", reply_context={"message_id": "om_demo"}
    )
    await inbound._notice_migrating(db_session, snapshot, message, "oc_demo", uuid.uuid4())  # type: ignore[arg-type]
    await db_session.commit()
    item = await db_session.scalar(
        select(OutboxItem).where(OutboxItem.dedupe_key.startswith("migrating:"))
    )
    assert item is not None
    # 飞书引用回复读的是 text。
    assert item.payload == {"text": msg("switch_in_progress_eta", seconds=20), "_reply": True}


async def test_estimate_left_over_from_an_earlier_switch_is_not_used(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """估计时间只在迁移中才看：上一次留下的（员工已经回到 ready）不会被说出去。"""
    from coreman.runtime.gateway_common import inbound

    monkeypatch.setattr(inbound, "utcnow", lambda: NOON, raising=False)
    bot, _, _ = await seed_bot(db_session)
    bot.workspace_eta = NOON + timedelta(seconds=60)
    await db_session.commit()
    assert await inbound._switch_seconds(db_session, bot.id) is None
    bot.workspace_state = "migrating"
    await db_session.commit()
    assert await inbound._switch_seconds(db_session, bot.id) == 60


def test_estimate_wording_exists_in_both_languages() -> None:
    assert "预计还要大约 15 秒" in msg("switch_in_progress_eta", "zh", seconds=15)
    assert "15" in msg("switch_in_progress_eta", "ja", seconds=15)
    assert msg("switch_in_progress_eta", "ja", seconds=15) != msg(
        "switch_in_progress_eta", "zh", seconds=15
    )
```

- [ ] **Step 2: 跑测试确认失败**

Run: `uv run pytest tests/integration/test_busy_choice.py -q -k "estimate"`
Expected: 6 failed, 3 passed。`[42-45]`、`[40-40]`、`[3-5]` 三组和飞书那条、两种语言那条 FAIL（`KeyError: 'switch_in_progress_eta'`），`test_estimate_left_over_from_an_earlier_switch_is_not_used` FAIL（`AttributeError: ... has no attribute '_switch_seconds'`）；`[None-None]`、`[0-None]`、`[-30-None]` 三组这时就是 PASS——它们钉住没有估计时提示不变。

- [ ] **Step 3: 文案**

`coreman/core/i18n/messages.py`，`zh` 表：

把

```python
        "switch_in_progress": "正在换运行时，换好后自动处理这条消息，不用重发。",
```

改成：

```python
        "switch_in_progress": "正在换运行时，换好后自动处理这条消息，不用重发。",
        "switch_in_progress_eta": (
            "正在换运行时，预计还要大约 {seconds} 秒，换好后自动处理这条消息，不用重发。"
        ),
```

`ja` 表：

把

```python
        "switch_in_progress": (
            "ランタイムを切り替え中です。完了後にこのメッセージを自動で処理しますので、再送は不要です。"
        ),
```

改成：

```python
        "switch_in_progress": (
            "ランタイムを切り替え中です。完了後にこのメッセージを自動で処理しますので、再送は不要です。"
        ),
        "switch_in_progress_eta": (
            "ランタイムを切り替え中です。あと約 {seconds} 秒の見込みです。"
            "完了後にこのメッセージを自動で処理しますので、再送は不要です。"
        ),
```

- [ ] **Step 4: 提示里带预计时间**

`coreman/runtime/gateway_common/inbound.py`。import（两处）：

把

```python
from __future__ import annotations

import uuid
from typing import Any, Protocol
```

改成：

```python
from __future__ import annotations

import math
import uuid
from typing import Any, Protocol
```

把

```python
from coreman.core.logging import get_logger
from coreman.core.wecom.messages import InboundMessage, text_of
```

改成：

```python
from coreman.core.logging import get_logger
from coreman.core.timeutils import utcnow
from coreman.core.wecom.messages import InboundMessage, text_of
```

在 `_notice_migrating` 之前加 `_switch_seconds`：

把

```python
    return row.workspace_operation_id or uuid.UUID(int=0)


async def _notice_migrating(
```

改成：

```python
    return row.workspace_operation_id or uuid.UUID(int=0)


async def _switch_seconds(session: AsyncSession, bot_id: uuid.UUID) -> int | None:
    """这次换运行时估计还要多少秒（按 5 秒向上取整）；没有估计、或估的时间已经到了返回 None。"""
    from sqlalchemy import select

    from coreman.core.db.models import Bot

    eta = await session.scalar(
        select(Bot.workspace_eta).where(Bot.id == bot_id, Bot.workspace_state == "migrating")
    )
    if eta is None:
        return None
    left = (eta - utcnow()).total_seconds()
    return None if left <= 0 else max(5, math.ceil(left / 5) * 5)


async def _notice_migrating(
```

`_notice_migrating`：

把

```python
    """换运行时期间来的消息：每个会话每次迁移只说一次「换好后自动处理」。"""
    target: dict[str, Any] = {"chat_id": message.chat_id}
    payload: dict[str, Any] = {"markdown": msg("switch_in_progress")}
    message_id = message.reply_context.get("message_id")
    if message.platform == "feishu" and message_id:
        # 飞书引用回复读的是 text，不读 markdown。
        target["message_id"] = message_id
        payload = {"text": msg("switch_in_progress"), "_reply": True}
```

改成：

```python
    """换运行时期间来的消息：每个会话每次迁移只说一次「换好后自动处理」。估得出还要多久时
    （增量同步的第二遍开始之后）说「预计还要大约 N 秒」：是估计，不是保证。"""
    seconds = await _switch_seconds(session, bot.id)
    text = (
        msg("switch_in_progress")
        if seconds is None
        else msg("switch_in_progress_eta", seconds=seconds)
    )
    target: dict[str, Any] = {"chat_id": message.chat_id}
    payload: dict[str, Any] = {"markdown": text}
    message_id = message.reply_context.get("message_id")
    if message.platform == "feishu" and message_id:
        # 飞书引用回复读的是 text，不读 markdown。
        target["message_id"] = message_id
        payload = {"text": text, "_reply": True}
```

- [ ] **Step 5: 跑测试确认通过，并跑回归**

Run: `uv run pytest tests/integration/test_busy_choice.py tests/integration/test_busy_merge.py tests/integration/test_feishu_topics.py tests/integration/test_assistant_sealed_inbound.py tests/unit/test_messages.py -q`
Expected: 全部 PASS，不需要改任何已有断言。

- [ ] **Step 6: 整个 `tests/unit` 目录跑一遍**

Run: `uv run pytest tests/unit -q`
Expected: 全部 PASS（`_notice_migrating` 里往出站消息写的仍是原来那个 `payload` 变量，没有新增对封存内容列的引用；台账报错的话按报错登记并在汇报里写明）。

- [ ] **Step 7: 静态检查**

Run: `uv run ruff check coreman tests/integration/test_busy_choice.py && uv run ruff format --check coreman tests/integration/test_busy_choice.py && uv run mypy coreman`

- [ ] **Step 8: Commit**

```bash
git add coreman/runtime/gateway_common/inbound.py coreman/core/i18n/messages.py tests/integration/test_busy_choice.py
# 标题：feat(gateway): 换运行时期间的提示在估得出时说大约还要多少秒
git commit -F <提交信息文件>
```

---

### Task 8: 文档、更新日志、静态检查

文档按建成的代码写：动笔之前把任务 1～7 提交的代码过一遍（`git log --stat <本期第一个提交>^..HEAD`），下面每一句与代码不符的以代码为准改掉，并在汇报里列出改了哪几句。

**Files:**
- Modify: `docs/features/runtime-auto-switch.md`（文件末尾加一节）
- Modify: `runtime_daemon/README.md`（config.json 可选键的表格加一行）
- Modify: `CHANGELOG.md`（`## [Unreleased]` → `### Added` 的最前面）

- [ ] **Step 1: 功能说明**

追加到 `docs/features/runtime-auto-switch.md` 末尾（这个文件按期分节；前面各期的内容不动，加在第 3b 期那一节的后面）：

```markdown

## 跨存储：两遍增量同步（第 4a 期）

员工换到另一台存储不相通的节点时，今天是整包复制：源目录打成一个压缩包传过去，目标目录整个换掉，从开始到结束员工都不接任务。打开 `workspace_delta_sync` 之后：

- **只传有变化的文件。** 员工换走之后，原来那台节点上的工作目录原样留着；再换回去时它就是基准。源节点出清单，目标节点拿清单跟自己那份比，只有新增和变了的文件传过去（走的还是原来的压缩包通道，经平台中转或同一网络区内直连），源上已经没有的由目标删掉。
- **管理台发起的切换分两遍。** 先在不隔离的情况下同步一遍，员工照常工作；然后隔离、等手上这一轮结束，再补这期间的变化。隔离多久只看第二遍要传多少。
- **提示带预计时间。** 隔离期间来的消息原来回「正在换运行时，换好后自动处理这条消息，不用重发。」第二遍算出要传多少、又有第一遍测出来的速度时，改成「正在换运行时，预计还要大约 N 秒，换好后自动处理这条消息，不用重发。」N 是按第一遍的速度估的，只是预计；这一遍改走整包复制时估计撤掉，之后来的消息回到原来那句。
- **开发模式的 worktree 跟着走。** `.coreman-worktrees/` 随增量同步带过去，目标上自动把 Git 记的路径改成新的；员工自己用 `git worktree add` 建在工作目录里的也一样。
- **技能不再一律重装。** 技能的文件在工作目录里（`.agents/skills/`、`.mcp.json`），随文件到了目标的保持「已安装」；文件没到的、之前就装失败的照旧重装。需要 OAuth 授权的 MCP 技能换实例后仍要重新授权（授权是按实例记的）。

### 什么时候用得上

三个条件都满足才走增量：设置项 `workspace_delta_sync` 为 `on`；源、目标两台节点都已升级（`ping` 报 `workspace_delta`）；目标目录里已经有这位员工的副本（它以前在那台节点上待过，目录里有它的所有权标记）。否则照旧整包复制，第一次换到一台新节点也是整包。

增量这一遍任何一步没做成（节点报错、超时、答得不像样、超过迁移上限），同一次切换里自动改走整包复制，结果与今天的整包复制相同：目标目录被整个换掉，增量做到一半留下的东西不会留着。只有整次切换的总时限（25 分钟）到了不会改走，照今天的超时处理：绑定不变，员工回到原来的运行时上。

工作目录就是同一份（同一节点、共享盘）的切换不复制文件，与这个开关无关。个人助理换运行时不带目录内容，也与它无关。

### 两遍：只有管理台发起的切换

第一遍（预同步）期间员工没有被隔离，新消息照常处理。所以它只用在「员工还能干活」的切换上：管理台或命令行发起的后台切换。下面这些只做隔离内的一遍（仍然只传有变化的文件）：

- 额度用完时平台自己排的切换、限流切换卡片排的切换：这时员工的账号已经没额度了，不隔离只会让新来的消息再撞一次限，或者在队列里等着却收不到「正在换运行时」的提示。
- 不带 `background` 的同步切换接口。

和「同一份目录只改绑定」（上一节）的关系：换运行时先看能不能只改绑定，能就只改绑定——没有隔离，也没有任何文件同步，这一节的东西都用不上。目标看得到同一份目录、却没能只改绑定的切换（比如有技能安装在排队），照原来的流程换，也不预同步：目录是同一份，没有东西可同步。只改绑定之后还没接过来的会话（原生记录还在更早的实例上），之后再做一次跨存储的切换时，不论文件走增量还是整包，都照上一节说的从那个实例取。

预同步期间员工没有被隔离，平时由隔离挡住的事都照常发生，之后那一遍补齐：

- 对话、定时任务照常跑，照常改文件。
- 技能照常安装；装到一半时第一遍可能带走半截文件，隔离后等它装完，第二遍带走装好的。
- 后台任务照常跑，切换完成时与今天一样关掉。
- 记忆不随同步走，隔离后照常回收、部署。
- 同一台节点上的目录操作是排队做的：源节点出清单、目标节点比对可能各要几分钟（都要算哈希），这期间这两台节点上别的员工的文件管理、技能安装、换机要等它；对话不受影响。

预同步的规矩：

- 只增不删：只把新增的、内容变了的文件放到目标上；要删的、类型变了要先删才放得下的，都留给隔离之后那一遍。
- 员工途中改掉、删掉的文件跳过，不算失败，第二遍补。
- 不带会话状态镜像（见下）。
- 目标目录就是员工正在用的那份目录（共享盘）时不做；节点不支持、目标没有本员工的副本、出错、超过 20 分钟，都跳过预同步，切换照常进行（只有隔离内那一遍）。
- 预同步期间取消切换，员工从未被隔离，绑定不变。
- 预同步期间员工没被隔离，别的操作可以改它。如果它被换到了别处、改了工作目录或模型、进入了别的工作目录操作，或被删了，这次切换停下（「迁移状态已变化，请刷新后重试」），不会把那次改动盖掉。

### 和整包复制不一样的地方

- 目标目录是就地更新的，不再整个换掉：目标上原有的依赖目录（`node_modules`、`.venv` 等）、`.env` 这类不随同步走的东西会留着。源目录里的这些东西仍然不带过去（第 4b 期处理依赖）。凭据名的文件（`.env*`、密钥等）在目标上只收不删：源上被 Git 跟踪的会带过去，目标上原有、源上没有的留着。
- 有远端的 Git 仓库不再由目标节点重新克隆，`.git` 和别的文件一样按内容比对。基准是以前整包复制克隆出来的话，第一次增量 `.git` 基本要全传。目标上 `.git` 里留着的锁文件（崩掉的 Git 进程留下的）会被清掉。
- 工作目录超过迁移上限（经平台中转 5 万个文件或 4G，局域网直连 20 万个文件或 32G，这时 `.git` 也计入）时做不了增量，改走整包复制。
- 目标上原有的记忆文件（`.coreman-memory/*.md`）在最后一遍清掉，随后照常由平台部署记忆快照。
- 被一遍没收尾的增量同步动过的目录（预同步之后切换被取消、最后一遍中途失败）内容是半新半旧的，节点把它标成「同步到一半」。之后对它「使用已有目录」会被拒绝（「目标目录里是一次没做完的增量同步留下的内容……请选择复制当前文件」）；「复制当前文件」照常可用，做完标记就没有了。

### 会话状态镜像（第 3a 期）在增量同步里

- 镜像只随隔离之后那一遍走：那时手上的轮次都结束了。带不带、带哪些会话，规矩与整包复制完全一样（两台节点都报 `workspace_state`，只带完整的会话镜像，45 秒预算）。
- 哪些会话不用再逐个搬，也和整包复制一样判断：源节点说镜像与原生文件一致、镜像确实在这一遍到了目标、文件落位之后目标节点确认它打得开。
- 带着镜像打包时节点报「源文件在复制时发生变化」，不带镜像再做一遍增量（只重来这一次）。
- 最后一遍做完，目标上的 `.coreman-state/` 只剩这一遍带来的内容：目标上次留下的镜像不论这次带没带镜像都会清掉（和整目录替换的结果一样），不会被当成会话的最新状态恢复出去。

### 设置

| 设置项 | 取值 | 默认 | 说明 |
|---|---|---|---|
| `workspace_delta_sync` | `off` / `on` | `off` | 换运行时用增量同步。设置页上没有它，用命令行或接口改：`coreman settings set workspace_delta_sync=on`，或 `PUT /api/admin/settings` |

节点的 `config.json` 里 `"workspace_delta": false` 可以让某一台不参与（平台对它照旧整包复制），改完重启守护进程。

### 进度在哪看

切换对话框的步骤里多了「同步改动的文件」「文件已同步（N 秒）」；做过预同步的切换依次是「预同步文件（员工照常工作）」「同步改动的文件（预同步已用 N 秒）」「同步改动的文件（M 项，预计 N 秒）」（估得出时间时）「文件已同步（预同步 N 秒，隔离内 M 秒）」。服务端日志里每次增量同步有一条 `workspace_delta_synced`（文件数、字节数、两遍各用多久）；预同步做完有 `workspace_presynced`，没做成有 `workspace_presync_failed`；改走整包复制时有 `workspace_delta_fallback`。

### 安全

目标目录里是员工上次留下的东西，员工写得到它（包括上次换走之后还在跑的进程）。目标节点在这个目录里比对、删除、放文件，都是从工作目录起逐级打开目录（不跟随链接）再操作，不按路径先检查后动手：中途被换成链接的目录打不开，这一遍就失败、改走整包复制，不会删到或写到目录外面。没有这套系统接口的平台上节点不声明这项能力。收尾的两步——写所有权标记与整理指令文件、`git worktree repair`——沿用整包复制与初始化已有的代码。

### 打开之前

下面这些只能在真机上检查，**目前一项都没有做过**。先只让一对节点参与：只升级这两台，或在其它已升级的节点上加 `"workspace_delta": false`。

1. 一个有 Git 仓库和若干大文件的员工，来回切两次，核对第二次只传了改动的文件，目标目录内容与源一致。
2. 员工正在跑一轮长任务时从管理台发起切换：预同步期间它照常回复，隔离时间明显短于整包复制；隔离期间发消息，提示里的预计时间大致对得上。
3. 开发模式的会话切过去之后，在它的 worktree 里 `git status` 正常（各节点的 Git 不低于 2.30）。
4. 很大的目录第一次出清单、第一次比对，要给每个文件（含 `.git`）算哈希：确认在节点命令的时限（950 秒）之内，记下 20 万个文件时守护进程的内存。
5. 办公室节点之间直连路由下的增量同步。
6. 网络存储（NAS）上按目录逐级打开、改名落位的耗时。
7. 会话状态镜像开着时：会话切过去之后原生续聊。
8. 预同步进行时，在源节点和目标节点上各找另一位员工打开文件管理、装一个技能：记下要等多久，确认对话不受影响。
9. 先把员工只改绑定到共享盘上的另一台（留一个还没接过来的会话），再用增量换到第三台：那个会话在第三台上原生续聊。

### 升级说明

- 需要升级运行时节点。没升级的节点不报 `workspace_delta`，平台对它照旧整包复制；新旧节点可以混用，平台和节点谁先升级都可以。
- 平台先升级、设置项保持 `off` 时，发给节点的命令与升级前完全一样；平台多做的只有每次要搬文件的切换读一次这个设置。
- 数据库迁移 `0147`：`bots.workspace_eta`，只加一列，上一个版本可以和它并存。
- 新旧版本的平台进程可以混跑：旧版本的 worker 执行切换作业时就是原来的整包复制，没有预同步。旧版本的进程不认识两样东西——「预同步文件（员工照常工作）」这句进度（作业断在预同步时会留到下一次切换）和预计时间那一列（不会替你清空）——所以建议平台的每个进程都升完再打开开关。
- 回滚：先把开关关掉。节点或平台回滚之后，「同步到一半的目录不能使用已有目录」这条保护不再生效，回滚前对这样的目录做一次「复制当前文件」的切换，或不要对它们用「使用已有目录」。

### 已知局限

- 额度引发的切换（自动切换、限流卡片）没有预同步，也就没有预计时间。
- 预同步时员工没有被隔离：如果这时它的账号恰好没额度（管理员正是因此手动挪它），新消息照旧撞限；全平台自动切换为「开」时，这些消息会等在这次切换后面，但预同步期间收不到「正在换运行时」的提示。
- 被没收尾的增量同步动过的目录不能再「使用已有目录」，只能「复制当前文件」；切换预览不会提前说明这一点，要到执行时才报。
- 目标节点上 Git 低于 2.30、或主仓库配置里有被守护进程拒绝的执行类设置时，worktree 的路径改不过来，开发模式的会话在目标上会重新建 worktree。
- 守护进程重启后的第一次同步要重新给所有文件算哈希（缓存在内存里）。
- 目标目录里有删不掉的东西（只读目录、别的用户的文件）时增量做不成，改走整包复制。
- 预计时间是按第一遍的速度估的，网络波动时不准；第一遍传得不到 256KB 时不估。
- 预同步期间，源节点和目标节点各有一次可能很长的目录操作，这两台节点上别的员工的目录操作（文件管理、技能安装、换机、只改绑定前的探测）要排在它后面；等得太久的会超时（只改绑定的探测超时后退回原来的流程）。
- 平台只凭「目标目录里有这个技能的文件」保留技能，不比对技能版本：`bot_skills.version` 记的版本以源目录里的实际文件为准（换机前就是这样）。
```

- [ ] **Step 2: 节点配置键**

`runtime_daemon/README.md` 的「config.json 里的可选键」表格，在 `state_mirror_max_bytes` 那一行之后加一行：

把

```markdown
| `state_mirror_max_bytes` | 一个会话的原生文件超过这么多字节就不镜像，默认 1073741824（1 GiB） |
```

改成：

```markdown
| `state_mirror_max_bytes` | 一个会话的原生文件超过这么多字节就不镜像，默认 1073741824（1 GiB） |
| `workspace_delta` | `false` 时本节点不参与换运行时的增量同步（不声明 `workspace_delta_v1`，`ping` 的 `workspace_delta` 为 0，并拒绝 `workspace-delta` / `workspace-skills`），平台对它照旧整包复制。默认参与；助理专用实例始终不参与（见 `docs/features/runtime-auto-switch.md`「跨存储：两遍增量同步」） |
```

- [ ] **Step 3: 更新日志**

`CHANGELOG.md` 的 `## [Unreleased]` → `### Added` 下，加在最前面（下面引用的三行是这一节的开头，前面各期往这里加的条目都在它之后）：

把

```markdown
## [Unreleased]

### Added

```

改成：

```markdown
## [Unreleased]

### Added

- Runtime switching across storage: incremental sync (needs runtime nodes upgraded; off by default). With the platform setting `workspace_delta_sync` at `on` (`coreman settings set workspace_delta_sync=on` or `PUT /api/admin/settings`; no control on the settings page), a switch to a node that already holds the employee's previous copy of the working directory no longer ships the whole directory: the source node lists its files (`workspace-export` with `delta`), the target node compares the list with its own copy (`workspace-delta`), only new and changed files travel through the existing pack channel (relayed through the platform or pulled directly between nodes in the same network zone), and files that no longer exist on the source are removed on the target. The target directory is updated in place: dependency directories, `.env` files and other content that does not travel stay as they were on the target. While the setting is `off`, when either node does not report `workspace_delta`, when the target has no copy yet, or when any step of the incremental pass fails, the switch uses the full pack copy exactly as before (the full copy replaces the target directory, so nothing a failed incremental pass left behind survives).
- Two passes for switches started from the console or CLI (background switch jobs with `origin: "admin"`): a first pass runs before the employee is fenced, while it keeps working — it only adds and updates files, never deletes — and a second pass after the fence carries what changed in between and removes what the source no longer has, so the fence lasts as long as the second pass. Quota-driven switches (automatic switching, the rate-limit card) and the synchronous switch API run only the fenced pass: the employee cannot work at that point, and leaving it unfenced would let new messages hit the limit again or wait without the "switching runtimes" notice. A directory touched by a pass that never finished is reported as partial by the node; "use the existing directory" refuses it, "copy current files" completes it.
- Incremental sync and the session state mirror: `.coreman-state/` travels only with the fenced pass, selected and budgeted exactly as on the full copy; a session is skipped by the per-session copy under the same three-way rule (source says current, the mirror arrived in this pass, the target confirms it can read it); a pass that fails because a file changed while packing with the mirror is retried once without it; after the fenced pass the target keeps only the mirror content that arrived in it.
- With incremental sync on, dev-mode worktrees (`.coreman-worktrees/`) and worktrees the employee created inside its working directory travel with the files and are re-pointed on the target with `git worktree repair`; installed skills whose files are present on the target after the copy (asked through the new node operation `workspace-skills`) stay installed instead of being marked failed and reinstalled — skills whose files are missing, and ones that had already failed, are reinstalled as before.
- The "switching runtimes" notice sent to a conversation's first message during a switch states an estimate ("about N more seconds expected", then the unchanged promise that the message is handled once the switch is done) once the second pass knows how much is left and the first pass measured a transfer speed; otherwise the notice is unchanged. The estimate is cleared when the pass falls back to the full copy and when the switch finishes, fails or its job is lost. New column `bots.workspace_eta` (migration `0147`, additive).
- Runtime nodes declare `workspace_delta_v1` (and `workspace_delta` in `ping`) for all four backends; `"workspace_delta": false` in a node's `config.json` keeps that node on the full copy. On the target, comparing, deleting and placing files inside the working directory goes through directory file descriptors opened level by level without following links; platforms without those primitives do not declare the capability. `workspace-delta` joins the slow node operations (950 s), as does `workspace-export` when it carries `delta`.
```

- [ ] **Step 4: 自查公开仓库约束**

Run: `git diff -U0 -- docs CHANGELOG.md runtime_daemon/README.md | grep '^+'`
Expected: 通读输出的新增文字，里面不能有本机绝对路径、公司名、内部域名、机器名或员工名、真实账号、IP 地址。

- [ ] **Step 5: 全部改动的静态检查**

Run: `uv run ruff check coreman runtime_daemon migrations tests && uv run ruff format --check coreman runtime_daemon migrations tests && uv run mypy coreman`
Expected: 全部通过。Go 驱动没有改动，不用跑 Go 的检查；前端没有改动。不跑全量 pytest（CI 会跑）。

- [ ] **Step 6: 把本期的测试文件再跑一遍**

Run: `uv run pytest tests/unit/test_runtime_delta_export.py tests/unit/test_runtime_workspace_delta.py tests/unit/test_runtime_delta_worktrees.py tests/unit/test_workspace_delta.py tests/unit/test_agent_client.py tests/unit/test_runtime_daemon_health.py tests/unit/test_settings_schema.py tests/api/test_settings.py tests/api/test_workspace_migration.py tests/integration/test_switch_jobs.py tests/integration/test_busy_choice.py -q`
Expected: 全部 PASS。

- [ ] **Step 7: Commit**

```bash
git add docs/features/runtime-auto-switch.md runtime_daemon/README.md CHANGELOG.md
# 标题：docs: 跨存储两遍增量同步的说明、节点配置键与更新日志
git commit -F <提交信息文件>
```

不 push，不开 PR。

---

## Self-Review

**覆盖情况（对照阶段简报 A 部分第 1～5 条、第 9、10 条）**

| 要求 | 在哪 |
|---|---|
| 目标留着上次的副本当基准（普通员工换走后旧目录原样留着；助理不在范围内） | 任务 2（`open_root` 认本员工的标记）、任务 4（`baseline=occupied and owned`）；助理：任务 4、6 的用例 |
| 能力位 `workspace_delta_v1`；源清单带路径、大小、修改时间、哈希，沿用哈希缓存 | 任务 1（清单与缓存）、任务 3（声明能力） |
| 目标比对出新增、变了的、删掉的；只有变了的走**现有的**整包通道；删除只在员工目录内、认所有权标记 | 任务 2（`plan` / `apply`、`member`、`open_parent`）、任务 4（`run_pass` 复用 `transfer_pack`，直连与中转） |
| 两遍：第一遍不隔离，第二遍在隔离并等手上这一轮结束之后只传期间的变化；两遍用时进切换进度 | 任务 6（`presync`）、任务 4（`sync_fenced` 的进度文字与日志）；只对管理台发起的切换做第一遍，见 ruling 9 |
| 开关 `workspace_delta_sync`，默认 `off`；关着或任一端不支持时走今天的整包复制、一字不差 | 任务 4（设置项；`FULL_COPY_CALLS` 钉住每一次调用的操作、顺序、字段与参数） |
| 提示里的「大约 N 秒」只在有估计时出现 | 任务 4（`estimate_seconds`、`planned` 写 `workspace_eta`、退回整包时撤掉）、任务 7 |
| 开发模式的 worktree 随同步走，目标上 `git worktree repair`，真实的 `git` 测试 | 任务 1（放行 `.coreman-worktrees/`）、任务 3 |
| 技能：文件随同步到了的不重装，文件不在的照旧重装 | 任务 3（`workspace-skills`）、任务 5 |
| 新节点命令的校验（路径不出员工目录、所有权标记、大小上限） | 任务 2（`validate_manifest` 复用；`member`；`open_root`；`tree` 的数量与深度上限） |
| 清单比对的单元测试：变了、新增、删掉、没变、文件↔目录↔链接的类型变化、链接 | 任务 2 |
| 删除不越界、两遍的先后 | 任务 2（三条越界与换链接的用例）、任务 6 |

**对照这次核对要查的六件事**

| 事项 | 结论 |
|---|---|
| 第 3a 期建成的换机代码（镜像随文件走、`copy_files` 的返回值、`copy_sessions` 的三方确认、重试规则） | ruling 20、21；任务 4 的四条镜像用例、任务 6 的 `test_session_mirror_travels_with_the_second_pass_only` |
| 两遍与镜像：镜像只在第二遍带，问镜像状态在第二遍之后 | `run_pass` 里 `state` 要 `final`；节点 `plan` 拒绝预同步清单里的镜像；同上两条用例 |
| 节点命令白名单 | 任务 4（`OPERATIONS`、`SLOW_OPERATIONS`、`LARGE_RESPONSES`、增量导出的时限）；ruling 22（节点调用只经一个可替换的名字，假节点断言登记） |
| 第 2b 期的自动切换、延后与提示 | ruling 9；「与前面各期建成的代码的接缝」；任务 6 的三条来源用例 |
| 主干的 Antigravity 多席位 | 任务 3 的能力位用例四种后端都跑；引用的原文是合入之后的 |
| 增量任何一步失败都不比今天差 | 任务 4 `test_delta_sync_failure_falls_back_to_the_full_copy`（五种失败）、`test_half_applied_delta_pass_is_replaced_by_the_full_copy`；任务 6 的预同步失败与额度引发切换的退路用例；ruling 2、23 |

**对照第 3b 期建成的代码**

| 事项 | 结论 |
|---|---|
| 只改绑定的快路在前，预同步、增量只属于原来的流程 | ruling 28；任务 6 `test_console_switch_to_an_instance_that_sees_the_same_directory_never_presyncs`；第 3b 期的 `test_background_switch_job_only_rebinds_and_says_so` 在本期之后仍然通过 |
| 带着「原生记录还在更早的实例上」记号的会话，在增量这条路上照样从那个实例取、去掉记号 | ruling 29；任务 4 `test_delta_switch_fetches_a_session_still_held_by_an_earlier_instance`（整包那条路是第 3b 期自己的用例） |
| 员工有轮次在跑时不问节点镜像 | ruling 30：本期不新问，唯一的出处在隔离并等完之后 |
| 缩短或取消等待时列出它原本挡住的每一样东西 | 计划开头「预同步期间，隔离原本挡住的每一样东西怎么办」 |
| 几个轮次同时走到一个自动决定 | 本期没有新的自动决定：预同步只由管理台的作业发起，一位员工同时只有一个切换作业 |
| 写给别的进程看的记号要有作废规则 | 计划开头「写给别的进程看的记号，各自怎么作废」 |
| 预估说成预估 | ruling 11；任务 7 的文案与用例 |

**没有做的**：切换预览不提前说明「这个目录是半截的、不能使用已有目录」（执行时才报，ruling 23）；预同步期间到达、又恰好没额度的消息不另发提示（ruling 9 的代价）；依赖目录与环境重建、预检列出要重新授权的 MCP 在第 4b 期。

**只能在真机上验证的**：见计划开头同名一节与任务 8 文档里「打开之前」的九条。

**类型与名字**：节点的 `plan` / `apply` 都收 `final`（任务 2），平台 `run_pass` 两处都传（任务 4），测试助手 `sync` 两处都传（任务 1）；`Pass.mirrors`（任务 4）是 `frozenset`，`sync_fenced` 返回 `set`，与 `copy_files` 的返回值同型，交给 `copy_sessions(carried=...)`；`transfer.node_call`（任务 4）被任务 5、6 使用；`prepare_switch` 的 `notes`（任务 5）与 `presync`（任务 6）都是末尾的关键字参数，`switch_relay` 同名参数原样传下去；`PRESYNC_PHASE`（任务 6）被 `release_fence` 在函数内导入；测试助手 `_delta_agents`、`_workspace_steps`（任务 4）被任务 5、6 使用，`_background_switch`、`_ticking_clock` 在任务 6 定义并使用。
