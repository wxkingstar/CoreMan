# 运行时全自动切换 · 第 6 期（管理台：自动切换记录、迁出节点、预检补全）Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use subagent-driven-development (recommended) or executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 管理员在管理台看得到自动切换做了什么（记录页，顶上是档位与各个开关的状态），能把一台运行时节点上的 AI 员工全部迁到别的节点（先看每位员工会换到哪，确认后才动手；迁完之后原节点上不留这些员工的东西），换运行时的预检多说两件事：这次切换属于哪一层、各会话换过去之后预计怎么接上。顺带补上第 2b 期留下的一件小事：换了席位或运行时之后，等额度而排着的消息不再等到原定时间。

**Architecture:** 记录页读第 2a 期的 `GET /api/admin/auto-switch-events`（加两个筛选），顶上的开关概况来自一个新的只读接口。迁出节点的领域逻辑在新模块 `coreman/core/bots/evacuate.py`：对节点上每位普通员工用自动切换的那套排法（`plan_switch`）挑一个别的节点上的实例，按「校验 → 锁员工 → 复查 → 排作业」的顺序排一个 `relay_switch` 作业（载荷 `origin: "evacuate"`）。作业由现有的处理器执行：同一台节点的作业一个一个做，动手前复查，照管理台切换的流程换（预同步、隔离、等手上这一轮），但从不「只改绑定」；结论记进 `auto_switch_events`（`trigger: manual_evacuate`）。入口是 `POST /api/admin/runtime-nodes/{id}/evacuate`（`dry_run=true` 只返回方案）、命令 `coreman runtimes evacuate` 和运行时管理页上的对话框。预检的两项由新模块 `coreman/core/bots/switch_outlook.py` 只看库里的状态算出来。全部是平台侧与管理台的改动：没有迁移，没有新的设置项，没有节点侧改动。

**Tech Stack:** Python 3.12 + FastAPI + SQLAlchemy（异步）+ pytest；PostgreSQL；Vue 3 + TypeScript + Element Plus + vitest（`web/`）。

**Spec:** `docs/superpowers/specs/2026-11-28-runtime-auto-switch.md`（§10「管理台」，§5 候选分层，§12 第 6 期）。本计划建立在第 1～5 期全部完成的分支上，第 1～5 期都按实现后的代码写成（含第 5 期审查之后的修改，以及其间合并进来的主干）。计划里每一处「把…改成」的原文都在那棵树上逐字核对过，依赖第 5 期的名字列在「与第 5 期相邻的位置」一节。

## Planner rulings

规格和阶段简报没有定、由本计划定下的做法，以及定错了的代价。标「改」的是对照已实现的代码重新推过之后与上一版计划不同的。

1. **迁出排的作业用新的来源 `origin: "evacuate"`，不是 `origin: "auto"` 加一个触发原因。** `auto` 的作业开始时要复查「全平台档位还是 on、员工自己的设置还允许、原账号确实用完了」，还按无人值守的规则把创建人当普通成员过校验、审计记成 `auto-switch`——这几条对人发起的迁出都不对。载荷里仍带一个 `auto` 块（触发原因、原实例、选中的候选），处理器沿用同一段记录代码。按来源分支的地方一共四处，本计划都处理了：处理器（任务 3）、看护进程收走中断作业的地方（任务 3）、`auto_switch_act._incoming`（任务 2）；切换作业的查看与取消接口不看来源，迁出的作业照样能查、能取消。代价：还没升级的 worker / scheduler 不认识这个来源（见第 2 条和「升级顺序」）。
2. **目标按发起迁出的管理员的身份过可见性与团队策略**（`plan_switch(actor=)`，与他在管理台手动切换时一样），审计记在他头上。所以平台管理员 / AI 委员会发起的迁出可以把员工放到「仅管理员可见」或别的团队的运行时上；别人的私有运行时不会被选。**（改）任务行上不记 `user_id`，执行人只在载荷里**：实测还没升级的看护进程把不认识来源的切换作业当对话轮次收尾，任务行上带着人时那条路会去写「私聊可达」记录并卡住看护进程；不带时走的是切换卡片作业一直在走的那条路。代价：任务列表里这类作业的「用户」一栏是空的。
3. **员工自己的「额度用完时自动换运行时」设置不拦迁出**（设成不换、只换席位的照样迁），全平台档位也不看：迁出是人发起的。已停用的员工、工作目录不是就绪状态的、已经有切换在进行的不迁，在结果里逐个说明。代价：已停用的员工仍留在节点上，要删节点还得手动处理它们。
4. **个人助理不迁，只报个数，不列名字。** 它换机不带目录内容，而且只有所有者本人能给它换运行时；助理记录对管理员不可见。代价：管理员只知道「还有 N 个助理」，要迁得找所有者。
5. **（改）只选别的节点上的实例；默认只换到同一种 AI，另一种 AI 要发起时明确允许**（请求体 `cross_backend`，命令行 `--cross-backend`，对话框里一个勾选框，默认都是不允许）。上一版是「同一种 AI 没处去就换到另一种，预览里标出来」。批量操作里管理员没法逐个员工挑，一次确认就让若干员工换了模型、丢了原生会话，代价太大；默认不换，留在原处的员工在结果里说明原因和个数。代价：多一个参数；节点上只剩「只能换到另一种 AI」的员工时要再点一次。
6. **与员工当前账号相同的实例可以作为目标**（`plan_switch` 新增参数 `same_account=True`）。自动切换不换回同一个账号是因为那个账号刚用完；迁出不是因为额度（账号已知用完的照旧不选）。代价：`plan_switch` 多一个参数。
7. **余量不知道的候选不先读额度。** 读一次要连节点，预览不该有这种副作用；它排在同一层有余量的候选后面，轮到了就用，作业开始时再按库里的额度复查一次。代价：可能把员工迁到一个其实已经用完的账号上——那之后自动切换会接手（档位为「开」时），或它的下一条消息撞限。
8. **这位员工最近 30 分钟内失败过或被跳过的目标先不选**（与自动切换共用同一批记录、同一个时限）。代价：因为暂时原因失败的目标半小时内不会再被选中；迁出失败的记录同样会让自动切换半小时内不选那个目标。
9. **记录怎么记。** `auto_switch_events.mode` 的约束只允许 `observe` / `on`：迁出的记录一律记 `on`（这是动了手的）；`trigger` 的约束在第 2a 期已经包含 `manual_evacuate`，所以不需要迁移。只有切换作业的结论进记录（已切换 / 失败 / 跳过）；预览、没有候选、被跳过的员工只出现在接口的返回里，被取消或进程中断的作业也不进记录。读这张表的其它地方都核对过：`_incoming` 的「刚换来」把迁出换成的也数进去（应该）；`tried_targets` 见第 8 条；三条告警里只有「换到了另一种 AI」会被迁出触发（文案在任务 3 改成两种来源都说得通），「候选全都没换成」只看 `kind` 为空的记录，迁出的失败记录都带着目标，不会触发。
10. **迁出换了模型，不给会话加那句「额度原因，已改用〈模型〉接着处理」**，也不发任何聊天回执，和管理台手动切换一样。代价：使用者会发现模型变了却没有说明（只在明确允许换到另一种 AI 时才会发生）。
11. **（改）同一台节点迁出的作业一个一个做，不再是「每隔 10 秒开始一个」。** 节点守护进程的目录操作只有一把锁、整台节点串行。错开 10 秒开始的三十个作业会先后把各自的员工隔离起来，然后排在同一把锁后面等前面的搬完；排在后面的等到切换超时（25 分钟）就失败，员工白白被隔离半小时。现在：作业照常一次排完，处理器开始执行时先看同一台节点迁出的作业里有没有任务号更小、还没结束的（`evacuate.ahead`，按载荷里的 `evacuate_node` 筛），有就把自己放回队列 30 秒后再看（`tasks.defer`，这时任务是已认领的；不占槽位，员工没有被隔离）。号最小的永远不等，所以不会互相等死；前面的作业不论怎么结束（做完、失败、取消、被看护收走）都不再挡着。任务的认领次数是 16 位整数、每看一次加一，所以等待有上限：从排作业算起超过 6 小时（`QUEUE_MAX`）还没轮到的记成跳过（最多 720 次）。代价：一个作业等员工手上很长的一轮时，后面的都等着（取消挡路的那个即可）；排着的员工一直算「有切换在进行」，不能再手动切换；没有「一键取消这次迁出」。
12. **（新）迁出从不「只改绑定」**（`switch_relay(allow_rebind=False)`）。第 3b 期实现的只改绑定把手上的轮次、后台任务留在原节点上跑完，没当场确认的会话记着「原生记录还在原实例上」、各自的下一轮才去原节点取。迁出是为了让原节点可以停：这些都不能留下。所以迁出的作业照原来的流程换——隔离、等手上这一轮结束、搬会话（`prepare_switch(rebound=)` 会把这位员工更早留在别处的会话也取过来）、关掉后台阶段的会话——也不为只改绑定去探测节点。目标看得到同一份目录时原来的流程本来就不搬文件。代价：共享盘上的迁出不是「立即生效」，员工的新消息要等隔离结束。
13. **（新）迁出的作业在员工此刻的账号还能用时先预同步**（`presync=True`，与管理台的切换一样），账号已经用完的不预同步、一开始就隔离（与额度引发的切换一样）。「还能用」由作业开始时的复查 `evacuate.recheck` 按库里的额度判断，余量不知道的算能用。断了的时候按「预同步是它做的」收拾（处理器与看护进程两处；没做预同步时这一步什么都不动）。预同步只在员工照常干活时才划算：用完了的员工干等 20 分钟没有意义。作业串行之后，预同步占着源节点操作锁的问题也不存在了。代价：目标上已有这位员工副本、目录又大的作业会让后面的多等最长 20 分钟；额度数据过时时可能做了一次不必要的预同步，或少做一次（只影响隔离时间长短）。
14. **节点不在线或已停用时拒绝迁出（409）。** 换运行时要从原节点读工作目录与记忆。正在排空的节点可以迁。代价：已经连不上的节点只能逐个员工手动切换并选「使用已有目录」。
15. **（新）迁出的预览和结果里给出「已经换到别处的员工还留在这台节点上的东西」**：记着原生记录还在这台节点上的会话数、还在这台节点上跑的后台任务数（`left_behind`，都是上限）。第 3b 期实现后，只改绑定换走的员工可能还依赖原节点，而管理台别处看不到这个数；管理员迁完就停机会让那些会话退回文字续接、后台任务中断。只提示，不拦。代价：两条计数查询；不包括正在这台节点上跑的普通轮次（文档里让管理员停机前看任务列表）。
16. **（改）「等额度的消息提前」接在四处，不设开关：** 换席位的领域函数（管理台手动换与自动换席位都经过它）、切换作业成功之后（四种来源）、请求内当场完成的切换、**（改）自动切换当场只改绑定成功之后**（上一版没接）。只动载荷里带着等额度标记（`quota_wait_since`）、还没到时间的排队任务——普通消息、定时任务、撞限之后排着的续跑三种都会带这个标记；再认领时照常先看额度，还是没有就接着等，不会再告诉使用者一次。放回队列的次数在放回时记、认领次数在认领时加，提前只改时间，两个数仍然对得上。个人助理的任务载荷是封存的，标记不在明文里，筛不到，它们照旧等。只有自动切换（档位为 `on`）会给任务写这个标记，所以默认档位下这条 `UPDATE` 什么都不改；档位从 `on` 改回别的之后还在等的任务会被提前，再认领时按那时的档位正常处理。代价：续跑被提前之后新账号也没有余量时，会用掉它三次续跑里的一次；一条等过额度、之后又因为会话忙而放回队列的消息被提前时，会多算一次会话忙的重试（重试用完会提前放弃）；只是加了席位、没有任何员工被换时不提前；默认档位下每次换席位、换运行时多一条不改任何行的 `UPDATE`。
17. **开关概况单独一个只读接口** `GET /api/admin/auto-switch-events/gates`（AI 委员会与平台管理员可读）。**（改）接续摘要是否配置，按接口进程自己读到的 `HANDOFF_SUMMARY_*` 判断**（`handoff.from_settings`）：第 5 期实现后摘要模型只在 worker 进程里建，接口进程没有那个对象。代价：两类进程的环境变量配得不一样时显示不准（文档里写明）；另外三项来自 60 秒的设置缓存。
18. **记录接口加两个筛选**：`until` 和 `trigger`。
19. **（改）预检只补两项**：`tier`（第 2～5 层）和 `sessions`（有效期内的会话按「原生续聊 / 带接续摘要 / 带对话原文」计数），都只看库里的状态、不为它们连节点，页面和命令行都说成「预计」。规则按已实现的代码重写：只改绑定时这种 AI 的会话都算原生续聊，只有后台任务还在跑的那个算换新（第 3b 期实现的是「都留着、之后再接」，不是上一版假设的「只留镜像确认过的」）；摘要是换过去之后各会话第一轮才写的、没有个数上限（第 5 期实现），按「最近 3 天聊过、会话有效期更短时按有效期」估（对话不足 3 轮、有只给本人看的轮次、挂过本人个人工具的会话实际不写摘要，这些要读对话记录才知道，不估）；个人助理不估（`sessions: null`）。不逐个列会话，不估要同步的数据量。代价：管理员看不到具体是哪个会话退回了原文；估的与实际会有出入。
20. **层的叫法照简报**：换席位 / 同底座 / 同底座跨存储 / 跨底座 / 跨底座跨存储；记录页的说明里解释一句「底座」指 AI 的种类。
21. **命令行**：`coreman runtimes evacuate <节点> [--provider AI] [--cross-backend] [--dry-run]`；不带 `--dry-run` 要 `--yes`。
22. **（改）管理台的新文案放在单独的文件 `web/src/i18n/autoSwitch.ts`**（三种语言，顶层命名空间 `autoSwitch`，仿照 `collaboration.ts` 等已有文件），任务 6 一次建好三个任务用到的全部文案。`zh.ts` / `en.ts` / `ja.ts` 只各加一个菜单项。这三个文件每行上千字，别的期也在改，往里加大段文案容易撞。简报第 5 条（每位员工的自动切换设置、席位的「刷新额度」）核对结果：入口都在、接口与命令行也都有，不缺功能；上一版顺手改的两句提示文案（员工表单、平台设置）不改了。
23. **新建的视图 / 组件的用例文件，在实现之前是整份文件失败**（vitest 报找不到被导入的 `.vue` 文件），不是逐条用例失败；Python 这边新模块一律在用例里现导入，红的时候是用例自己失败。

## 谁会走到新加的钩子

| 钩子 | 谁会走到 | 各自怎样 |
|---|---|---|
| 处理器里「迁出的作业排队」 | 只有 `origin == "evacuate"` 的 `relay_switch` 任务 | 前面有同节点的作业没结束：放回队列 30 秒；被请求取消的放不回去，按取消收尾；等过 6 小时的走到复查、记成跳过。卡片、管理台、自动三种来源不经过这一段 |
| `evacuate.recheck` | 同上 | 员工不在原实例上、目标不可用、排队过期：抛 `Superseded`，记成跳过；否则返回员工此刻的账号还能不能用，能用才 `presync=True` |
| `switch_relay(allow_rebind=False)` | 只有迁出的作业 | 不探测、不只改绑定；别的调用方不传，行为不变（任务 3 有对照用例） |
| `tasks.wake_quota_waiters` | 换席位（手动、自动）、切换作业成功（四种来源）、请求内切换换了实例、自动切换当场只改绑定 | 一条 `UPDATE`，在保存点里，出错只记日志；只改 `run_after`。被提前的任务是普通消息、定时任务、续跑；个人助理的筛不到 |
| 看护进程收走中断的切换作业 | `origin` 为 `admin` / `auto` / `evacuate` 的不算对话轮次 | 不补对话记录、不往聊天里发话；`admin` / `evacuate` 的换掉预同步的进度 |

## 记号与它们的作废规则

| 记号 | 谁写 | 谁读 | 什么时候不算数 |
|---|---|---|---|
| 作业载荷 `origin: "evacuate"`、`evacuate_node`、`auto` 块 | `evacuate._attempt` | 处理器、`evacuate.ahead`、`_incoming`、看护进程 | 作业结束（任何结论）后不再被 `ahead` / `_incoming` 数进去；员工已不在原实例上、目标不可用时处理器不换（`recheck`）；等过 `QUEUE_MAX` 不换。还没升级的 worker 不认识它：见「升级顺序」 |
| 任务载荷 `quota_wait_since` | 第 2b 期（`capacity.py`、`cron_handler.py`） | `tasks.wake_quota_waiters` | 只筛 `queued` 且 `run_after` 在将来的；任务被认领之后不再匹配 |
| 会话上的 `rebound_from`（第 3b 期） | 只改绑定 | 本计划只数个数（`left_behind`） | 数的是上限：作废了的记号（会话之后开过轮）也数在内 |

## 升级顺序

没有迁移。平台三类进程（api、worker、scheduler）都升级完再用迁出：还没升级的 worker 把迁出的作业当成切换卡片排的作业直接换（不排队、不复查、不记进记录，可能只改绑定）；还没升级的 scheduler 收走一个中断的迁出作业时给员工补一条「超时」的对话记录。两者都不丢数据。回滚之前先取消还排着的迁出作业。写进任务 9 的文档。

## 只能在真实环境验证的

本计划的自动化测试都是假节点、jsdom。下面这些要在真实的管理台和运行时上看：

- 迁出一台真实节点：作业确实一个一个做，轮到之前员工照常工作；账号还能用的员工先预同步、已经用完的直接隔离；员工正在跑长任务时作业等它结束，取消它之后下一个接着做；目标是共享盘上的节点时没有只改绑定，换完之后原节点上没有这位员工的轮次、后台任务和待接的会话；明确允许之后换到另一种 AI 时首轮的续接。
- 三十位以上员工的节点，预览与执行的请求各要多久（逐个员工校验；管理台这个请求的超时是 5 分钟）。
- 预览里「留在这台节点上的会话与后台任务」的数与实际是否相符。
- 换了席位或运行时之后，真实排着等额度的消息是否立刻被认领并在新账号上跑完。
- 预检里「会话预计怎么接上」与切换后的实际是否相符（尤其是节点没升级、会话文件很大的情况）。
- 记录页在真实数据量下的样子（长的运行时名与账号、展开后的候选表、窄屏；筛选写进地址栏后刷新、从迁出对话框跳过来时筛选是否带上）；三种语言下新页面与对话框的文案是否通顺（日文、英文是翻译稿）。

## 与第 5 期相邻的位置

第 1～5 期都已实现，本计划的改动块按实现后的代码逐字核对过。依赖第 5 期的只有它提供的名字，都核对过存在、含义与本计划的用法一致：

- `coreman.core.chat.handoff.from_settings(settings)`（三项配置都填了才不是 `None`；任务 1 的 `/gates`、任务 8 的预检）与 `handoff.ACTIVE_WITHIN`（3 天，写摘要时与会话有效期取短的那个；任务 8 的 `switch_outlook`）；配置项 `Settings.handoff_summary_base_url` / `handoff_summary_model` / `handoff_summary_api_key`（任务 1 的用例直接给它们赋值）。
- 和第 5 期改过的同一个文件：`CHANGELOG.md`（本计划的条目加在 `### Added`、`### Changed` 的最前面，只拿标题定位）、`docs/features/runtime-auto-switch.md`（改第 2b 期一节里的一条已知局限、第 5 期一节里说「管理台看不到是否启用」的那一条，新的一节追加在文件末尾）、`coreman/runtime/worker/chat/capacity.py`（只改 `WAIT_SINCE_KEY` 那一行）、`tests/unit/test_assistant_sealed_ledger.py`（`coreman/core/bots/evacuate.py` 新的一行与 `coreman/core/bus/tasks.py` 的两个数，第 5 期改的是别的条目）。

第 5 期没有给 `switch_relay` / `relay_switch.py` / `bots_extra.py` 加参数；接续摘要只看会话的沿革（`sessions.handoff_target`），不看是哪种来源的切换换过去的，所以迁出换到另一种 AI 的会话首轮照样走摘要。第 5 期之后主干合并进来的「版本更新」菜单项（`releaseNotes`，图标 `MagicStick`）和新的「个人」菜单分组改了 `AdminLayout.vue` 的那几行：任务 6 的块按合并之后的写法给出。

## Global Constraints

- 这是公开仓库。代码、注释、测试、文档、提交信息里不出现任何公司名、内部域名、内部机器名或机器人名、真实账号、IP 地址、本机绝对路径。示例一律用 `example.com`、`demo-bot`、`node-1`；测试里的 IP 用保留地址 `192.0.2.x`。
- 只做本计划列出的改动，不顺手改相邻代码、注释、格式。
- 注释和面向使用者的文字用中文，写法跟周围代码一致；`CHANGELOG.md` 的 `[Unreleased]` 条目用英文，跟相邻条目一致。服务端文案键在 `coreman/core/i18n/messages.py` 的 `zh` 和 `ja` 两张表里都要改。管理台的新文案都在 `web/src/i18n/autoSwitch.ts`（任务 6 新建，三种语言），菜单项在 `zh.ts`、`en.ts`、`ja.ts` 里各加一个（`tests/i18n.spec.ts` 会检查英文覆盖了全部中文键、英文里没有中日文字符、插值参数一致）。
- 管理台文案里不要用 `<`、`>`、`@`、`|`、`{`、`}`（插值的 `{名字}` 除外）：vue-i18n 会把它们当成 HTML 或消息语法并打印警告，`tests/i18n.spec.ts` 会因此失败。
- 分支由任务派发说明给出（第 1～5 期都完成之后的分支）。不切分支、不 push、不 rebase、不碰 `git stash`、不开 PR。不要留下后台进程。
- 每次跑 pytest 前，先导出任务派发说明里的三个环境变量（`TEST_DATABASE_URL`、`PYTEST_XDIST_WORKER`、`COREMAN_CONFIG_DIR`），三个都要（不设 `COREMAN_CONFIG_DIR` 时命令行测试会连到真实服务器）。然后 `uv run pytest <测试文件> -q`。不要加 `-n`，不要跑整个测试集（约 25 分钟，CI 会跑），只跑每个任务列出的文件；任务 2、5、8、9 另外要把 `tests/unit` 整个目录跑一遍（里面有按语法树扫描内容表引用的台账测试）。
- 静态检查：`uv run ruff check <改过的 Python 文件>`、`uv run ruff format --check <改过的 Python 文件>`（不通过就先 `uv run ruff format <文件>`）、`uv run mypy coreman`。ruff 把中文字符按两格宽计行长（上限 100）；照抄本计划的代码不会超。管理台：`cd web && npx vitest run <用例文件> && npx vue-tsc --noEmit && npx eslint <改过的文件>`，做完 `cd` 回来；`web/node_modules` 不存在时先在 `web/` 下执行一次 `npm ci`。
- **没有迁移、没有新的设置项、没有能力位、没有节点侧（`runtime_daemon/`、Go 驱动）改动。** 要是你觉得需要其中任何一样，停下来汇报 BLOCKED。
- **全平台档位与各开关都关着时，使用者看到的东西没有任何变化。** 本计划新增的行为只有三处会被触发：管理员打开记录页、管理员发起迁出、员工换了账号之后提前等额度的消息（后者只把已经排着的任务的开始时间提前）。切换卡片、管理台、自动切换三种来源的切换作业调用 `switch_relay` 的参数与今天相同（多出来的 `allow_rebind` 对它们是默认值 `True`）。
- **名字不要改：** 模块 `coreman/core/bots/evacuate.py`（`evacuate`、`recheck`、`ahead`、`expired`、`Item`、`Report`、`ORIGIN`、`TRIGGER`、`NODE_KEY`、`QUEUE_POLL_SECONDS`、`QUEUE_MAX`、`IN_FLIGHT`、`MOVED`、`NO_CANDIDATE`、`CROSS_ONLY`、`QUEUE_EXPIRED`）、`coreman/core/bots/switch_outlook.py`（`tier_of`、`outlook`）、`coreman/api/routers/runtime_evacuate.py`；`auto_switch.EVACUATE_ORIGIN = "evacuate"`、`auto_switch.EVACUATE_TRIGGER = "manual_evacuate"`、`plan_switch(same_account=)`、`switch_relay(allow_rebind=)`；`auto_switch_act.PLACED_ORIGINS`、`tried_targets`、`recheck_target`；`tasks.QUOTA_WAIT_KEY = "quota_wait_since"`、`tasks.wake_quota_waiters`；载荷键 `evacuate_node`；接口 `POST /api/admin/runtime-nodes/{node_id}/evacuate`（查询参数 `dry_run`，请求体 `{"provider", "cross_backend"}`）、`GET /api/admin/auto-switch-events/gates`、记录接口的查询参数 `until`、`trigger`；预检返回值里的 `tier`、`sessions`；审计动作 `runtime.evacuate`；命令 `coreman runtimes evacuate`；前端路由 `/auto-switch`、菜单键 `autoSwitch`、文案命名空间 `autoSwitch`（其下 `evacuate`、`preview`）；视图 `web/src/views/AutoSwitchEventsView.vue`、组件 `web/src/components/RuntimeEvacuateDialog.vue`、接口封装 `web/src/api/autoSwitch.ts`、文案文件 `web/src/i18n/autoSwitch.ts`。
- **加锁顺序与第 2b 期一致：** 节点锁（`validate_switch` 里取）→ 员工行。迁出逐个员工处理，每位员工、每个候选各用各的短事务；持有员工行锁时不连节点、不读设置。
- **内容表的台账**（`tests/unit/test_assistant_sealed_ledger.py`）：它按语法树扫描 `coreman/` 下对 `Task`、`ChatLog`、`OutboxItem` 等模型的整行 `select`、内容列（如 `Task.payload`）引用与写入，新增一处就会失败。本计划有两个任务新增引用：任务 2（`coreman/core/bots/evacuate.py` 里一处 `Task.payload`）、任务 5（`coreman/core/bus/tasks.py` 里一处 `Task.payload`、一条 `update(Task)`），台账的改法写在各自的任务里。别的任务要是让这个测试失败，改实现，不要改台账里的数字。
- 提交：把提交说明写进一个新的临时文件，共三行——第一行是任务给出的主题，第二行空，第三行是**你自己这次会话的指示里给出的** `Co-Authored-By:` 那一行（不要照抄别的提交或别的文档里的）——再执行 `git commit -F <那个文件>`。`git add` 只按路径加自己改过的文件，不用 `git add -A` / `git add .`。
- **计划里的改动怎么读。** 三种写法：「新建 `路径`：」后面的代码块是整个新文件；「追加到 `路径` 末尾：」后面的代码块原样接在文件最后（代码块开头的空行也是内容，照抄）；「在 `路径` 里，把 … 改成：…」是把第一个代码块的原文（在那个文件里只出现一次）整块换成第二个代码块。代码块里没有行号，缩进照抄。`web/src/i18n/` 下几个文件的行很长，那里的块只引用被改的那一行（或其中一段）。
- **上下文对不上时怎么办。** 实际代码里某一块的原文多了或少了几行（别的期加的字段、参数、字典项、文案键）时，按意思定位：新加的字段、参数、字典项、文案键一律放在同类的**最后一个**之后，不要插在中间，也不要动别人的行；并在汇报里说明。行为本身做不到时停下来汇报 BLOCKED。
- 追加到已有测试文件的用例里，凡是用到的名字在那个文件开头没有导入的，像本计划的用例那样在函数里局部导入。已有用例只因为断言了本任务有意改掉的行为而失败时，改那一处断言并在汇报里列出；其它失败要查原因，不改断言。本计划预期不需要改任何已有断言（任务 8 往一条已有用例里加三行断言除外）。

## File Structure

| 文件 | 任务 | 改什么 |
|---|---|---|
| `coreman/api/routers/auto_switch.py`、`coreman/admin_cli/bots.py` | 1 | 记录接口的 `until`、`trigger` 筛选；`GET /gates`；`auto-switch-log` 的 `--until`、`--trigger`、`--gates` |
| `coreman/core/bots/evacuate.py`（新） | 2 | 迁出：挑目标、排作业、作业排队与复查、留在节点上的东西 |
| `coreman/core/bots/auto_switch.py` | 2 | 两个常量；`plan_switch(same_account=)` |
| `coreman/core/bots/auto_switch_act.py` | 2、3、5 | `PLACED_ORIGINS`、`tried_targets`、`recheck_target`（任务 2）；迁出不记「额度原因」那句（任务 3）；当场只改绑定之后提前等额度的消息（任务 5） |
| `coreman/core/bots/switch_relay.py` | 3 | `switch_relay(allow_rebind=)` |
| `coreman/runtime/worker/relay_switch.py` | 3、5 | 处理器认得迁出的作业（任务 3）；换完之后提前等额度的消息（任务 5） |
| `coreman/runtime/scheduler/reaper.py` | 3 | 中断的迁出作业不算对话轮次、换掉预同步的进度 |
| `coreman/core/i18n/messages.py` | 3 | 「换到了另一种 AI」告警的文案 |
| `coreman/api/routers/runtime_evacuate.py`（新）、`coreman/api/main.py` | 4 | 迁出的接口 |
| `coreman/admin_cli/runtimes.py` | 4 | `runtimes evacuate` |
| `coreman/core/bus/tasks.py`、`coreman/runtime/worker/chat/capacity.py`、`coreman/core/relay/seat_switch.py`、`coreman/api/routers/bots_extra.py` | 5 | `wake_quota_waiters` 与调用处 |
| `tests/unit/test_assistant_sealed_ledger.py` | 2、5 | 台账登记 |
| `web/src/api/autoSwitch.ts`（新）、`web/src/views/AutoSwitchEventsView.vue`（新）、`web/src/i18n/autoSwitch.ts`（新）、`web/src/i18n/index.ts`、`zh.ts`、`en.ts`、`ja.ts`、`web/src/layouts/AdminLayout.vue`、`web/src/router/index.ts` | 6 | 记录页、文案、菜单、路由 |
| `web/src/components/RuntimeEvacuateDialog.vue`（新）、`web/src/api/runtimeNodes.ts`、`web/src/views/RuntimeNodesView.vue` | 7 | 迁出对话框与节点行上的按钮 |
| `coreman/core/bots/switch_outlook.py`（新）、`coreman/api/routers/bots_extra.py`、`coreman/admin_cli/bot_extras.py` | 8 | 预检的 `tier` 与 `sessions` |
| `web/src/api/workspace.ts`、`web/src/views/SwitchRelayDialog.vue` | 8 | 切换对话框里的一条说明 |
| `docs/features/runtime-auto-switch.md`、`docs/admin-cli.md`、`CHANGELOG.md` | 9 | 文档 |

测试文件：`tests/api/test_auto_switch_events.py`（任务 1）；`tests/integration/evacuate_helpers.py`（新，任务 2、5）、`tests/integration/test_evacuate.py`（新，任务 2）；`tests/integration/test_evacuate_jobs.py`（新，任务 3、5）；`tests/api/test_runtime_evacuate.py`（新）、`tests/api/test_admin_cli_runtimes.py`（任务 4）；`tests/integration/test_quota_waiters.py`（新）、`tests/api/test_runtime_seats.py`、`tests/api/test_bots_extra.py`、`tests/integration/test_auto_switch_act.py`（任务 5）；`web/tests/AutoSwitchEventsView.spec.ts`（新）、`web/tests/AdminLayout.spec.ts`（任务 6）；`web/tests/RuntimeEvacuateDialog.spec.ts`（新）、`web/tests/RuntimeNodesView.spec.ts`（任务 7）；`tests/integration/test_switch_outlook.py`（新）、`tests/api/test_workspace_migration.py`、`tests/api/test_admin_cli_bot_extras.py`、`web/tests/SwitchRelayDialog.spec.ts`（任务 8）。

任务之间的依赖：3 用 2；4 用 2、3；5 用 2、3 的测试公共件；7 的界面调 4 的接口（用例里是假的）、用 6 建的文案；8 的用例用 2 的测试公共件、界面用 6 建的文案。按编号顺序做，每个任务做完分支都是绿的。任务 2 做完、任务 3 做完之前不要手动去排迁出的作业（处理器还不认得）。

---

### Task 1: 记录接口——按结束时间与原因筛选，提供各开关的只读概况

记录页要按时间范围筛（接口原来只有开始时间），迁出对话框要能跳到「这次迁出的记录」（按原因筛）；页面顶上要显示全平台档位和另外几个开关此刻的状态。设置接口只有平台管理员能读，而记录页 AI 委员会也能进，所以加一个只读的小接口。命令 `coreman bots auto-switch-log` 跟着加 `--until`、`--trigger` 和 `--gates`（`tests/unit/test_cli_coverage.py` 要求每个管理接口都有对应的命令）。

**Files:**
- Modify: `coreman/api/routers/auto_switch.py`
- Modify: `coreman/admin_cli/bots.py`（`auto-switch-log`）
- Test: `tests/api/test_auto_switch_events.py`（追加）

**Interfaces:**
- Consumes（第 2a 期）：`auto_switch.mode(store) -> str`；`_READERS`（`ai_committee`、`platform_admin`）。（第 5 期）：`coreman.core.chat.handoff.from_settings(settings) -> Summarizer | None`（`HANDOFF_SUMMARY_BASE_URL` / `_MODEL` / `_API_KEY` 三项都填了才不是 `None`）；接口进程的配置在 `request.app.state.settings`。（第 3a / 4a / 4b 期）：设置项 `session_state_mirror`、`workspace_delta_sync`、`workspace_env_carry`（`off` | `on`，默认 `off`）。
- Produces: `GET /api/admin/auto-switch-events` 多两个查询参数 `until`（时间，含这一刻）、`trigger`（`pre_turn` | `limit_hit` | `manual_evacuate`，别的值 422）。
- Produces: `GET /api/admin/auto-switch-events/gates` → `{"auto_switch_mode": "off"|"observe"|"on", "session_state_mirror": "off"|"on", "workspace_delta_sync": "off"|"on", "workspace_env_carry": "off"|"on", "handoff_summary": bool}`。
- Produces: `coreman bots auto-switch-log [--until 时间] [--trigger 原因] [--gates]`。

- [ ] **Step 1: 写失败的测试**

`seed_events`、`URL`、`login_as`、`add_user`、`cli` 都是这个文件里已有的；`app` 是 `tests/api/conftest.py` 里的夹具。

追加到 `tests/api/test_auto_switch_events.py` 末尾：

```python


async def test_events_filter_by_until_and_trigger(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    await seed_events(db_session)
    await login_as(client, db_session, role="platform_admin", login_name="ops")

    async def outcomes(**params: str) -> list[str]:
        r = await client.get(URL, params=params)
        assert r.status_code == 200, r.text
        return [item["outcome"] for item in r.json()["data"]["items"]]

    an_hour_ago = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
    assert await outcomes(until=an_hour_ago) == ["observed"]
    three_hours_ago = (datetime.now(UTC) - timedelta(hours=3)).isoformat()
    assert await outcomes(since=three_hours_ago, until=an_hour_ago) == ["observed"]
    assert await outcomes(trigger="pre_turn") == ["failed"]
    assert await outcomes(trigger="limit_hit") == ["observed"]
    assert await outcomes(trigger="manual_evacuate") == []
    assert (await client.get(URL, params={"trigger": "nope"})).status_code == 422


async def test_gates_show_the_mode_and_the_other_switches(
    app, client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    from pydantic import SecretStr

    gates = f"{URL}/gates"
    await login_as(client, db_session, role="member", login_name="bob")
    assert (await client.get(gates)).status_code == 403
    await login_as(client, db_session, role="ai_committee", login_name="amy")
    r = await client.get(gates)
    assert r.status_code == 200, r.text
    # 什么都没设过：档位是默认的「只记录」，其余都关着，也没配摘要模型。
    assert r.json()["data"] == {
        "auto_switch_mode": "observe",
        "session_state_mirror": "off",
        "workspace_delta_sync": "off",
        "workspace_env_carry": "off",
        "handoff_summary": False,
    }
    store = app.state.settings_store
    await store.set("auto_switch_mode", "on")
    await store.set("workspace_delta_sync", "on")
    # 库里是认不出的值时按关着显示。
    await store.set("session_state_mirror", "maybe")
    # 摘要模型的三项配置缺一项都算没配。
    cfg = app.state.settings
    cfg.handoff_summary_base_url = "https://llm.example.com/v1"
    cfg.handoff_summary_model = "demo-model"
    assert (await client.get(gates)).json()["data"]["handoff_summary"] is False
    cfg.handoff_summary_api_key = SecretStr("k")
    data = (await client.get(gates)).json()["data"]
    assert data == {
        "auto_switch_mode": "on",
        "session_state_mirror": "off",
        "workspace_delta_sync": "on",
        "workspace_env_carry": "off",
        "handoff_summary": True,
    }


async def test_cli_filters_by_until_and_trigger_and_shows_the_gates(
    app,
    cli,  # type: ignore[no-untyped-def]  # noqa: F811
    db_session: AsyncSession,
) -> None:
    await seed_events(db_session)
    await add_user(db_session, "ops", "platform_admin")
    an_hour_ago = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
    code, out, err = await cli("bots", "auto-switch-log", "--until", an_hour_ago, "--as", "ops")
    assert code == 0, err
    lines = out.strip().splitlines()
    assert len(lines) == 2 and "轮中撞限" in lines[1]
    code, out, err = await cli(
        "bots", "auto-switch-log", "--trigger", "manual_evacuate", "--as", "ops"
    )
    assert code == 0 and "没有符合条件的自动切换记录" in out
    await app.state.settings_store.set("workspace_delta_sync", "on")
    code, out, err = await cli("bots", "auto-switch-log", "--gates", "--as", "ops")
    assert code == 0, err
    rows = {line.split()[0]: line.split()[1] for line in out.strip().splitlines()[1:]}
    assert rows == {
        "自动切换档位": "只记录",
        "会话状态镜像": "关",
        "跨存储增量同步": "开",
        "依赖目录跟着走": "关",
        "跨底座接续摘要": "未配置",
    }
```

- [ ] **Step 2: 跑测试确认失败**

Run: `uv run pytest tests/api/test_auto_switch_events.py -q -k "until_and_trigger or gates"`
Expected: 3 条都 FAIL。第一条：`until` 被忽略，返回了两条记录（`['failed', 'observed'] == ['observed']` 不成立）。第二条：`/gates` 还不存在，第一个断言拿到的是 404 而不是 403。第三条：命令行不认识 `--until`（`SystemExit: 2`）。

- [ ] **Step 3: 接口**

在 `coreman/api/routers/auto_switch.py` 里，把

```python
from datetime import datetime
from typing import Any, Literal

from fastapi import APIRouter, Depends
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.api.deps import get_session
from coreman.api.pagination import PageParams, paginate
from coreman.api.permissions import require_roles
from coreman.api.security import verify_csrf
from coreman.core.db.models import AutoSwitchEvent, Bot, RelayServer, User
from coreman.core.relay.labels import load_nodes, relay_label
from coreman.core.timeutils import aware_utc

router = APIRouter(
```

改成：

```python
from datetime import datetime
from typing import Any, Literal

from fastapi import APIRouter, Depends, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.api.deps import get_session, get_store
from coreman.api.pagination import PageParams, paginate
from coreman.api.permissions import require_roles
from coreman.api.security import verify_csrf
from coreman.core.bots import auto_switch
from coreman.core.chat import handoff
from coreman.core.db.models import AutoSwitchEvent, Bot, RelayServer, User
from coreman.core.relay.labels import load_nodes, relay_label
from coreman.core.settings_store import SettingsStore
from coreman.core.timeutils import aware_utc

router = APIRouter(
```

在 `coreman/api/routers/auto_switch.py` 里，把

```python
)
_READERS = require_roles("ai_committee", "platform_admin")
Outcome = Literal["observed", "switched", "waiting", "failed", "skipped"]


def event_out(
```

改成：

```python
)
_READERS = require_roles("ai_committee", "platform_admin")
Outcome = Literal["observed", "switched", "waiting", "failed", "skipped"]
Trigger = Literal["pre_turn", "limit_hit", "manual_evacuate"]
# 页面上一并显示的另外三个开关（都是 off / on，默认 off）：会话状态镜像、跨存储增量同步、
# 依赖目录跟着走。它们各自的含义见 docs/features/runtime-auto-switch.md。
GATE_KEYS = ("session_state_mirror", "workspace_delta_sync", "workspace_env_carry")


def event_out(
```

在 `coreman/api/routers/auto_switch.py` 里，把

```python
async def list_events(
    bot_id: uuid.UUID | None = None,
    since: datetime | None = None,
    outcome: Outcome | None = None,
    _: User = Depends(_READERS),
    params: PageParams = Depends(),
    session: AsyncSession = Depends(get_session),
```

改成：

```python
async def list_events(
    bot_id: uuid.UUID | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
    outcome: Outcome | None = None,
    trigger: Trigger | None = None,
    _: User = Depends(_READERS),
    params: PageParams = Depends(),
    session: AsyncSession = Depends(get_session),
```

在 `coreman/api/routers/auto_switch.py` 里，把

```python
        stmt = stmt.where(AutoSwitchEvent.bot_id == bot_id)
    if since is not None:
        stmt = stmt.where(AutoSwitchEvent.created_at >= aware_utc(since))
    if outcome is not None:
        stmt = stmt.where(AutoSwitchEvent.outcome == outcome)
    page = await paginate(session, stmt, params)
    rows: list[AutoSwitchEvent] = page["items"]
    bots = {
```

改成：

```python
        stmt = stmt.where(AutoSwitchEvent.bot_id == bot_id)
    if since is not None:
        stmt = stmt.where(AutoSwitchEvent.created_at >= aware_utc(since))
    if until is not None:
        stmt = stmt.where(AutoSwitchEvent.created_at <= aware_utc(until))
    if outcome is not None:
        stmt = stmt.where(AutoSwitchEvent.outcome == outcome)
    if trigger is not None:
        stmt = stmt.where(AutoSwitchEvent.trigger == trigger)
    page = await paginate(session, stmt, params)
    rows: list[AutoSwitchEvent] = page["items"]
    bots = {
```

在 `coreman/api/routers/auto_switch.py` 里，把

```python
        "code": 0,
        "data": {**page, "items": [event_out(r, bots.get(r.bot_id), labels) for r in rows]},
    }
```

改成：

```python
        "code": 0,
        "data": {**page, "items": [event_out(r, bots.get(r.bot_id), labels) for r in rows]},
    }


@router.get("/gates")
async def gates(
    request: Request,
    _: User = Depends(_READERS),
    store: SettingsStore = Depends(get_store),
) -> dict[str, Any]:
    """自动切换相关的几个开关此刻的状态，给记录页顶上的那一栏用。只读：档位在平台设置里改，
    另外三个开关用设置接口或命令行改，接续摘要的模型在部署的环境变量里配。"""
    data: dict[str, Any] = {"auto_switch_mode": await auto_switch.mode(store)}
    for key in GATE_KEYS:
        data[key] = "on" if await store.get(key, default="off") == "on" else "off"
    # 跨底座的接续摘要：部署配了摘要模型才有（没配时换底座带的是最近的对话原文）。用到它的是
    # worker 进程；这里按接口进程自己读到的同一组环境变量判断，两类进程配得不一样时以 worker 为准。
    data["handoff_summary"] = handoff.from_settings(request.app.state.settings) is not None
    return {"code": 0, "data": data}
```

几处说明：

- `gates` 只按设置项的名字读另外三个开关：值不是 `on` 就按 `off` 显示（包括库里是认不出的值）；档位由 `auto_switch.mode` 处理（认不出的值按 `observe`）。
- 接续摘要用 `handoff.from_settings(...)` 判断，不要去读 `app.state` 上别的属性：摘要模型只在 worker 进程里建，接口进程里没有那个对象。
- `/gates` 与列表接口同一个路由器、同一组角色（`_READERS`）。

- [ ] **Step 4: 命令行**

在 `coreman/admin_cli/bots.py` 里，把

```python
    "limit_hit": "轮中撞限",
    "manual_evacuate": "手动迁出",
}


def register(sub: Any) -> None:
```

改成：

```python
    "limit_hit": "轮中撞限",
    "manual_evacuate": "手动迁出",
}
AUTO_SWITCH_MODE_TEXT = {"off": "关", "observe": "只记录", "on": "开"}
# 记录接口 /gates 返回的各项：（键，名称）。
AUTO_SWITCH_GATES = (
    ("auto_switch_mode", "自动切换档位"),
    ("session_state_mirror", "会话状态镜像"),
    ("workspace_delta_sync", "跨存储增量同步"),
    ("workspace_env_carry", "依赖目录跟着走"),
    ("handoff_summary", "跨底座接续摘要"),
)


def register(sub: Any) -> None:
```

在 `coreman/admin_cli/bots.py` 里，把

```python
    )
    p.add_argument("--bot", help="只看这位 AI 员工（标识、名称或 id）")
    p.add_argument("--since", metavar="时间", help="起始时间（ISO 8601，如 2026-01-01T00:00:00Z）")
    p.add_argument("--outcome", choices=AUTO_SWITCH_OUTCOMES, help="只看这种结果")
    p.add_argument("--limit", type=int, default=50, help="最多显示几条，默认 50")

    leaf(ops, "env", "列出环境变量（值已脱敏）", env).add_argument("bot")
    p = leaf(ops, "env-set", "新增或修改环境变量", env_set)
```

改成：

```python
    )
    p.add_argument("--bot", help="只看这位 AI 员工（标识、名称或 id）")
    p.add_argument("--since", metavar="时间", help="起始时间（ISO 8601，如 2026-01-01T00:00:00Z）")
    p.add_argument("--until", metavar="时间", help="截止时间（含这一刻）")
    p.add_argument("--outcome", choices=AUTO_SWITCH_OUTCOMES, help="只看这种结果")
    p.add_argument("--trigger", choices=tuple(AUTO_SWITCH_TRIGGER_TEXT), help="只看这种原因")
    p.add_argument("--limit", type=int, default=50, help="最多显示几条，默认 50")
    p.add_argument(
        "--gates", action="store_true", help="不列记录，只看自动切换档位与相关开关此刻的状态"
    )

    leaf(ops, "env", "列出环境变量（值已脱敏）", env).add_argument("bot")
    p = leaf(ops, "env-set", "新增或修改环境变量", env_set)
```

在 `coreman/admin_cli/bots.py` 里，把

```python
    return f"第 {row['tier']} 层 {side}"


async def auto_switch_log(c: AdminClient, args: argparse.Namespace) -> int:
    from coreman.admin_cli.platform import footer, take

    bot_id = (await c.bot(args.bot))["id"] if args.bot else None
    rows, total = await take(
        c,
```

改成：

```python
    return f"第 {row['tier']} 层 {side}"


def gate_text(value: Any) -> str:
    if isinstance(value, bool):
        return "已配置" if value else "未配置"
    return AUTO_SWITCH_MODE_TEXT.get(str(value), str(value))


async def auto_switch_gates(c: AdminClient, args: argparse.Namespace) -> int:
    data = await c.get(f"{AUTO_SWITCH_EVENTS}/gates")
    if args.json:
        output.dump(data)
        return 0
    output.table(
        [{"name": name, "value": gate_text(data.get(key))} for key, name in AUTO_SWITCH_GATES],
        [("开关", "name"), ("状态", "value")],
    )
    return 0


async def auto_switch_log(c: AdminClient, args: argparse.Namespace) -> int:
    from coreman.admin_cli.platform import footer, take

    if args.gates:
        return await auto_switch_gates(c, args)
    bot_id = (await c.bot(args.bot))["id"] if args.bot else None
    rows, total = await take(
        c,
```

在 `coreman/admin_cli/bots.py` 里，把

```python
        args.limit,
        bot_id=bot_id,
        since=args.since,
        outcome=args.outcome,
    )
    if args.json:
        output.dump(rows)
```

改成：

```python
        args.limit,
        bot_id=bot_id,
        since=args.since,
        until=args.until,
        outcome=args.outcome,
        trigger=args.trigger,
    )
    if args.json:
        output.dump(rows)
```

- [ ] **Step 5: 跑测试确认通过**

Run: `uv run pytest tests/api/test_auto_switch_events.py tests/unit/test_cli_coverage.py -q`
Expected: 全部 PASS（`test_auto_switch_events.py` 原有 4 条 + 新加 3 条）。

- [ ] **Step 6: 静态检查**

Run: `uv run ruff check coreman/api/routers/auto_switch.py coreman/admin_cli/bots.py tests/api/test_auto_switch_events.py && uv run ruff format --check coreman/api/routers/auto_switch.py coreman/admin_cli/bots.py tests/api/test_auto_switch_events.py && uv run mypy coreman`

- [ ] **Step 7: Commit**

```bash
git add coreman/api/routers/auto_switch.py coreman/admin_cli/bots.py tests/api/test_auto_switch_events.py
# 标题：feat(api): 自动切换记录可按结束时间与原因筛选，并提供各开关的只读概况
git commit -F <提交信息文件>
```

---

### Task 2: 迁出节点——给每位员工挑目标并排切换作业

领域逻辑，新模块 `coreman/core/bots/evacuate.py`。做完这个任务还没有任何入口调用它（接口在任务 4），处理器也还不认得它排的作业（任务 3）——所以这个任务之后、任务 3 之前不要手动去排迁出的作业。

每位员工的处理顺序（与自动切换排作业 `auto_switch_act._try_relay` 相同，只是执行人换成了发起迁出的管理员）：

1. 一个只读的短事务里看这位员工现在能不能迁（已停用、已有切换在进行、工作目录不是就绪状态的直接给出结论），排出候选：`plan_switch(..., setting="on", actor=管理员, same_account=True)` 里别的节点上的实例（`kind == "relay"`），去掉这位员工 30 分钟内失败过或被跳过的（`tried_targets`），没允许换到另一种 AI 时再去掉 `lossy` 的，最后按这一批已经选过的实例往后排（`auto_switch.spread`）。
2. 对候选逐个试，每个候选一个新的短事务：过切换的全部校验（`validate_switch`）→ 预览到此为止；执行则锁住员工行，在锁下再看一遍（没有别的切换在进行、还在原来的实例上）→ 排作业 → 提交。被校验挡下的候选换下一个；别的结论（排上了、有切换在进行、数据库繁忙）就是这位员工的结论。
3. 选中的实例在这一批里记一笔，后面的员工排候选时把它往后排。

同一台节点迁出的作业要一个一个做（规则 11）：这里提供 `ahead`（前面有没有同一台节点、任务号更小、还没结束的迁出作业）、`expired`（从排上算起是否已经等过 `QUEUE_MAX`）和 `recheck`（作业开始执行时的复查），处理器在任务 3 里接上。另外，`evacuate` 的报告里带上「已经换到别处的员工还留在这台节点上的东西」（规则 15）。

**Files:**
- Create: `coreman/core/bots/evacuate.py`
- Modify: `coreman/core/bots/auto_switch.py`（两个常量、`plan_switch(same_account=)`）
- Modify: `coreman/core/bots/auto_switch_act.py`（`PLACED_ORIGINS`、`_incoming`、`tried_targets`、`recheck_target`）
- Modify: `tests/unit/test_assistant_sealed_ledger.py`（登记一处 `Task.payload` 引用）
- Create: `tests/integration/evacuate_helpers.py`、`tests/integration/test_evacuate.py`

**Interfaces:**
- Consumes（第 2a / 2b 期）：`auto_switch.plan_switch`、`spread`、`plannable`、`origin_of`、`Candidate`、`Origin`；`auto_switch_act._incoming`、`_switch_in_flight`、`_current`、`Superseded`；`switch_relay.validate_switch`、`SwitchError`；`tasks.enqueue` / `NewTask` / `OPEN`。（第 3b 期）：`ChatSession.rebound_from`（`{"relay": <实例 id>, …}`）、`sessions.mark_rebound`（用例里用）；`BackgroundRun`。
- Produces（`coreman/core/bots/auto_switch.py`）：`EVACUATE_ORIGIN = "evacuate"`、`EVACUATE_TRIGGER = "manual_evacuate"`；`plan_switch(..., same_account: bool = False)`。
- Produces（`coreman/core/bots/auto_switch_act.py`）：`PLACED_ORIGINS = ("auto", "evacuate")`；`async tried_targets(session, bot_id, now) -> set[tuple]`（每个是 `(kind, relay_id, seat_id)`）；`async recheck_target(session, payload, now) -> None`（目标不能用时抛 `Superseded`）。`recheck` 与 `_fresh_plan` 的行为不变。
- Produces（`coreman/core/bots/evacuate.py`）：
  - `ORIGIN`、`TRIGGER`、`NODE_KEY = "evacuate_node"`、`QUEUE_POLL_SECONDS = 30.0`、`QUEUE_MAX = timedelta(hours=6)`；给人看的原因 `IN_FLIGHT`、`MOVED`、`NO_CANDIDATE`、`CROSS_ONLY`、`QUEUE_EXPIRED`。
  - `Status = Literal["planned", "queued", "no_candidate", "skipped", "denied", "failed"]`。
  - `@dataclass(frozen=True) class Item`：`bot_id`、`bot_key`、`bot_name`、`from_runtime`、`status`、`reason`、`candidate`、`target_runtime`、`task_id`；`as_json() -> dict`（`target` 为 `{"relay_id", "runtime", "provider", "account", "tier", "lossy", "capacity"}` 或 `None`）。
  - `@dataclass(frozen=True) class Report`：`items`、`assistants`、`sessions_left`、`background_left`；`counts() -> dict[str, int]`、`cross_only() -> int`。
  - `async evacuate(factory, *, node_id, provider, actor_id, dry_run, cross_backend=False, ip, now) -> Report`。
  - `async ahead(session, task_id, payload) -> bool`、`expired(payload, now) -> bool`。
  - `async recheck(session, bot, payload, now, *, task_id) -> bool`：不该再换时抛 `auto_switch_act.Superseded`；返回员工此刻的账号还能不能用（余量不知道的算能用），任务 3 据此决定要不要预同步。
- Produces（切换作业的载荷）：`{"origin": "evacuate", "evacuate_node": <节点>, "user_id": <管理员>, "target_relay_server_id", "workspace_mode": "copy", "ip", "auto": {"trigger": "manual_evacuate", "origin": {"relay_id", "seat_id", "account"}, "hit": false, "candidate": <Candidate.as_json()>, "candidates": <个数>, "at": <ISO 时间>}}`。任务行：`kind="relay_switch"`、`lane="normal"`、`priority=5`，**不带 `user_id`**（规则 2）。
- Produces（测试公共件 `tests/integration/evacuate_helpers.py`）：`async crew(session, count=1) -> (list[Bot], RelayServer, RuntimeNode)`、`async manager(session, role="platform_admin") -> User`、`async switch_tasks(session) -> list[Task]`、`async events(session) -> list[AutoSwitchEvent]`、`async run(db_engine, node, actor, *, dry_run=False, **kw) -> evacuate.Report`。任务 3、4、5、8 的用例也用它们。

- [ ] **Step 1: 写测试公共件**

新建 `tests/integration/evacuate_helpers.py`：

```python
"""迁出节点用例的公共件：一台在线节点上的几位员工、发起迁出的管理员、排着的切换作业与记录。"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.db.models import AutoSwitchEvent, Bot, RelayServer, RuntimeNode, Task, User
from coreman.core.db.session import make_session_factory
from coreman.core.relay.models import default_model, load_catalog
from tests.integration.auto_switch_helpers import backend, bring_online, seat
from tests.integration.worker_helpers import seed_bot


async def crew(session: AsyncSession, count: int = 1) -> tuple[list[Bot], RelayServer, RuntimeNode]:
    """node-1 / claude 上的 `count` 位员工「演示00」「演示01」……（按名字排序），节点在线，当前
    账号 a@example.com。

    员工用目录里 Claude 的默认模型：别的 Claude 实例也提供它，换过去模型不变。
    """
    first, relay, _ = await seed_bot(session)
    model = default_model("claude", await load_catalog(session))
    assert model is not None
    first.model = model
    # 名字只差末尾的数字：按名字排序的结果不随数据库的排序规则变。
    first.name = "演示00"
    node = await session.get(RuntimeNode, relay.runtime_node_id)
    assert node is not None
    await bring_online(
        session,
        node,
        {"claude": backend(seat("default", "a@example.com", active=True)), "codex": backend()},
    )
    bots = [first]
    for index in range(1, count):
        bot = Bot(
            bot_key=f"demo_bot_{index:02d}",
            platform="wecom",
            name=f"演示{index:02d}",
            created_by=first.created_by,
            relay_server_id=relay.id,
            model=model,
            working_dir=f"/data/skills/demo_bot_{index:02d}",
            system_prompt="你是演示",
            merged_system_prompt="你是演示",
            credentials_enc=first.credentials_enc,
            env_vars_enc=first.env_vars_enc,
        )
        session.add(bot)
        bots.append(bot)
    await session.commit()
    return sorted(bots, key=lambda b: b.name), relay, node


async def manager(session: AsyncSession, role: str = "platform_admin") -> User:
    user = User(login_name="ops", display_name="运维", role=role)
    session.add(user)
    await session.commit()
    return user


async def switch_tasks(session: AsyncSession) -> list[Task]:
    rows = await session.execute(
        select(Task)
        .where(Task.kind == "relay_switch")
        .order_by(Task.id)
        .execution_options(populate_existing=True)
    )
    return list(rows.scalars())


async def events(session: AsyncSession) -> list[AutoSwitchEvent]:
    rows = await session.execute(
        select(AutoSwitchEvent)
        .order_by(AutoSwitchEvent.id)
        .execution_options(populate_existing=True)
    )
    return list(rows.scalars())


async def run(  # type: ignore[no-untyped-def]
    db_engine: AsyncEngine, node: RuntimeNode, actor: User, *, dry_run: bool = False, **kw
) -> Any:
    """发起一次迁出（`dry_run=True` 只预览）；`kw` 可以给 provider / cross_backend / ip / now。"""
    # 迁出的模块在用例里现导入：它还不存在时是用到它的用例失败，不是整个文件收集出错。
    from coreman.core.bots import evacuate

    values = {"provider": None, "ip": "192.0.2.10", "now": datetime.now(UTC), **kw}
    return await evacuate.evacuate(
        make_session_factory(db_engine),
        node_id=node.id,
        actor_id=actor.id,
        dry_run=dry_run,
        **values,
    )
```

`run` 在函数里现导入 `evacuate`：模块还不存在时，是用到它的用例失败，而不是整个文件收集出错。

- [ ] **Step 2: 写失败的测试**

新建 `tests/integration/test_evacuate.py`：

```python
"""迁出节点：给节点上每位员工挑一个别的节点上的实例并排切换作业。"""

from __future__ import annotations

import asyncio
import uuid
from collections import Counter
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bots import auto_switch, auto_switch_act
from coreman.core.bots.auto_switch import Candidate, Origin
from coreman.core.bots.switch_relay import SwitchError
from coreman.core.bus import tasks
from coreman.core.db.models import AuditLog, Bot, RuntimeNode, Task, User
from coreman.core.relay import seat_probe
from tests.integration.auto_switch_helpers import (
    account_quota,
    backend,
    other_relay,
    seat,
    set_mode,
)
from tests.integration.evacuate_helpers import crew, events, manager, run, switch_tasks


def brief(report: Any) -> list[tuple[str, str, str | None]]:
    return [(i.bot_name, i.status, i.target_runtime) for i in report.items]


async def test_dry_run_plans_every_employee_and_writes_nothing(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bots, relay, node = await crew(db_session, 3)
    await other_relay(db_session, "node-2")
    await other_relay(db_session, "node-3")
    # 本机的另一种 AI 不算迁出：不会被选。
    await other_relay(db_session, "node-1", "codex", node=node)
    actor = await manager(db_session)

    report = await run(db_engine, node, actor, dry_run=True)

    # 同一批里前面的员工选过的实例往后排：三位员工分到两台上。
    assert brief(report) == [
        ("演示00", "planned", "node-2 / claude"),
        ("演示01", "planned", "node-3 / claude"),
        ("演示02", "planned", "node-2 / claude"),
    ]
    first = report.items[0].as_json()
    assert first["from_runtime"] == "node-1 / claude" and first["task_id"] is None
    assert first["target"]["tier"] == 3 and first["target"]["lossy"] is False
    # 迁出从不只改绑定：返回里不带那个提示。
    assert first["target"]["capacity"] == "ok" and "rebind" not in first["target"]
    assert report.counts() == {"planned": 3} and report.assistants == 0
    # 预览什么都不写。
    assert await switch_tasks(db_session) == [] and await events(db_session) == []
    for bot in bots:
        await db_session.refresh(bot)
        assert bot.relay_server_id == relay.id and bot.workspace_state == "ready"


async def test_thirty_employees_are_spread_over_two_targets(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    from coreman.core.bots import evacuate

    bots, relay, node = await crew(db_session, 30)
    one = await other_relay(db_session, "node-2")
    two = await other_relay(db_session, "node-3", used=(60, 40))
    actor = await manager(db_session)

    report = await run(db_engine, node, actor)

    assert report.counts() == {"queued": 30}
    queued = await switch_tasks(db_session)
    assert len(queued) == 30 and {t.bot_id for t in queued} == {b.id for b in bots}
    targets = Counter(t.payload["target_relay_server_id"] for t in queued)
    assert targets == {str(one.id): 15, str(two.id): 15}
    task = queued[0]
    assert task.status == "queued" and task.lane == "normal"
    # 执行人只记在载荷里（原因见 evacuate._attempt）。
    assert task.user_id is None
    payload = task.payload
    assert payload["origin"] == "evacuate" and payload["user_id"] == str(actor.id)
    assert payload["workspace_mode"] == "copy" and payload["ip"] == "192.0.2.10"
    info = payload["auto"]
    assert info["trigger"] == "manual_evacuate" and info["hit"] is False
    assert info["origin"] == {
        "relay_id": str(relay.id),
        "seat_id": "default",
        "account": "a@example.com",
    }
    assert info["candidates"] == 2
    assert Candidate.from_json(info["candidate"]).relay_id in {one.id, two.id}
    # 排作业不动绑定，也还没有结论可记。
    assert await events(db_session) == []
    assert all(i.task_id is not None for i in report.items)
    # 都记着是从哪台节点迁出的：处理器据此一个一个做。
    assert {t.payload[evacuate.NODE_KEY] for t in queued} == {str(node.id)}


async def test_mode_and_the_employees_own_setting_do_not_stop_an_evacuation(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bots, _, node = await crew(db_session, 3)
    bots[0].auto_switch, bots[1].auto_switch = "off", "seat_only"
    await set_mode(db_session, "off")
    await other_relay(db_session, "node-2")
    actor = await manager(db_session)

    report = await run(db_engine, node, actor)

    assert report.counts() == {"queued": 3}


async def test_same_account_on_another_node_is_a_fine_target_but_an_exhausted_one_is_not(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    from coreman.core.bots import evacuate

    _, _, node = await crew(db_session)
    same = {"claude": backend(seat("default", "a@example.com", active=True))}
    await other_relay(db_session, "node-2", capabilities=same)
    row = await account_quota(db_session, "claude", "a@example.com", used=(30, 30))
    await db_session.commit()
    actor = await manager(db_session)

    report = await run(db_engine, node, actor, dry_run=True)
    assert brief(report) == [("演示00", "planned", "node-2 / claude")]
    # 自动切换不会换回同一个账号：这是迁出才有的。
    bot = await db_session.get(Bot, report.items[0].bot_id)
    assert bot is not None
    assert await auto_switch.plan_switch(db_session, bot, datetime.now(UTC)) == []

    row.exhausted_until = datetime.now(UTC) + timedelta(hours=2)
    await db_session.commit()
    report = await run(db_engine, node, actor, dry_run=True)
    assert [(i.status, i.reason) for i in report.items] == [("no_candidate", evacuate.NO_CANDIDATE)]


async def test_only_another_backend_left_is_used_and_marked_lossy(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    from coreman.core.bots import evacuate

    _, _, node = await crew(db_session)
    await other_relay(db_session, "node-2", "codex")
    actor = await manager(db_session)

    # 换过去模型会变：默认不去，如实说只有另一种 AI 可去。
    report = await run(db_engine, node, actor)
    assert [(i.status, i.reason) for i in report.items] == [("no_candidate", evacuate.CROSS_ONLY)]
    assert report.cross_only() == 1
    assert await switch_tasks(db_session) == []

    report = await run(db_engine, node, actor, dry_run=True, cross_backend=True)

    (item,) = report.items
    assert report.cross_only() == 0
    assert (item.status, item.target_runtime) == ("planned", "node-2 / codex")
    assert item.candidate is not None and item.candidate.lossy and item.candidate.tier == 5


async def test_unknown_quota_is_not_probed_and_recent_failures_are_avoided(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bots, relay, node = await crew(db_session)
    blank = await other_relay(db_session, "node-2", used=None)
    await other_relay(db_session, "node-3", used=None)
    actor = await manager(db_session)

    async def no_calls(*_args: object, **_kwargs: object) -> dict:
        raise AssertionError("迁出不该连节点")

    monkeypatch.setattr(seat_probe, "call_agent", no_calls)
    monkeypatch.setattr(auto_switch_act, "call_agent", no_calls)

    report = await run(db_engine, node, actor, dry_run=True)
    (item,) = report.items
    assert item.target_runtime == "node-2 / claude"
    assert item.candidate is not None and item.candidate.capacity == "unknown"

    # 这位员工刚在 node-2 上失败过：这次先不选它。
    failed = Candidate(
        tier=3,
        kind="relay",
        node_id=blank.runtime_node_id,
        node_name="node-2",
        provider="claude",
        relay_id=blank.id,
        seat_id=None,
        account="",
        capacity="unknown",
        used=None,
        lossy=False,
        needs_probe=True,
    )
    await auto_switch.record(
        db_session,
        bot_id=bots[0].id,
        trigger="manual_evacuate",
        mode="on",
        origin=Origin(relay.id, "default", "a@example.com"),
        outcome="failed",
        now=datetime.now(UTC),
        chosen=failed,
        error="目标目录属于其他员工，不能覆盖，请选择其他目录",
    )
    await db_session.commit()
    report = await run(db_engine, node, actor, dry_run=True)
    assert brief(report) == [("演示00", "planned", "node-3 / claude")]


async def test_employees_that_cannot_move_are_reported_with_the_reason(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coreman.core.bots import evacuate

    bots, relay, node = await crew(db_session, 5)
    disabled, migrating, queued, refused, fine = bots
    disabled.enabled = False
    migrating.workspace_state = "migrating"
    migrating.workspace_deadline = datetime.now(UTC) + timedelta(minutes=30)
    target = await other_relay(db_session, "node-2")
    actor = await manager(db_session)
    # 已经有一个切换作业排着（还没开始，工作目录状态还是 ready）。
    await tasks.enqueue(
        db_session,
        tasks.NewTask(
            bot_id=queued.id,
            kind="relay_switch",
            lane="normal",
            payload={"origin": "admin", "target_relay_server_id": str(target.id)},
        ),
    )
    await db_session.commit()
    real = evacuate.validate_switch

    async def validate(session, *, bot, **kw):  # type: ignore[no-untyped-def]
        if bot.id == refused.id:
            raise SwitchError(422, "目标运行时不属于本团队或公共池")
        return await real(session, bot=bot, **kw)

    monkeypatch.setattr(evacuate, "validate_switch", validate)

    report = await run(db_engine, node, actor)

    assert [(i.bot_name, i.status, i.reason) for i in report.items] == [
        ("演示00", "skipped", "员工已停用，要迁请手动切换"),
        ("演示01", "skipped", evacuate.IN_FLIGHT),
        ("演示02", "skipped", evacuate.IN_FLIGHT),
        ("演示03", "denied", "目标运行时不属于本团队或公共池"),
        ("演示04", "queued", None),
    ]
    # 只给能迁的那一位排了作业（另一条是本来就排着的）。
    assert [(t.bot_id, t.payload["origin"]) for t in await switch_tasks(db_session)] == [
        (queued.id, "admin"),
        (fine.id, "evacuate"),
    ]


async def test_private_runtimes_of_others_and_other_backends_on_this_node_are_not_targets(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    from coreman.core.bots import evacuate

    bots, _, node = await crew(db_session)
    owner = User(login_name="amy", display_name="Amy")
    db_session.add(owner)
    await db_session.flush()
    await other_relay(db_session, "node-2", visibility="private", owner_id=owner.id)
    await other_relay(db_session, "node-1", "codex", node=node)
    actor = await manager(db_session)

    report = await run(db_engine, node, actor)

    assert [(i.status, i.reason) for i in report.items] == [("no_candidate", evacuate.NO_CANDIDATE)]
    assert await switch_tasks(db_session) == []


async def test_only_one_backend_can_be_evacuated_and_assistants_are_only_counted(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    from tests.integration.assistant_helpers import into_assistant

    bots, relay, node = await crew(db_session, 3)
    codex = await other_relay(db_session, "node-1", "codex", node=node)
    bots[0].relay_server_id = codex.id
    owner = await db_session.get(User, bots[1].created_by)
    assert owner is not None
    bots[1].platform = "feishu"
    await into_assistant(db_session, bots[1], owner)
    await other_relay(db_session, "node-2")
    actor = await manager(db_session)

    report = await run(db_engine, node, actor, dry_run=True, provider="claude")
    # 个人助理不迁、不列名字，只报个数；Codex 上的那位不在这次的范围里。
    assert brief(report) == [("演示02", "planned", "node-2 / claude")]
    assert report.assistants == 1

    report = await run(db_engine, node, actor, dry_run=True, provider="codex")
    assert [i.bot_name for i in report.items] == ["演示00"] and report.assistants == 0


async def test_an_employee_in_the_middle_of_a_turn_still_gets_a_job(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bots, _, node = await crew(db_session)
    await other_relay(db_session, "node-2")
    actor = await manager(db_session)
    turn = await tasks.enqueue(
        db_session, tasks.NewTask(bot_id=bots[0].id, kind="cron", payload={})
    )
    assert turn is not None
    turn.status = "running"
    await db_session.commit()

    report = await run(db_engine, node, actor)

    # 手上有一轮在跑不妨碍排作业：作业开始后先隔离、等这一轮结束再搬。
    assert report.counts() == {"queued": 1}
    (job,) = await switch_tasks(db_session)
    assert job.status == "queued"


async def test_second_evacuation_of_the_same_node_adds_nothing(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    from coreman.core.bots import evacuate

    bots, _, node = await crew(db_session, 4)
    await other_relay(db_session, "node-2")
    await other_relay(db_session, "node-3")
    actor = await manager(db_session)

    first = await run(db_engine, node, actor)
    second = await run(db_engine, node, actor)

    assert first.counts() == {"queued": 4}
    assert [(i.status, i.reason) for i in second.items] == [("skipped", evacuate.IN_FLIGHT)] * 4
    assert len(await switch_tasks(db_session)) == 4


async def test_two_admins_evacuating_at_once_queue_one_job_per_employee(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bots, _, node = await crew(db_session, 6)
    await other_relay(db_session, "node-2")
    await other_relay(db_session, "node-3")
    actor = await manager(db_session)

    one, two = await asyncio.gather(run(db_engine, node, actor), run(db_engine, node, actor))

    queued = await switch_tasks(db_session)
    assert sorted(t.bot_id for t in queued) == sorted(b.id for b in bots)
    for left, right in zip(one.items, two.items, strict=True):
        assert left.bot_id == right.bot_id
        # 每位员工只有一边排上了，另一边看到的是「已有切换在进行」。
        assert sorted([left.status, right.status]) == ["queued", "skipped"]


async def test_jobs_waiting_from_an_evacuation_count_as_incoming_for_everyone(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    _, _, node = await crew(db_session, 2)
    one = await other_relay(db_session, "node-2")
    actor = await manager(db_session)

    await run(db_engine, node, actor)

    # 自动切换给别的员工挑目标时，也把迁出排着的这两个算作「正要换去」。
    counts = await auto_switch_act._incoming(db_session, datetime.now(UTC))
    assert counts == {one.id: 2}


async def test_missing_node_or_empty_node_is_an_empty_report(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    _, _, node = await crew(db_session)
    actor = await manager(db_session)
    empty = await other_relay(db_session, "node-2")
    spare = await db_session.get(RuntimeNode, empty.runtime_node_id)
    assert spare is not None
    await db_session.commit()

    report = await run(db_engine, spare, actor)
    assert report.items == [] and report.assistants == 0 and report.counts() == {}
    ghost = RuntimeNode(id=uuid.uuid4(), name="ghost")
    report = await run(db_engine, ghost, actor)
    assert report.items == []
    assert (await db_session.scalar(select(AuditLog.id).limit(1))) is None
    assert (await db_session.scalar(select(Task.id).limit(1))) is None


async def test_jobs_of_one_node_go_one_at_a_time(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    from coreman.core.bots import evacuate

    _, _, node = await crew(db_session, 3)
    await other_relay(db_session, "node-2")
    actor = await manager(db_session)
    await run(db_engine, node, actor)
    first, second, third = await switch_tasks(db_session)

    async def waits(task: Task) -> bool:
        return await evacuate.ahead(db_session, task.id, task.payload)

    # 号最小的不等；后面的等前面的。
    assert [await waits(t) for t in (first, second, third)] == [False, True, True]
    # 前面的在跑时照样等；结束了（不论结论）就轮到下一个。
    first.status = "running"
    await db_session.commit()
    assert await waits(second)
    first.status = "failed"
    await db_session.commit()
    assert [await waits(t) for t in (second, third)] == [False, True]
    # 别的节点迁出的作业、别的来源的切换作业不挡它；载荷里没记节点的不等。
    other = dict(third.payload, **{evacuate.NODE_KEY: str(uuid.uuid4())})
    assert not await evacuate.ahead(db_session, third.id, other)
    assert not await evacuate.ahead(db_session, third.id, {"origin": "evacuate"})
    # 等待有上限：从排上算起超过 QUEUE_MAX 的算过期（时间读不出来的不算）。
    now = datetime.now(UTC)
    assert not evacuate.expired(third.payload, now + evacuate.QUEUE_MAX - timedelta(minutes=1))
    assert evacuate.expired(third.payload, now + evacuate.QUEUE_MAX + timedelta(minutes=1))
    assert not evacuate.expired({"auto": {"at": "soon"}}, now)
    assert not evacuate.expired({}, now)


async def test_report_counts_what_employees_that_already_left_still_keep_on_the_node(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    from coreman.core.chat import sessions
    from coreman.core.db.models import BackgroundRun

    bots, relay, node = await crew(db_session, 2)
    elsewhere = await other_relay(db_session, "node-2")
    actor = await manager(db_session)
    gone, staying = bots
    # 一位员工已经只改绑定换到了 node-2：它的一个会话的原生记录还在这台节点上，一段后台任务
    # 也还在这台节点上跑。
    gone.relay_server_id = elsewhere.id
    info = await sessions.get_or_create(
        db_session,
        bot_id=gone.id,
        session_key="zs",
        backend="claude",
        ttl_hours=72,
        speaker_user_id=None,
    )
    await sessions.mark_rebound(
        db_session,
        gone.id,
        relay_sessions={info.relay_session_id},
        relay_id=relay.id,
        directory=gone.working_dir,
    )
    for bot in (gone, staying):
        db_session.add(
            BackgroundRun(
                bot_id=bot.id,
                session_key="zs",
                relay_session_id=uuid.uuid4(),
                relay_server_id=relay.id,
                origin_task_id=1,
                owner_platform_user_id="zhangsan",
                platform="wecom",
                chat_id="zs",
                chat_type="single",
                state="running",
                deadline=datetime.now(UTC) + timedelta(hours=1),
            )
        )
    await db_session.commit()

    report = await run(db_engine, node, actor, dry_run=True)

    # 还在这台节点上的那位由它自己的作业收拾，不数。
    assert [i.bot_name for i in report.items] == [staying.name]
    assert (report.sessions_left, report.background_left) == (1, 1)
    spare = await db_session.get(RuntimeNode, elsewhere.runtime_node_id)
    assert spare is not None
    other = await run(db_engine, spare, actor, dry_run=True)
    assert (other.sessions_left, other.background_left) == (0, 0)
```

这些用例各自钉住的事（改实现时对照）：

- 预览把三位员工分到两台上、什么都不写；三十位员工、两个目标各十五位，载荷的形状，任务行上不带 `user_id`。
- 全平台档位关着、员工设成不换或只换席位，照样迁。
- 别的节点上与当前账号相同的实例可以去（自动切换的方案里没有它）；那个账号已知用完时不去。
- 只剩另一种 AI 时：不允许就是 `no_candidate`、原因 `CROSS_ONLY`；允许了才选，标 `lossy`、第 5 层。
- 余量不知道的不连节点读额度；刚失败过的目标先不选。
- 已停用、正在迁移、已有切换作业排着、被校验挡下的员工各自的结论与原因。
- 别人的私有运行时、本机的另一种 AI 不是目标。
- 只迁一种 AI；个人助理只计数。
- 手上有一轮在跑的员工照样排作业。
- 同一台节点迁两次、两位管理员同时迁：每位员工只有一个作业。
- 迁出排着的作业算进「正要换去」的个数（自动切换给别的员工挑目标时用）。
- 节点不存在、节点上没有员工：空报告。
- `ahead` / `expired`：号最小的不等；前面的结束了（不论结论）就不再挡着；别的节点、没记节点的不挡；超过 `QUEUE_MAX` 算过期。
- 报告里留在这台节点上的会话数、后台任务数只数已经换走的员工的。

- [ ] **Step 3: 跑测试确认失败**

Run: `uv run pytest tests/integration/test_evacuate.py -q`
Expected: 16 条全部 FAIL：`ImportError: cannot import name 'evacuate' from 'coreman.core.bots'`——是用例（或测试公共件 `run`）现导入这个模块时报的，不是收集错误。

- [ ] **Step 4: 常量与 `plan_switch(same_account=)`**

在 `coreman/core/bots/auto_switch.py` 里，把

```python
# 不自动换席位的 AI：Antigravity 换席位是对调正在跑的对话也在用的令牌文件，跑着的 agy 会不会
# 把刷新的令牌写回去还没实测，自动切换偏偏在有对话时发生；它的员工只换到别的实例。
NO_AUTO_SEAT_PROVIDERS = frozenset({"antigravity"})


async def mode(store: SettingsStore) -> str:
```

改成：

```python
# 不自动换席位的 AI：Antigravity 换席位是对调正在跑的对话也在用的令牌文件，跑着的 agy 会不会
# 把刷新的令牌写回去还没实测，自动切换偏偏在有对话时发生；它的员工只换到别的实例。
NO_AUTO_SEAT_PROVIDERS = frozenset({"antigravity"})
# 管理员迁出一台节点上的全部员工（见 core/bots/evacuate.py）：切换作业载荷里的 origin，
# 以及记录里的 trigger。
EVACUATE_ORIGIN = "evacuate"
EVACUATE_TRIGGER = "manual_evacuate"


async def mode(store: SettingsStore) -> str:
```

在 `coreman/core/bots/auto_switch.py` 里，把

```python
    setting: Setting | None = None,
    actor: User | None = None,
    exhausted: bool = False,
) -> list[Candidate]:
    """这位员工现在可以换去哪，按优先级排好。只读，不取任何锁。

```

改成：

```python
    setting: Setting | None = None,
    actor: User | None = None,
    exhausted: bool = False,
    same_account: bool = False,
) -> list[Candidate]:
    """这位员工现在可以换去哪，按优先级排好。只读，不取任何锁。

```

在 `coreman/core/bots/auto_switch.py` 里，把

```python
    也不再只剩席位。不给（无人值守）就按员工创建人的身份过，而且创建人一律按普通成员算
    （`member_can_use`）：没有人在场确认，管理者身份带来的「仅管理员可见」和别的团队的实例
    都不去。`exhausted=True` 时账号已用完的也列出来（排在各层最后，带预计恢复时间），用来算
    「都没余量时等到什么时候」。
    """
    if not plannable(bot):
        return []
```

改成：

```python
    也不再只剩席位。不给（无人值守）就按员工创建人的身份过，而且创建人一律按普通成员算
    （`member_can_use`）：没有人在场确认，管理者身份带来的「仅管理员可见」和别的团队的实例
    都不去。`exhausted=True` 时账号已用完的也列出来（排在各层最后，带预计恢复时间），用来算
    「都没余量时等到什么时候」。`same_account=True`（迁出节点时）别的实例上与当前账号相同的
    也列出来：那时换机不是因为账号用完，另一台机器上的同一个账号照样能用。
    """
    if not plannable(bot):
        return []
```

在 `coreman/core/bots/auto_switch.py` 里，把

```python
        )
        if room.state == "exhausted" and not exhausted:
            continue
        if current_account and relay.model_provider == provider and ref.account == current_account:
            continue
        # 助理只能去助理池或所有者本人的私有运行时；普通员工不能进助理的节点。
        problem = (
```

改成：

```python
        )
        if room.state == "exhausted" and not exhausted:
            continue
        if (
            not same_account
            and current_account
            and relay.model_provider == provider
            and ref.account == current_account
        ):
            continue
        # 助理只能去助理池或所有者本人的私有运行时；普通员工不能进助理的节点。
        problem = (
```

- [ ] **Step 5: `PLACED_ORIGINS`、`tried_targets`、`recheck_target`**

`recheck` 的后半段原样挪进新函数 `recheck_target`，`_fresh_plan` 开头的那段查询原样挪进 `tried_targets`，行为都不变：

在 `coreman/core/bots/auto_switch_act.py` 里，把

```python
FLAP_WINDOW = timedelta(minutes=10)
# 同一次事件里别的员工刚被换去、或正要换去的实例往后排：看这么久之内的。
HERD_WINDOW = timedelta(minutes=10)


@dataclass(frozen=True)
```

改成：

```python
FLAP_WINDOW = timedelta(minutes=10)
# 同一次事件里别的员工刚被换去、或正要换去的实例往后排：看这么久之内的。
HERD_WINDOW = timedelta(minutes=10)
# 平台替员工挑目标的切换作业：额度用完时自动排的，和管理员迁出节点时排的。
PLACED_ORIGINS = ("auto", auto_switch.EVACUATE_ORIGIN)


@dataclass(frozen=True)
```

在 `coreman/core/bots/auto_switch_act.py` 里，把

```python


async def _incoming(session: AsyncSession, now: datetime) -> Counter[uuid.UUID]:
    """各实例上「平台正要换来」和「刚换来」的员工数：排队或进行中的自动切换作业，加上
    `HERD_WINDOW` 之内换成的。绑定数要等作业做完才变，一个账号用完时它上面的员工会同时来挑。"""
    counts: Counter[uuid.UUID] = Counter()
    target = Task.payload["target_relay_server_id"].astext
    queued = await session.execute(
```

改成：

```python


async def _incoming(session: AsyncSession, now: datetime) -> Counter[uuid.UUID]:
    """各实例上「平台正要换来」和「刚换来」的员工数：排队或进行中的、由平台挑目标的切换作业
    （自动切换与迁出节点），加上 `HERD_WINDOW` 之内换成的。绑定数要等作业做完才变，一个账号
    用完、或一台节点迁出时，上面的员工会同时来挑。"""
    counts: Counter[uuid.UUID] = Counter()
    target = Task.payload["target_relay_server_id"].astext
    queued = await session.execute(
```

在 `coreman/core/bots/auto_switch_act.py` 里，把

```python
        .where(
            Task.kind == "relay_switch",
            Task.status.in_(tasks.OPEN),
            Task.payload["origin"].astext == "auto",
        )
        .group_by(target)
    )
```

改成：

```python
        .where(
            Task.kind == "relay_switch",
            Task.status.in_(tasks.OPEN),
            Task.payload["origin"].astext.in_(PLACED_ORIGINS),
        )
        .group_by(target)
    )
```

在 `coreman/core/bots/auto_switch_act.py` 里，把

```python
    return (kind, relay_id, seat_id)


async def _fresh_plan(session: AsyncSession, bot: Bot, now: datetime) -> list[Candidate]:
    """此刻的方案：去掉刚失败过或刚被跳过的候选（不在同一个坏目标上打转），并把同一次事件里
    别的员工已经选了的实例往后排（不让一个账号上的员工都挤到同一台）。"""
    rows = await session.execute(
        select(
            AutoSwitchEvent.kind, AutoSwitchEvent.target_relay_id, AutoSwitchEvent.target_seat_id
        ).where(
            AutoSwitchEvent.bot_id == bot.id,
            AutoSwitchEvent.outcome.in_(("failed", "skipped")),
            AutoSwitchEvent.kind.is_not(None),
            AutoSwitchEvent.created_at > now - RETRY_AFTER,
        )
    )
    tried = {_target(*row) for row in rows}
    plan = [
        c
        for c in await auto_switch.plan_switch(session, bot, now)
```

改成：

```python
    return (kind, relay_id, seat_id)


async def tried_targets(
    session: AsyncSession, bot_id: uuid.UUID, now: datetime
) -> set[tuple[Any, ...]]:
    """这位员工在 `RETRY_AFTER` 之内失败过或被跳过的候选，每个是（kind，实例，席位）。"""
    rows = await session.execute(
        select(
            AutoSwitchEvent.kind, AutoSwitchEvent.target_relay_id, AutoSwitchEvent.target_seat_id
        ).where(
            AutoSwitchEvent.bot_id == bot_id,
            AutoSwitchEvent.outcome.in_(("failed", "skipped")),
            AutoSwitchEvent.kind.is_not(None),
            AutoSwitchEvent.created_at > now - RETRY_AFTER,
        )
    )
    return {_target(*row) for row in rows}


async def _fresh_plan(session: AsyncSession, bot: Bot, now: datetime) -> list[Candidate]:
    """此刻的方案：去掉刚失败过或刚被跳过的候选（不在同一个坏目标上打转），并把同一次事件里
    别的员工已经选了的实例往后排（不让一个账号上的员工都挤到同一台）。"""
    tried = await tried_targets(session, bot.id, now)
    plan = [
        c
        for c in await auto_switch.plan_switch(session, bot, now)
```

在 `coreman/core/bots/auto_switch_act.py` 里，把

```python
        info.get("hit") and current.seat_id == source.get("seat_id")
    ):
        raise Superseded("当前账号已有余量，不用换了")
    try:
        target_id = uuid.UUID(str(payload.get("target_relay_server_id")))
    except ValueError:
```

改成：

```python
        info.get("hit") and current.seat_id == source.get("seat_id")
    ):
        raise Superseded("当前账号已有余量，不用换了")
    await recheck_target(session, payload, now)


async def recheck_target(session: AsyncSession, payload: dict[str, Any], now: datetime) -> None:
    """切换作业开始执行时看目标还能不能去：目标实例所在节点离线、在下线，目标实例状态异常，
    或它当前席位的账号此刻已经用完，都抛 `Superseded`。自动切换与迁出节点的作业共用。"""
    try:
        target_id = uuid.UUID(str(payload.get("target_relay_server_id")))
    except ValueError:
```

这个文件在台账里登记的 `Task.payload` 引用是 2 处（`_incoming` 里的 `target_relay_server_id` 与 `origin`）：这里只是改了其中一处的比较方式，数目不变。

- [ ] **Step 6: 迁出**

新建 `coreman/core/bots/evacuate.py`：

```python
"""迁出一台节点上的全部员工：管理员在节点上发起，平台给上面每位员工各挑一个别的节点上的实例，
排一个切换作业（与管理台的切换同一个处理器）。维护机器、下线节点之前用。

这是人发起的操作：不看全平台自动切换的档位，也不看员工自己的「额度用完时自动换运行时」设置
（设成不换、只换席位的照样迁）。个人助理不迁：它换机不带目录内容，而且只有所有者本人能给它换
运行时，这里只报个数。

挑目标用自动切换的那套排法（`plan_switch`），差别有五处：

- 可见性与团队策略按发起迁出的管理员的身份过，和他在管理台手动切换时一样；
- 只要别的节点上的实例：换席位、本机的另一种 AI 都不算迁出；
- 与员工当前账号相同的实例也可以去（迁出不是因为账号用完；账号真用完了的照旧不选）；
- 另一种 AI 上的实例默认不去（换过去模型会变）；发起时明确允许了才去；
- 同一批里前面的员工已经选了的实例往后排（`spread`），不让大家都挤到同一台。

余量不知道的候选不先读额度（读一次要等节点，预览不该有副作用）：排在同一层有余量的后面，
轮到了就用。这位员工最近失败过或被跳过的目标先不选（与自动切换同一个时限）。

每位员工：先过切换的全部校验（其中取目标节点的锁），再锁员工行并复查，然后排作业——加锁顺序
与管理台发起切换、自动切换一致。作业的载荷 origin=evacuate；处理器执行前用 `recheck` 复查，
不发聊天回执，结论记进 `auto_switch_events`（trigger=manual_evacuate，mode 一律记 on：这是
动了手的）。

同一台节点迁出的作业一个一个做（`ahead`）：节点上的目录操作本来就是串行的，一起开始只会让
后面的员工隔离着干等前面的搬完。排在后面的作业不占槽位，每隔 `QUEUE_POLL_SECONDS` 看一次；
这期间它的员工照常在原节点上工作。等过了 `QUEUE_MAX` 的不做了，记成跳过。

迁出的作业从不「只改绑定」（见 core/bots/rebind.py）：那条路把手上的轮次、后台任务和还没接
过来的会话留在原节点上，而迁出就是为了让原节点可以停。它照原来的流程隔离、等手上这一轮、
把会话搬过去。
"""

from __future__ import annotations

import uuid
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from functools import partial
from typing import Any, Literal

from sqlalchemy import func, select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from coreman.core.bots import auto_switch, auto_switch_act
from coreman.core.bots.auto_switch import Candidate, Origin
from coreman.core.bots.switch_relay import SwitchError, validate_switch
from coreman.core.bus import tasks
from coreman.core.db.models import (
    BackgroundRun,
    Bot,
    BotMember,
    ChatSession,
    RelayServer,
    RuntimeNode,
    Task,
    User,
)
from coreman.core.logging import get_logger
from coreman.core.relay.labels import relay_label

log = get_logger(__name__)

ORIGIN = auto_switch.EVACUATE_ORIGIN
TRIGGER = auto_switch.EVACUATE_TRIGGER
Status = Literal["planned", "queued", "no_candidate", "skipped", "denied", "failed"]

IN_FLIGHT = "已有切换或工作目录操作在进行"
MOVED = "员工已不在原来的运行时上，或现在不能切换"
NO_CANDIDATE = "别的节点上没有这位员工能用、且有余量的运行时"
CROSS_ONLY = "别的节点上只有另一种 AI 的运行时可去（换过去模型会变），这次没有允许"
QUEUE_EXPIRED = "排在前面的迁出作业太久没有做完，这位员工没有迁"
# 作业载荷里记着从哪台节点迁出：同一台节点的作业按这个键排队，一个一个做。
NODE_KEY = "evacuate_node"
# 前面还有同一台节点的作业没做完时，隔这么久再看一次；从排作业算起最多等这么久。任务的认领
# 次数是 16 位整数，每看一次加一：等待必须有上限。
QUEUE_POLL_SECONDS = 30.0
QUEUE_MAX = timedelta(hours=6)


@dataclass(frozen=True)
class Item:
    """一位员工的结论。`planned` 只在预览里出现（会换到 `candidate`），`queued` 是已经排了作业；
    `no_candidate` 没有可去的地方；`skipped` 这位员工现在不能迁（`reason`）；`denied` 候选都被
    切换的规则挡下；`failed` 数据库繁忙等，稍后重试。"""

    bot_id: uuid.UUID
    bot_key: str
    bot_name: str
    from_runtime: str
    status: Status
    reason: str | None = None
    candidate: Candidate | None = None
    target_runtime: str | None = None
    task_id: int | None = None

    def as_json(self) -> dict[str, Any]:
        chosen = self.candidate
        return {
            "bot_id": str(self.bot_id),
            "bot_key": self.bot_key,
            "bot_name": self.bot_name,
            "from_runtime": self.from_runtime,
            "status": self.status,
            "reason": self.reason,
            "target": {
                "relay_id": str(chosen.relay_id),
                "runtime": self.target_runtime,
                "provider": chosen.provider,
                "account": chosen.account,
                "tier": chosen.tier,
                "lossy": chosen.lossy,
                "capacity": chosen.capacity,
            }
            if chosen is not None
            else None,
            "task_id": self.task_id,
        }


@dataclass(frozen=True)
class Report:
    items: list[Item] = field(default_factory=list)
    # 这台节点上不随迁出移动的个人助理个数（只报个数：助理只对所有者可见）。
    assistants: int = 0
    # 已经换到别处的员工留在这台节点上的东西（只改绑定换走时留下的，见 core/bots/rebind.py）：
    # 原生记录还在这台节点上、没接过去的会话数，和还在这台节点上跑的后台任务数。节点停掉之后，
    # 前者各自的下一轮退回带对话原文续接，后者中断。都是上限：记号作废了的也数在内。
    sessions_left: int = 0
    background_left: int = 0

    def counts(self) -> dict[str, int]:
        return dict(Counter(item.status for item in self.items))

    def cross_only(self) -> int:
        """只因为没允许换到另一种 AI 而没有可去之处的员工数。"""
        return sum(1 for item in self.items if item.reason == CROSS_ONLY)


async def _targets(
    session: AsyncSession,
    bot: Bot,
    node_id: uuid.UUID,
    actor: User,
    incoming: Counter[uuid.UUID],
    cross_backend: bool,
    now: datetime,
) -> tuple[list[Candidate], bool]:
    """这位员工可以迁去的地方，按先后排好：别的节点上的实例，去掉刚失败过的；没允许换到另一种
    AI 时也去掉那些。第二项：是不是只因为没允许换到另一种 AI 才没有可去的地方。"""
    tried = await auto_switch_act.tried_targets(session, bot.id, now)
    plan = [
        c
        for c in await auto_switch.plan_switch(
            session, bot, now, setting="on", actor=actor, same_account=True
        )
        if c.kind == "relay"
        and c.node_id != node_id
        and (c.kind, c.relay_id, c.seat_id) not in tried
    ]
    allowed = [c for c in plan if cross_backend or not c.lossy]
    return auto_switch.spread(allowed, incoming), bool(plan) and not allowed


async def _attempt(
    factory: async_sessionmaker[AsyncSession],
    *,
    bot_id: uuid.UUID,
    actor_id: uuid.UUID,
    origin: Origin,
    candidate: Candidate,
    candidates: int,
    node_id: uuid.UUID,
    dry_run: bool,
    ip: str | None,
    now: datetime,
) -> tuple[Status, str | None, int | None]:
    """把这位员工排去 `candidate`。返回（结论，原因，作业号）。

    与自动切换排作业（`auto_switch_act._try_relay`）同一个顺序：校验（取目标节点的锁）→ 锁员工
    → 锁下复查 → 排作业。预览只做到校验为止，什么都不写。
    """
    try:
        async with factory() as session:
            target = await session.get(RelayServer, candidate.relay_id)
            bot = await session.get(Bot, bot_id, populate_existing=True)
            actor = await session.get(User, actor_id)
            if target is None or actor is None:
                return "denied", "目标运行时未注册或不可用", None
            if (
                bot is None
                or not auto_switch.plannable(bot)
                or bot.relay_server_id != origin.relay_id
            ):
                return "skipped", MOVED, None
            member_ids = set(
                await session.scalars(select(BotMember.user_id).where(BotMember.bot_id == bot.id))
            )
            await validate_switch(
                session, bot=bot, target=target, model=None, actor=actor, member_ids=member_ids
            )
            if dry_run:
                return "planned", None, None
            # 与管理台发起切换同一把锁、同一组判断：同一位员工同一时刻只有一个切换作业。
            await session.refresh(bot, with_for_update=True)
            if await auto_switch_act._switch_in_flight(session, bot):
                return "skipped", IN_FLIGHT, None
            if not auto_switch.plannable(bot) or bot.relay_server_id != origin.relay_id:
                return "skipped", MOVED, None
            task = await tasks.enqueue(
                session,
                tasks.NewTask(
                    bot_id=bot.id,
                    kind="relay_switch",
                    # 切换要等员工手上这一轮结束，可能很久，不占快车道的槽位。
                    lane="normal",
                    priority=5,
                    # 任务行上不记 user_id（执行人在载荷里）：还没升级的看护进程不认识这个来源，
                    # 作业断了会把它当成一轮对话收尾；行上带着人时那条路会卡住看护进程。
                    payload={
                        "origin": ORIGIN,
                        NODE_KEY: str(node_id),
                        "user_id": str(actor.id),
                        "target_relay_server_id": str(target.id),
                        "workspace_mode": "copy",
                        "ip": ip,
                        # 与自动切换的作业同一个形状：处理器据此复查并记下结论。
                        "auto": {
                            "trigger": TRIGGER,
                            "origin": {
                                "relay_id": str(origin.relay_id),
                                "seat_id": origin.seat_id,
                                "account": origin.account,
                            },
                            "hit": False,
                            "candidate": candidate.as_json(),
                            "candidates": candidates,
                            "at": now.isoformat(),
                        },
                    },
                ),
            )
            await session.commit()
            return "queued", None, task.id if task is not None else None
    except SwitchError as exc:
        return "denied", exc.message, None
    except DBAPIError:
        log.warning("evacuate_db_error", bot_id=str(bot_id), exc_info=True)
        return "failed", "数据库繁忙，稍后再试", None


async def _one(
    factory: async_sessionmaker[AsyncSession],
    *,
    bot_id: uuid.UUID,
    node_id: uuid.UUID,
    actor_id: uuid.UUID,
    incoming: Counter[uuid.UUID],
    cross_backend: bool,
    dry_run: bool,
    ip: str | None,
    now: datetime,
) -> Item | None:
    """一位员工：排出候选，按顺序试到第一个过了校验的。"""
    async with factory() as session:
        bot = await session.get(Bot, bot_id)
        actor = await session.get(User, actor_id)
        relay = (
            await session.get(RelayServer, bot.relay_server_id)
            if bot is not None and bot.relay_server_id
            else None
        )
        if bot is None or actor is None or relay is None or relay.runtime_node_id != node_id:
            # 列出来之后被删了，或者已经不在这台节点上：不用迁。
            return None
        node = await session.get(RuntimeNode, node_id)
        item = partial(
            Item,
            bot_id=bot.id,
            bot_key=bot.bot_key,
            bot_name=bot.name,
            from_runtime=relay_label(relay, node),
        )
        if not bot.enabled:
            return item(status="skipped", reason="员工已停用，要迁请手动切换")
        if await auto_switch_act._switch_in_flight(session, bot):
            return item(status="skipped", reason=IN_FLIGHT)
        if not auto_switch.plannable(bot):
            return item(status="skipped", reason="工作目录不是就绪状态")
        plan, cross_only = await _targets(
            session, bot, node_id, actor, incoming, cross_backend, now
        )
        origin = await auto_switch.origin_of(session, relay, None)
    if not plan:
        return item(status="no_candidate", reason=CROSS_ONLY if cross_only else NO_CANDIDATE)
    refused: str | None = None
    for candidate in plan:
        status, reason, task_id = await _attempt(
            factory,
            bot_id=bot_id,
            actor_id=actor_id,
            origin=origin,
            candidate=candidate,
            candidates=len(plan),
            node_id=node_id,
            dry_run=dry_run,
            ip=ip,
            now=now,
        )
        if status == "denied":
            # 这个去不了：记下原因，试下一个。
            refused = refused or reason
            continue
        if status in ("planned", "queued"):
            incoming[candidate.relay_id] += 1
            return item(
                status=status,
                candidate=candidate,
                target_runtime=f"{candidate.node_name} / {candidate.provider}",
                task_id=task_id,
            )
        return item(status=status, reason=reason)
    return item(status="denied", reason=refused)


async def evacuate(
    factory: async_sessionmaker[AsyncSession],
    *,
    node_id: uuid.UUID,
    provider: str | None,
    actor_id: uuid.UUID,
    dry_run: bool,
    cross_backend: bool = False,
    ip: str | None,
    now: datetime,
) -> Report:
    """给 `node_id` 上（`provider` 给了就只看这种 AI）的每位员工排一个换到别的节点的切换作业。

    `dry_run=True` 只算不排：返回每位员工会换到哪，什么都不写。逐个员工处理，各用各的短事务：
    一位员工出错不影响别人，也不会同时占着好几位员工的行锁。`cross_backend=True` 才会把员工换到
    另一种 AI 上（模型会变）。排上的作业由处理器一个一个做（见 `ahead`）。
    """
    async with factory() as session:
        here = select(RelayServer.id).where(RelayServer.runtime_node_id == node_id)
        relays = here
        if provider is not None:
            relays = relays.where(RelayServer.model_provider == provider)
        rows = (
            await session.execute(
                select(Bot.id, Bot.kind)
                .where(Bot.relay_server_id.in_(relays))
                .order_by(Bot.name, Bot.id)
            )
        ).all()
        incoming = await auto_switch_act._incoming(session, now)
        sessions_left, background_left = await _left_behind(session, here)
    items: list[Item] = []
    for bot_id, kind in rows:
        if kind != "standard":
            continue
        item = await _one(
            factory,
            bot_id=bot_id,
            node_id=node_id,
            actor_id=actor_id,
            incoming=incoming,
            cross_backend=cross_backend,
            dry_run=dry_run,
            ip=ip,
            now=now,
        )
        if item is not None:
            items.append(item)
    report = Report(
        items,
        assistants=sum(1 for _, kind in rows if kind != "standard"),
        sessions_left=sessions_left,
        background_left=background_left,
    )
    log.info("node_evacuate", node_id=str(node_id), dry_run=dry_run, counts=report.counts())
    return report


async def _left_behind(session: AsyncSession, here: Any) -> tuple[int, int]:
    """已经换到别处的员工留在这台节点（`here` 是它上面的实例）上的会话数与后台任务数。"""
    names = [str(relay_id) for relay_id in await session.scalars(here)]
    if not names:
        return 0, 0
    sessions_left = await session.scalar(
        select(func.count())
        .select_from(ChatSession)
        .where(ChatSession.rebound_from["relay"].astext.in_(names))
    )
    background_left = await session.scalar(
        select(func.count())
        .select_from(BackgroundRun)
        .where(
            BackgroundRun.state == "running",
            BackgroundRun.relay_server_id.in_(here),
            BackgroundRun.bot_id.not_in(select(Bot.id).where(Bot.relay_server_id.in_(here))),
        )
    )
    return int(sessions_left or 0), int(background_left or 0)


async def ahead(session: AsyncSession, task_id: int, payload: dict[str, Any]) -> bool:
    """同一台节点迁出的作业里，有没有排在这个作业前面、还没结束的。有就先不做（一个一个做）。

    只看任务号更小的：号最小的那个永远不用等，所以不会互相等死。前面的作业结束（做完、失败、
    被取消、进程没了被看护收走）后就不再挡着。载荷里没有节点（别的版本排的）时不等。
    """
    node = payload.get(NODE_KEY)
    if not node:
        return False
    found = await session.scalar(
        select(Task.id)
        .where(
            Task.kind == "relay_switch",
            Task.status.in_(tasks.OPEN),
            Task.id < task_id,
            Task.payload[NODE_KEY].astext == str(node),
        )
        .limit(1)
    )
    return found is not None


def expired(payload: dict[str, Any], now: datetime) -> bool:
    """这个作业从排上算起已经等过了 `QUEUE_MAX`（排的时间读不出来的按没过算）。"""
    try:
        queued_at = datetime.fromisoformat(str((payload.get("auto") or {}).get("at")))
        return now - queued_at > QUEUE_MAX
    except (TypeError, ValueError):
        return False


async def recheck(
    session: AsyncSession, bot: Bot, payload: dict[str, Any], now: datetime, *, task_id: int
) -> bool:
    """迁出作业开始执行时再看一眼：排队和等上一轮的工夫情况可能变了。不该再换时抛
    `auto_switch_act.Superseded`（记成跳过）。

    与自动切换的复查不同：不看全平台档位、不看员工自己的设置，原来的账号有没有余量也不拦——
    迁出不是因为额度。员工已经不在排作业时的那个实例上（有人手动换过），或目标已经不能用
    （离线、在下线、状态异常、账号额度用完），才不换。前面还有同一台节点的作业没做完（处理器
    只在等过了 `QUEUE_MAX` 时才会带着这种情况走到这里）也不换。

    返回员工此刻的账号还能不能用（余量不知道的算能用）。能用时处理器先预同步：那期间员工照常
    工作；已经用完的本来就干不了活，一开始就隔离，和额度引发的切换一样。
    """
    if await ahead(session, task_id, payload):
        raise auto_switch_act.Superseded(QUEUE_EXPIRED)
    source: dict[str, Any] = (payload.get("auto") or {}).get("origin") or {}
    if bot.relay_server_id is None or str(bot.relay_server_id) != str(source.get("relay_id")):
        raise auto_switch_act.Superseded("员工已不在原来的运行时上")
    await auto_switch_act.recheck_target(session, payload, now)
    _, _, room = await auto_switch_act._current(session, bot.relay_server_id, now)
    return room.state != "exhausted"
```

几处容易写错的地方：

- `_one` 里读员工、排候选用一个会话，`_attempt` 每个候选另开一个会话：一个候选被校验挡下之后，它的会话随之结束，再试下一个；不会同时拿着两个候选的锁。
- `_attempt` 里 `validate_switch` 在锁员工行之前调用；`session.refresh(bot, with_for_update=True)` 之后只做判断和排作业，不连节点、不读设置。
- 预览（`dry_run`）在 `validate_switch` 之后就返回：会话关闭时回滚，什么都没写。
- `incoming` 是这一批共用的计数：选中了（预览里的 `planned` 也算）就加一，后面的员工经 `spread` 把它往后排。
- 作业一次全部排上（不设 `run_after`）；一个一个做靠处理器在开始时问 `ahead`（任务 3）。
- `plan_switch(..., setting="on", actor=actor, same_account=True)`：`setting="on"` 让员工自己的设置不起作用；`actor` 让可见性与团队策略按管理员的身份过。
- `ahead` 只看任务号更小的：号最小的永远不等，不会互相等死。
- 「有没有别的切换在进行」用已有的 `auto_switch_act._switch_in_flight`。

- [ ] **Step 7: 台账登记**

`evacuate.ahead` 按载荷键 `evacuate_node` 筛 `relay_switch` 作业，是一处新的 `Task.payload` 引用：

在 `tests/unit/test_assistant_sealed_ledger.py` 里，把

```python
    # 平台自己排的切换作业各去了哪：只按明文载荷键 origin / target_relay_server_id
    # 筛 relay_switch 作业；个人助理只换席位，不会有这种作业
    "coreman/core/bots/auto_switch_act.py": 2,
    # 取消群承接任务：按明文载荷键 api_task_id 找群主会话里它的续接轮；群承接不用于个人助理
    "coreman/core/api_tasks/control.py": 1,
    # 群承接任务的写操作：按明文载荷键 api_task_id 筛群主会话里的轮次；群承接不用于个人助理
```

改成：

```python
    # 平台自己排的切换作业各去了哪：只按明文载荷键 origin / target_relay_server_id
    # 筛 relay_switch 作业；个人助理只换席位，不会有这种作业
    "coreman/core/bots/auto_switch_act.py": 2,
    # 同一台节点迁出的作业排队：只按明文载荷键 evacuate_node 筛 relay_switch 作业；个人助理不迁出
    "coreman/core/bots/evacuate.py": 1,
    # 取消群承接任务：按明文载荷键 api_task_id 找群主会话里它的续接轮；群承接不用于个人助理
    "coreman/core/api_tasks/control.py": 1,
    # 群承接任务的写操作：按明文载荷键 api_task_id 筛群主会话里的轮次；群承接不用于个人助理
```

- [ ] **Step 8: 跑测试确认通过**

Run: `uv run pytest tests/integration/test_evacuate.py -q`
Expected: 全部 PASS（16 条）。并发的那一条多跑两遍确认稳定：`uv run pytest tests/integration/test_evacuate.py -q -k two_admins`。

- [ ] **Step 9: `tests/unit` 整个目录与回归**

Run: `uv run pytest tests/unit -q`
Expected: 全部 PASS（台账测试在里面）。

Run: `uv run pytest tests/integration/test_auto_switch_plan.py tests/integration/test_auto_switch_act.py tests/integration/test_auto_switch_turns.py tests/integration/test_alerts.py -q`
Expected: 全部 PASS，不需要改任何已有断言。

- [ ] **Step 10: 静态检查**

Run: `uv run ruff check coreman tests/integration/evacuate_helpers.py tests/integration/test_evacuate.py tests/unit/test_assistant_sealed_ledger.py && uv run ruff format --check coreman tests/integration/evacuate_helpers.py tests/integration/test_evacuate.py tests/unit/test_assistant_sealed_ledger.py && uv run mypy coreman`

- [ ] **Step 11: Commit**

```bash
git add coreman/core/bots/evacuate.py coreman/core/bots/auto_switch.py coreman/core/bots/auto_switch_act.py tests/unit/test_assistant_sealed_ledger.py tests/integration/evacuate_helpers.py tests/integration/test_evacuate.py
# 标题：feat(bots): 迁出节点——给节点上每位员工挑一个别的节点上的实例并排切换作业
git commit -F <提交信息文件>
```

---

### Task 3: 切换作业的处理器认得迁出的作业

`RelaySwitchHandler` 现在认三种来源：切换卡片、管理台（`origin: "admin"`）、额度用完时平台自己排的（`origin: "auto"`）。加第四种 `origin: "evacuate"`：

- **一个一个做**：开始时问 `evacuate.ahead`；前面还有同一台节点、任务号更小、没结束的迁出作业，就 `tasks.defer` 放回队列 `QUEUE_POLL_SECONDS` 秒后再看，什么都不动（员工没有被隔离）。放不回去（刚被请求取消）的按取消收尾。从排上算起等过 `QUEUE_MAX` 的不再等，走到复查里记成跳过。
- 执行人是载荷里的管理员（`user_id`），校验按他的身份过，审计记在他头上（带上他发起迁出时的 IP）。
- 动手前用 `evacuate.recheck` 复查：员工已经不在排作业时的那个实例上，或目标已经不能用（离线、在下线、状态异常、账号额度用完）就不换，记成 `skipped`。**不看**全平台档位、员工自己的设置；原账号有没有余量不拦，只决定要不要预同步。
- 换的时候照管理台的流程：员工此刻的账号还能用就先预同步（`presync=True`），已经用完的一开始就隔离；**从不只改绑定**（`switch_relay(allow_rebind=False)`，也不为它探测节点）。
- 不发聊天回执（载荷里没有 `chat_id`，本来就不发）；结论记进 `auto_switch_events`（`trigger` 是 `manual_evacuate`，`mode` 是 `on`）；换了模型也不给会话记「额度原因，已改用〈模型〉接着处理」那一句。
- 中途出了未预期的异常、或进程没了被看护收走：与管理台的作业一样解除隔离、换掉预同步的进度，不补对话记录、不往聊天里发话。

**Files:**
- Modify: `coreman/runtime/worker/relay_switch.py`
- Modify: `coreman/core/bots/switch_relay.py`（`switch_relay(allow_rebind=)`）
- Modify: `coreman/core/bots/auto_switch_act.py`（`relay_done`）
- Modify: `coreman/runtime/scheduler/reaper.py`
- Modify: `coreman/core/i18n/messages.py`（`alert_auto_switch_cross_backend`，`zh` 与 `ja`）
- Create: `tests/integration/test_evacuate_jobs.py`

**Interfaces:**
- Consumes（任务 2）：`evacuate.ORIGIN`、`ahead`、`expired`、`recheck`、`QUEUE_POLL_SECONDS`、`QUEUE_MAX`、`QUEUE_EXPIRED`、`NO_CANDIDATE`；`auto_switch.EVACUATE_ORIGIN` / `EVACUATE_TRIGGER`；测试公共件 `crew`、`manager`、`run`、`switch_tasks`、`events`。
- Consumes（第 2b 期）：`auto_switch_act.relay_done`、`Superseded`；`tasks.defer`、`tasks.finish(..., only_active=True)`、`tasks.request_cancel`。（第 3b 期）：`relay_done(..., rebind=)`、`SwitchResult.rebind`、`_may_target`；测试公共件 `tests/integration/auto_switch_helpers.mirror_ready`。（第 4a 期）：`switch_relay(presync=)`、`release_fence(..., presync=)`、`workspace_delta.PRESYNC_PHASE`。
- Produces: `switch_relay(..., allow_rebind: bool = True)`：为 `False` 时不探测、不只改绑定；别的调用方不传，行为不变。
- Produces: 处理器对 `origin == "evacuate"` 的作业的行为如上；看护进程把 `origin` 为 `evacuate` 的中断作业当成平台的作业（不算对话轮次，换掉预同步的进度）。`relay_done` 在 `payload["auto"]["trigger"] == "manual_evacuate"` 时不调用 `sessions.mark_switch_notice`。

- [ ] **Step 1: 写失败的测试**

新建 `tests/integration/test_evacuate_jobs.py`：

```python
"""迁出节点排的切换作业：一个一个做，处理器执行前的复查、换完之后的记录与告警。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bots import evacuate, switch_relay
from coreman.core.bots.auto_switch import Candidate
from coreman.core.chat import sessions
from coreman.core.db.models import AuditLog, ChatSession, OutboxItem, RuntimeNode, Task
from coreman.runtime.worker.relay_switch import RelaySwitchHandler
from tests.integration.auto_switch_helpers import (
    account_quota,
    backend,
    other_relay,
    seat,
    set_mode,
)
from tests.integration.evacuate_helpers import crew, events, manager, run, switch_tasks
from tests.integration.worker_helpers import build_ctx


@pytest.fixture
def prepared(monkeypatch: pytest.MonkeyPatch) -> list[dict]:
    """这里只看作业的复查与记录；搬文件、搬记忆另有用例覆盖，不连节点。返回每次「准备目标目录」
    收到的参数。"""
    calls: list[dict] = []

    async def not_configured(*_args: object, **kwargs: object) -> tuple[str, bool, set]:
        calls.append(kwargs)
        return "not_configured", False, set()

    monkeypatch.setattr(switch_relay, "prepare_switch", not_configured)
    return calls


async def run_job(db_engine: AsyncEngine, session: AsyncSession, task: Task | None = None) -> Task:
    """认领并执行排着的那个切换作业（有好几个时指明哪一个），返回执行后的任务。"""
    if task is None:
        (task,) = await switch_tasks(session)
    task.status = "claimed"
    await session.commit()
    await RelaySwitchHandler().run(build_ctx(db_engine, task))
    done = await session.get(Task, task.id, populate_existing=True)
    assert done is not None
    return done


async def test_job_moves_the_employee_and_records_a_manual_evacuation(
    db_engine: AsyncEngine, db_session: AsyncSession, prepared: list[dict]
) -> None:
    bots, relay, node = await crew(db_session)
    target = await other_relay(db_session, "node-2")
    actor = await manager(db_session)
    # 档位关着、员工设成不换、原账号也没用完：都不妨碍迁出。
    bots[0].auto_switch = "off"
    await set_mode(db_session, "off")
    await run(db_engine, node, actor)

    done = await run_job(db_engine, db_session)

    assert done.status == "succeeded" and done.result["ok"] is True
    await db_session.refresh(bots[0])
    assert bots[0].relay_server_id == target.id and bots[0].workspace_state == "ready"
    # 和管理台发起的切换一样：等手上这一轮、隔离之前先预同步。
    assert len(prepared) == 1 and prepared[0]["drain"] is True and prepared[0]["presync"] is True
    (event,) = await events(db_session)
    assert (event.trigger, event.mode, event.outcome) == ("manual_evacuate", "on", "switched")
    assert (event.tier, event.kind, event.lossy) == (3, "relay", False)
    assert (event.from_relay_id, event.from_account) == (relay.id, "a@example.com")
    assert event.target_relay_id == target.id and event.error is None
    assert event.duration_ms is not None and event.detail["candidates_at_decision"] == 1
    # 不发聊天回执；审计记在发起迁出的管理员头上。
    assert await db_session.scalar(select(OutboxItem.id).limit(1)) is None
    audit = await db_session.scalar(select(AuditLog).where(AuditLog.action == "bot.switch_relay"))
    assert audit is not None and audit.actor_login == "ops" and audit.actor_id == actor.id
    assert str(audit.ip) == "192.0.2.10"


async def test_employee_whose_account_ran_out_is_fenced_at_once(
    db_engine: AsyncEngine, db_session: AsyncSession, prepared: list[dict]
) -> None:
    """员工此刻的账号已经用完：本来就干不了活，不先预同步，一开始就隔离（和额度引发的切换一样）。"""
    bots, _, node = await crew(db_session)
    target = await other_relay(db_session, "node-2")
    actor = await manager(db_session)
    await run(db_engine, node, actor)
    await account_quota(
        db_session,
        "claude",
        "a@example.com",
        exhausted_until=datetime.now(UTC) + timedelta(hours=1),
    )
    await db_session.commit()

    done = await run_job(db_engine, db_session)

    assert done.result["ok"] is True
    await db_session.refresh(bots[0])
    assert bots[0].relay_server_id == target.id
    assert len(prepared) == 1 and prepared[0]["drain"] is True
    assert prepared[0]["presync"] is False
    (event,) = await events(db_session)
    assert (event.trigger, event.outcome) == ("manual_evacuate", "switched")


async def test_evacuation_to_another_backend_alerts_but_adds_no_quota_notice(
    db_engine: AsyncEngine, db_session: AsyncSession, prepared: list[dict]
) -> None:
    from coreman.core.db.models import AlertState
    from coreman.core.observability.alerts import tick

    bots, _, node = await crew(db_session)
    target = await other_relay(db_session, "node-2", "codex")
    actor = await manager(db_session)
    await sessions.get_or_create(
        db_session,
        bot_id=bots[0].id,
        session_key="zs",
        backend="claude",
        ttl_hours=72,
        speaker_user_id=None,
    )
    await db_session.commit()
    await run(db_engine, node, actor, cross_backend=True)

    done = await run_job(db_engine, db_session)

    assert done.result["ok"] is True
    await db_session.refresh(bots[0])
    assert bots[0].relay_server_id == target.id and bots[0].model != done.result["old_model"]
    (event,) = await events(db_session)
    assert (event.outcome, event.lossy, event.tier) == ("switched", True, 5)
    # 那句「额度原因，已改用〈模型〉」不是给迁出用的。
    row = await db_session.get(ChatSession, (bots[0].id, "zs"), populate_existing=True)
    assert row is not None and row.backend == "codex" and row.switch_notice is None
    # 换了底座照样告警，和自动切换同一条。
    await tick(db_session, datetime.now(UTC))
    await db_session.commit()
    alert = await db_session.get(AlertState, "auto_switch:cross_backend", populate_existing=True)
    assert alert is not None and alert.firing


@pytest.mark.parametrize(
    "change,reason",
    [
        ("moved", "员工已不在原来的运行时上"),
        ("offline", "目标运行时已离线或正在下线"),
        ("unhealthy", "目标运行时状态异常"),
        ("exhausted", "目标账号的额度已用完"),
    ],
)
async def test_job_stands_down_when_the_employee_moved_or_the_target_became_unusable(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    prepared: list[dict],
    change: str,
    reason: str,
) -> None:
    bots, relay, node = await crew(db_session)
    there = {"claude": backend(seat("default", "b@example.com", active=True))}
    target = await other_relay(db_session, "node-2", capabilities=there)
    elsewhere = await other_relay(db_session, "node-3")
    actor = await manager(db_session)
    await run(db_engine, node, actor)
    (task,) = await switch_tasks(db_session)
    assert task.payload["target_relay_server_id"] == str(target.id)
    expected = relay.id
    if change == "moved":
        bots[0].relay_server_id = expected = elsewhere.id
    elif change == "offline":
        target_node = await db_session.get(RuntimeNode, target.runtime_node_id)
        assert target_node is not None
        target_node.heartbeat_at = datetime.now(UTC) - timedelta(hours=1)
    elif change == "unhealthy":
        target.health_status = "auth_fail"
    else:
        await account_quota(
            db_session,
            "claude",
            "b@example.com",
            exhausted_until=datetime.now(UTC) + timedelta(hours=1),
        )
    await db_session.commit()

    done = await run_job(db_engine, db_session)

    assert done.status == "succeeded" and done.result["ok"] is False
    assert done.result["message"] == reason
    await db_session.refresh(bots[0])
    assert bots[0].relay_server_id == expected and bots[0].workspace_state == "ready"
    assert prepared == []
    (event,) = await events(db_session)
    assert (event.trigger, event.outcome, event.error) == ("manual_evacuate", "skipped", reason)


async def test_job_that_fails_is_recorded_against_its_target_only(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coreman.core.db.models import AlertState
    from coreman.core.errors import ApiError
    from coreman.core.observability.alerts import tick

    bots, relay, node = await crew(db_session)
    target = await other_relay(db_session, "node-2")
    actor = await manager(db_session)

    async def refuse(*_args: object, **_kwargs: object) -> tuple[str, bool, set]:
        raise ApiError(409, 409, "目标目录属于其他员工，不能覆盖，请选择其他目录")

    monkeypatch.setattr(switch_relay, "prepare_switch", refuse)
    await run(db_engine, node, actor)

    done = await run_job(db_engine, db_session)

    assert done.status == "succeeded" and done.result["ok"] is False
    await db_session.refresh(bots[0])
    assert bots[0].relay_server_id == relay.id
    (event,) = await events(db_session)
    assert (event.trigger, event.outcome, event.kind) == ("manual_evacuate", "failed", "relay")
    assert event.target_relay_id == target.id and "目标目录属于其他员工" in (event.error or "")
    # 单个目标没换成不算「候选全都没换成」：那条告警只给自动切换的等待用。
    await tick(db_session, datetime.now(UTC))
    await db_session.commit()
    alert = await db_session.get(AlertState, "auto_switch:failed", populate_existing=True)
    assert alert is None or not alert.firing
    # 再迁一次：刚失败过的目标先不选，没有别的可去就如实说没有。
    again = await run(db_engine, node, actor, dry_run=True)
    assert [(i.status, i.reason) for i in again.items] == [("no_candidate", evacuate.NO_CANDIDATE)]


async def test_jobs_of_one_node_run_one_at_a_time(
    db_engine: AsyncEngine, db_session: AsyncSession, prepared: list[dict]
) -> None:
    bots, relay, node = await crew(db_session, 2)
    target = await other_relay(db_session, "node-2")
    actor = await manager(db_session)
    await run(db_engine, node, actor)
    first, second = await switch_tasks(db_session)
    before = datetime.now(UTC)

    # 后面的先被认领：前面的还没结束，它放回队列过一会儿再看，什么都没动。
    waiting = await run_job(db_engine, db_session, second)

    assert waiting.status == "queued" and waiting.result is None
    assert waiting.run_after >= before + timedelta(seconds=evacuate.QUEUE_POLL_SECONDS - 5)
    assert prepared == [] and await events(db_session) == []
    for bot in bots:
        await db_session.refresh(bot)
        assert bot.relay_server_id == relay.id and bot.workspace_state == "ready"
    # 前面的做完，轮到它。
    assert (await run_job(db_engine, db_session, first)).result["ok"] is True
    assert (await run_job(db_engine, db_session, second)).result["ok"] is True
    for bot in bots:
        await db_session.refresh(bot)
        assert bot.relay_server_id == target.id
    assert [e.outcome for e in await events(db_session)] == ["switched", "switched"]


async def test_job_asked_to_cancel_while_waiting_its_turn_ends_cancelled(
    db_engine: AsyncEngine, db_session: AsyncSession, prepared: list[dict]
) -> None:
    from coreman.core.bus import tasks

    bots, relay, node = await crew(db_session, 2)
    await other_relay(db_session, "node-2")
    actor = await manager(db_session)
    await run(db_engine, node, actor)
    _, second = await switch_tasks(db_session)
    second.status = "claimed"
    await db_session.commit()
    assert await tasks.request_cancel(db_session, second.id, "已取消")
    await db_session.commit()

    await RelaySwitchHandler().run(build_ctx(db_engine, second))

    done = await db_session.get(Task, second.id, populate_existing=True)
    assert done is not None and done.status == "cancelled"
    assert prepared == [] and await events(db_session) == []


async def test_job_that_waited_too_long_for_its_turn_stands_down(
    db_engine: AsyncEngine, db_session: AsyncSession, prepared: list[dict]
) -> None:
    bots, relay, node = await crew(db_session, 2)
    await other_relay(db_session, "node-2")
    actor = await manager(db_session)
    # 七小时前排的：前面的作业到现在还没结束。
    long_ago = datetime.now(UTC) - evacuate.QUEUE_MAX - timedelta(hours=1)
    await run(db_engine, node, actor, now=long_ago)
    _, second = await switch_tasks(db_session)

    done = await run_job(db_engine, db_session, second)

    assert done.status == "succeeded" and done.result["ok"] is False
    assert done.result["message"] == evacuate.QUEUE_EXPIRED
    assert prepared == []
    await db_session.refresh(bots[1])
    assert bots[1].relay_server_id == relay.id and bots[1].workspace_state == "ready"
    (event,) = await events(db_session)
    assert (event.bot_id, event.outcome, event.error) == (
        bots[1].id,
        "skipped",
        evacuate.QUEUE_EXPIRED,
    )


@pytest.mark.parametrize("origin", ["evacuate", "admin"])
async def test_an_evacuation_never_only_rebinds(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    prepared: list[dict],
    origin: str,
) -> None:
    from tests.integration.auto_switch_helpers import mirror_ready

    bots, relay, node = await crew(db_session)
    target = await other_relay(db_session, "node-2")
    actor = await manager(db_session)
    # 两台节点看得到同一份目录、会话状态镜像开着：管理台的切换在这里只改绑定。
    probe = await mirror_ready(db_session, monkeypatch, relay, target)
    await run(db_engine, node, actor)
    (task,) = await switch_tasks(db_session)
    assert Candidate.from_json(task.payload["auto"]["candidate"]).rebind is True
    if origin == "admin":
        task.payload = {**task.payload, "origin": "admin"}

    done = await run_job(db_engine, db_session, task)

    assert done.result["ok"] is True
    await db_session.refresh(bots[0])
    assert bots[0].relay_server_id == target.id
    if origin == "admin":
        assert done.result.get("rebind") is True and prepared == []
        return
    # 迁出照原来的流程换（隔离、等手上这一轮、搬会话）：换完原节点上不留这位员工的东西。
    # 也不为只改绑定去探测节点。
    assert "rebind" not in done.result and len(prepared) == 1
    assert probe.calls == []
    (event,) = await events(db_session)
    assert event.outcome == "switched" and "rebind" not in event.detail


async def test_lost_evacuation_job_releases_the_fence_without_telling_anyone(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    from coreman.core.bots import workspace_delta
    from coreman.core.bus import instances, tasks
    from coreman.core.db.models import ChatLog
    from coreman.core.db.session import make_session_factory
    from coreman.runtime.scheduler import reaper

    bots, relay, node = await crew(db_session)
    await other_relay(db_session, "node-2")
    actor = await manager(db_session)
    await run(db_engine, node, actor)
    (task,) = await switch_tasks(db_session)
    inst = await instances.register(
        db_session, instance_id="w1", service="worker", version="dev", capacity=1
    )
    assert await tasks.claim(db_session, lane="normal", instance_id=inst.id)
    # 作业做到预同步时进程没了。
    bots[0].workspace_phase = workspace_delta.PRESYNC_PHASE
    bots[0].workspace_deadline = datetime.now(UTC) + timedelta(minutes=20)
    now = datetime.now(UTC)
    task.heartbeat_at = now - timedelta(seconds=61)
    await db_session.commit()

    assert (
        await reaper.reap_lost_tasks(
            db_session, now, chat_logs_factory=make_session_factory(db_engine)
        )
        == 1
    )
    await db_session.commit()

    done = await db_session.get(Task, task.id, populate_existing=True)
    assert done is not None and done.status == "failed" and done.error_code == "worker_lost"
    # 预同步是这个作业做的：换掉那句进度；不补对话记录，也不往任何会话里发「进程没了」。
    await db_session.refresh(bots[0])
    assert bots[0].workspace_phase == "切换中断，原绑定已保留"
    assert bots[0].workspace_deadline is None and bots[0].relay_server_id == relay.id
    assert (await db_session.execute(select(ChatLog))).scalars().all() == []
    assert await db_session.scalar(select(OutboxItem.id).limit(1)) is None


async def test_unexpected_error_in_an_evacuation_job_is_recorded_and_clears_the_presync(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coreman.core.bots import workspace_delta

    bots, relay, node = await crew(db_session)
    await other_relay(db_session, "node-2")
    actor = await manager(db_session)

    async def broken(session, bot, *_args: object, **_kwargs: object):  # type: ignore[no-untyped-def]
        bot.workspace_phase = workspace_delta.PRESYNC_PHASE
        bot.workspace_deadline = datetime.now(UTC) + timedelta(minutes=20)
        await session.commit()
        raise RuntimeError("synthetic")

    monkeypatch.setattr(switch_relay, "prepare_switch", broken)
    await run(db_engine, node, actor)
    (task,) = await switch_tasks(db_session)
    task.status = "claimed"
    await db_session.commit()

    with pytest.raises(RuntimeError):
        await RelaySwitchHandler().run(build_ctx(db_engine, task))

    await db_session.refresh(bots[0])
    assert bots[0].relay_server_id == relay.id
    assert bots[0].workspace_phase == "切换中断，原绑定已保留"
    (event,) = await events(db_session)
    assert (event.trigger, event.outcome) == ("manual_evacuate", "failed")
    assert event.error == "切换中断：RuntimeError"
```

`prepared` 夹具把 `switch_relay.prepare_switch` 换成「未配置」的桩：这里只看作业的排队、复查、记录，搬文件与会话另有用例覆盖，不连节点。`test_an_evacuation_never_only_rebinds` 的 `admin` 参数是对照：同样的条件下管理台的作业照旧只改绑定。

- [ ] **Step 2: 跑测试确认失败**

Run: `uv run pytest tests/integration/test_evacuate_jobs.py -q`
Expected: 14 条 FAIL、1 条 PASS（`test_an_evacuation_never_only_rebinds[admin]`，是对照）。处理器现在把迁出的作业当成切换卡片排的作业直接换：没有记录（`ValueError: not enough values to unpack (expected 1, got 0)`）；该停手的四种情况、等太久的照换不误（`done.result["ok"] is False` 不成立）；排在后面的不等（`'succeeded' == 'queued'` 不成立）；被请求取消的照换；没有预同步（`prepared[0]["presync"] is True` 不成立）；共享盘上只改绑定了（结果里带 `rebind`）；中途出错、进程没了时预同步的进度没换掉（`'预同步文件（员工照常工作）' == '切换中断，原绑定已保留'` 不成立）。

- [ ] **Step 3: `switch_relay(allow_rebind=)`**

在 `coreman/core/bots/switch_relay.py` 里，把

```python
    cancelled: asyncio.Event | None = None,
    automatic: bool = False,
    presync: bool = False,
) -> SwitchResult:
    """把机器人换到 `target` 上（可同时指定模型），成功返回换前换后的快照。

```

改成：

```python
    cancelled: asyncio.Event | None = None,
    automatic: bool = False,
    presync: bool = False,
    allow_rebind: bool = True,
) -> SwitchResult:
    """把机器人换到 `target` 上（可同时指定模型），成功返回换前换后的快照。

```

在 `coreman/core/bots/switch_relay.py` 里，把

```python

    目标看得到同一份工作目录、会话状态又镜像在目录里时只改绑定（见 core/bots/rebind.py）：
    不隔离、不等手上这一轮、不调 `prepare_switch`。条件在取锁之前确认一次（要探测节点），锁住
    员工之后再看一遍；任何一条不成立就照下面原来的流程换。
    """
    ready = None
    if await _may_target(
        session, bot=bot, target=target, actor=actor, member_ids=member_ids, unattended=automatic
    ):
        # 没有权限的人、去不了的目标，下面的校验会拒绝：不为它去连节点。
```

改成：

```python

    目标看得到同一份工作目录、会话状态又镜像在目录里时只改绑定（见 core/bots/rebind.py）：
    不隔离、不等手上这一轮、不调 `prepare_switch`。条件在取锁之前确认一次（要探测节点），锁住
    员工之后再看一遍；任何一条不成立就照下面原来的流程换。`allow_rebind=False`（迁出节点的作业）
    时不走这条路，也不为它去连节点：只改绑定会把手上的轮次、后台任务和没接过来的会话留在原节点
    上，迁出要的是换完之后原节点上不再有这位员工的东西。
    """
    ready = None
    if allow_rebind and await _may_target(
        session, bot=bot, target=target, actor=actor, member_ids=member_ids, unattended=automatic
    ):
        # 没有权限的人、去不了的目标，下面的校验会拒绝：不为它去连节点。
```

- [ ] **Step 4: 处理器**

六处：模块文档串；导入；开始时的排队；复查；`switch_relay` 的参数（`ip`、`presync`、`allow_rebind`）；三个出口里 `if auto:` 改成 `if auto or evacuating:`，未预期异常时的 `release_fence(..., presync=admin or evacuating)`。上下文里 `rebind=result.rebind,` 来自第 3b 期，`presync=admin` 来自第 4a 期：

在 `coreman/runtime/worker/relay_switch.py` 里，把

```python
"""relay_switch 任务处理器：切换运行时的后台作业。

三个来源：限流切换卡片（card_actions._ratelimit 只负责在 5 秒内把卡收掉，结论回到聊天）、
管理台的切换（载荷 origin=admin，管理台轮询任务状态，结论记在任务 result 里），以及额度用完时
平台自己排的切换（载荷 origin=auto，不往聊天里发回执，结论记进自动切换记录）。都不要求
员工空闲：先隔离，等手上这一轮结束再迁移。作业中途没了由 reaper 解除隔离（绑定不变）。

任务终态一律 succeeded：切换被规则挡下（权限没了、目标实例被下线）是业务结论，不是可重试
的故障——重试一百次结论也一样，只会把同一句失败回执刷进聊天。结论以回执的形式告诉用户。
```

改成：

```python
"""relay_switch 任务处理器：切换运行时的后台作业。

四个来源：限流切换卡片（card_actions._ratelimit 只负责在 5 秒内把卡收掉，结论回到聊天）、
管理台的切换（载荷 origin=admin，管理台轮询任务状态，结论记在任务 result 里）、额度用完时
平台自己排的切换（载荷 origin=auto，不往聊天里发回执，结论记进自动切换记录），以及管理员
迁出节点时排的（载荷 origin=evacuate，同一台节点的一个一个做，结论同样记进自动切换记录）。
都不要求员工空闲：先隔离，等手上这一轮结束再迁移。作业中途没了由 reaper 解除隔离（绑定不变）。

任务终态一律 succeeded：切换被规则挡下（权限没了、目标实例被下线）是业务结论，不是可重试
的故障——重试一百次结论也一样，只会把同一句失败回执刷进聊天。结论以回执的形式告诉用户。
```

在 `coreman/runtime/worker/relay_switch.py` 里，把

```python
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.bots import auto_switch_act
from coreman.core.bots.switch_relay import SwitchError, switch_relay
from coreman.core.bots.workspace_transfer import release_fence
from coreman.core.bus import outbox, tasks
```

改成：

```python
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.bots import auto_switch_act, evacuate
from coreman.core.bots.switch_relay import SwitchError, switch_relay
from coreman.core.bots.workspace_transfer import release_fence
from coreman.core.bus import outbox, tasks
```

在 `coreman/runtime/worker/relay_switch.py` 里，把

```python
            )
            admin = p.get("origin") == "admin"
            auto = p.get("origin") == "auto"
            outcome: dict[str, Any]
            try:
                if user is None:
                    # 认不出人就当没权限：切换是写操作，宁可让用户去管理台。
```

改成：

```python
            )
            admin = p.get("origin") == "admin"
            auto = p.get("origin") == "auto"
            # 管理员迁出节点时排的（见 core/bots/evacuate.py）：按那位管理员的身份换，不发回执，
            # 结论和自动切换的一样记进自动切换记录。
            evacuating = p.get("origin") == evacuate.ORIGIN
            if (
                evacuating
                and not evacuate.expired(p, datetime.now(UTC))
                and await evacuate.ahead(session, ctx.task.id, p)
            ):
                # 同一台节点迁出的作业一个一个做：前面的还没结束，放回队列过一会儿再看。这期间
                # 员工没有被隔离，照常工作。放不回去的是刚被请求取消的，按取消收尾。
                if not await tasks.defer(session, ctx.task.id, seconds=evacuate.QUEUE_POLL_SECONDS):
                    await tasks.finish(
                        session,
                        ctx.task.id,
                        status="cancelled",
                        error_code=ctx.cancel_reason or "cancelled",
                        only_active=True,
                    )
                await session.commit()
                return
            outcome: dict[str, Any]
            # 迁出的员工此刻的账号还能用（`evacuate.recheck` 的结论）：先预同步。
            working = False
            try:
                if user is None:
                    # 认不出人就当没权限：切换是写操作，宁可让用户去管理台。
```

在 `coreman/runtime/worker/relay_switch.py` 里，把

```python
                    await auto_switch_act.recheck(
                        session, ctx.settings_store, bot, p, datetime.now(UTC)
                    )
                # 不要求员工空闲：隔离后等已在跑的这一轮结束（用户定：默认等它跑完）。
                result = await switch_relay(
                    session,
```

改成：

```python
                    await auto_switch_act.recheck(
                        session, ctx.settings_store, bot, p, datetime.now(UTC)
                    )
                elif evacuating:
                    working = await evacuate.recheck(
                        session, bot, p, datetime.now(UTC), task_id=ctx.task.id
                    )
                # 不要求员工空闲：隔离后等已在跑的这一轮结束（用户定：默认等它跑完）。
                result = await switch_relay(
                    session,
```

在 `coreman/runtime/worker/relay_switch.py` 里，把

```python
                    model=p.get("model") if admin else None,
                    actor=user,
                    member_ids=member_ids,
                    ip=p.get("ip") if admin else None,
                    cipher=ctx.cipher,
                    workspace_mode=p.get("workspace_mode") or "copy",
                    target_directory=p.get("target_directory") if admin else None,
```

改成：

```python
                    model=p.get("model") if admin else None,
                    actor=user,
                    member_ids=member_ids,
                    ip=p.get("ip") if admin or evacuating else None,
                    cipher=ctx.cipher,
                    workspace_mode=p.get("workspace_mode") or "copy",
                    target_directory=p.get("target_directory") if admin else None,
```

在 `coreman/runtime/worker/relay_switch.py` 里，把

```python
                    drain=True,
                    cancelled=ctx.cancel_event,
                    automatic=auto,
                    # 管理台发起的切换：员工还在正常干活，隔离之前先同步一遍文件。额度引发的
                    # （限流卡片、自动切换）不做：那时员工已经干不了活，一开始就隔离。
                    presync=admin,
                )
            except SwitchError as exc:
                outcome = {
```

改成：

```python
                    drain=True,
                    cancelled=ctx.cancel_event,
                    automatic=auto,
                    # 管理台发起的切换、迁出时账号还能用的员工：员工还在正常干活，隔离之前先同步
                    # 一遍文件。额度引发的（限流卡片、自动切换）不做：那时员工已经干不了活，一开始
                    # 就隔离。
                    presync=admin or working,
                    # 迁出是为了让原节点可以停：不走只改绑定那条把轮次和会话留在原节点上的路。
                    allow_rebind=not evacuating,
                )
            except SwitchError as exc:
                outcome = {
```

在 `coreman/runtime/worker/relay_switch.py` 里，把

```python
                    detail=detail,
                )
                ctx.log.info("relay_switch_failed", status=exc.status)
                if auto:
                    await auto_switch_act.relay_done(
                        session,
                        bot,
```

改成：

```python
                    detail=detail,
                )
                ctx.log.info("relay_switch_failed", status=exc.status)
                if auto or evacuating:
                    await auto_switch_act.relay_done(
                        session,
                        bot,
```

在 `coreman/runtime/worker/relay_switch.py` 里，把

```python
            except Exception as exc:
                # 中途未预期的异常：绑定没改，解除迁移隔离，员工继续在原运行时上工作。
                await session.rollback()
                # 只有管理台发起的后台切换会做预同步：别的作业不碰它的进度。
                # 回滚之后 bot 的属性都过期了（异步会话里再读会出错）：用作业里的员工编号。
                await release_fence(
                    session, ctx.task.bot_id, "切换中断，原绑定已保留，请重试", presync=admin
                )
                if auto:
                    await auto_switch_act.relay_done(
                        session,
                        bot,
```

改成：

```python
            except Exception as exc:
                # 中途未预期的异常：绑定没改，解除迁移隔离，员工继续在原运行时上工作。
                await session.rollback()
                # 只有管理台发起的后台切换和迁出节点的作业会做预同步：别的作业不碰它的进度。
                # 回滚之后 bot 的属性都过期了（异步会话里再读会出错）：用作业里的员工编号。
                await release_fence(
                    session,
                    ctx.task.bot_id,
                    "切换中断，原绑定已保留，请重试",
                    presync=admin or evacuating,
                )
                if auto or evacuating:
                    await auto_switch_act.relay_done(
                        session,
                        bot,
```

在 `coreman/runtime/worker/relay_switch.py` 里，把

```python
                ctx.log.info(
                    "relay_switch_done", new_relay=str(result.new_relay_id), model=result.new_model
                )
                if auto:
                    # 不发回执：模型没变时使用者无感；模型变了的，各会话下一条回复末尾说一句。
                    await auto_switch_act.relay_done(
                        session,
                        bot,
```

改成：

```python
                ctx.log.info(
                    "relay_switch_done", new_relay=str(result.new_relay_id), model=result.new_model
                )
                if auto or evacuating:
                    # 不发回执：模型没变时使用者无感；模型变了的，各会话下一条回复末尾说一句
                    # （迁出节点的不说，见 relay_done）。
                    await auto_switch_act.relay_done(
                        session,
                        bot,
```

几处说明：

- 排队那一段在 `try` 之外、任何改动之前：被放回队列的作业什么都没做，`return` 时只提交了 `defer`。
- `working` 只在迁出的作业里由 `recheck` 给出；别的来源的 `presync` 仍是 `admin`，与今天相同。
- 未预期异常时的 `release_fence` 对迁出的作业也传 `presync=True`：同一位员工同一时刻只有一个切换作业，这一步只会换掉它自己的预同步进度（没做预同步时什么都不动）。

- [ ] **Step 5: 迁出换了模型不记那句话**

`coreman/core/bots/auto_switch_act.py` 的 `relay_done`（第 3b 期的 `_try_rebind` 里也有一处 `mark_switch_notice`，条件写法不同，不要动那一处）：

在 `coreman/core/bots/auto_switch_act.py` 里，把

```python
                    **({"rebind": True} if rebind else {}),
                },
            )
            if error is None and new_model and new_model != old_model:
                await sessions.mark_switch_notice(session, bot.id, new_model)
    except Exception:  # noqa: BLE001 记录出错不能让已经做完的切换回滚
        log.warning("auto_switch_result_not_recorded", bot_id=str(bot.id), exc_info=True)
```

改成：

```python
                    **({"rebind": True} if rebind else {}),
                },
            )
            # 迁出节点换了模型的不记这句：那句话说的是「额度原因」，迁出不是。
            if (
                error is None
                and new_model
                and new_model != old_model
                and info.get("trigger") != auto_switch.EVACUATE_TRIGGER
            ):
                await sessions.mark_switch_notice(session, bot.id, new_model)
    except Exception:  # noqa: BLE001 记录出错不能让已经做完的切换回滚
        log.warning("auto_switch_result_not_recorded", bot_id=str(bot.id), exc_info=True)
```

- [ ] **Step 6: 看护进程**

`coreman/runtime/scheduler/reaper.py`（导入；「不是对话轮次」的来源加上 `evacuate`；换掉预同步进度的来源加上 `evacuate`）：

在 `coreman/runtime/scheduler/reaper.py` 里，把

```python
from coreman.core.api_tasks.service import SILENT_KEY as API_SILENT_KEY
from coreman.core.assistants import access_log, platform_turns, sealed
from coreman.core.assistants.kinds import BOT_HELP_KIND, SILENT_KINDS
from coreman.core.bots.workspace_transfer import release_fence
from coreman.core.bus import leases, outbox, streams, tasks
from coreman.core.bus.notify import notify
```

改成：

```python
from coreman.core.api_tasks.service import SILENT_KEY as API_SILENT_KEY
from coreman.core.assistants import access_log, platform_turns, sealed
from coreman.core.assistants.kinds import BOT_HELP_KIND, SILENT_KINDS
from coreman.core.bots.auto_switch import EVACUATE_ORIGIN
from coreman.core.bots.workspace_transfer import release_fence
from coreman.core.bus import leases, outbox, streams, tasks
from coreman.core.bus.notify import notify
```

在 `coreman/runtime/scheduler/reaper.py` 里，把

```python
            "systems_batch_run",
        } and not (
            task.kind == "relay_switch"
            # 平台自己排的切换同样不是对话轮次：不补对话记录，也不往聊天里发「进程没了」。
            and (task.payload or {}).get("origin") in ("admin", "auto")
        )
        entry = _lost_entry(task, stream, bot, now) if turn else None
        task_id = task.id
```

改成：

```python
            "systems_batch_run",
        } and not (
            task.kind == "relay_switch"
            # 平台自己排的切换、迁出节点排的同样不是对话轮次：不补对话记录，也不往聊天里发
            # 「进程没了」。
            and (task.payload or {}).get("origin") in ("admin", "auto", EVACUATE_ORIGIN)
        )
        entry = _lost_entry(task, stream, bot, now) if turn else None
        task_id = task.id
```

在 `coreman/runtime/scheduler/reaper.py` 里，把

```python
                session,
                task.bot_id,
                "切换中断，原绑定已保留，请重试",
                # 断掉的是会做预同步的作业（管理台发起的）才换掉预同步的进度。
                presync=(task.payload or {}).get("origin") == "admin",
            )
        if task.kind == "choice_submit":
            try:
```

改成：

```python
                session,
                task.bot_id,
                "切换中断，原绑定已保留，请重试",
                # 断掉的是会做预同步的作业（管理台发起的、迁出节点的）才换掉预同步的进度。
                presync=(task.payload or {}).get("origin") in ("admin", EVACUATE_ORIGIN),
            )
        if task.kind == "choice_submit":
            try:
```

- [ ] **Step 7: 告警文案两种来源都说得通**

`coreman/core/i18n/messages.py`（`zh` 与 `ja` 两张表里各一处）：

在 `coreman/core/i18n/messages.py` 里，把

```python
        "alert_relay": "运行时健康异常，请查看运行时健康报告。",
        "alert_gateway": "机器人连接异常或凭证被拒绝，请检查租约和平台配置。",
        "alert_auto_switch_cross_backend": (
            "运行时额度用完，有 AI 员工被自动换到了另一种 AI（模型变了）。"
            "用 coreman bots auto-switch-log 查看是哪几位。"
        ),
        "alert_auto_switch_no_capacity": (
            "各运行时的额度都用完了，有消息在排队等额度恢复。请检查席位与账号的额度。"
```

改成：

```python
        "alert_relay": "运行时健康异常，请查看运行时健康报告。",
        "alert_gateway": "机器人连接异常或凭证被拒绝，请检查租约和平台配置。",
        "alert_auto_switch_cross_backend": (
            "有 AI 员工被换到了另一种 AI（模型变了）：运行时额度用完时平台自动换的，"
            "或管理员迁出节点时换的。用 coreman bots auto-switch-log 查看是哪几位。"
        ),
        "alert_auto_switch_no_capacity": (
            "各运行时的额度都用完了，有消息在排队等额度恢复。请检查席位与账号的额度。"
```

在 `coreman/core/i18n/messages.py` 里，把

```python
            "リースとプラットフォーム設定を確認してください。"
        ),
        "alert_auto_switch_cross_backend": (
            "ランタイムの利用枠が尽きたため、AI 社員が別の AI に自動で切り替えられました"
            "（モデルが変わっています）。coreman bots auto-switch-log で確認してください。"
        ),
        "alert_auto_switch_no_capacity": (
            "すべてのランタイムの利用枠を使い切り、回復待ちのメッセージがあります。"
```

改成：

```python
            "リースとプラットフォーム設定を確認してください。"
        ),
        "alert_auto_switch_cross_backend": (
            "AI 社員が別の AI に切り替えられました（モデルが変わっています）。ランタイムの利用枠が"
            "尽きたときの自動切り替え、または管理者によるノードからの退避によるものです。"
            "coreman bots auto-switch-log で確認してください。"
        ),
        "alert_auto_switch_no_capacity": (
            "すべてのランタイムの利用枠を使い切り、回復待ちのメッセージがあります。"
```

- [ ] **Step 8: 跑测试确认通过**

Run: `uv run pytest tests/integration/test_evacuate_jobs.py tests/integration/test_evacuate.py -q`
Expected: 全部 PASS。

- [ ] **Step 9: 回归**

Run: `uv run pytest tests/integration/test_switch_jobs.py tests/integration/test_rate_limit_switch.py tests/integration/test_auto_switch_act.py tests/integration/test_rebind.py tests/integration/test_rebind_turns.py tests/integration/test_scheduler_reaper.py tests/integration/test_alerts.py tests/unit/test_messages.py -q`
Expected: 全部 PASS，不需要改任何已有断言。

- [ ] **Step 10: 静态检查**

Run: `uv run ruff check coreman tests/integration/test_evacuate_jobs.py && uv run ruff format --check coreman tests/integration/test_evacuate_jobs.py && uv run mypy coreman`

- [ ] **Step 11: Commit**

```bash
git add coreman/runtime/worker/relay_switch.py coreman/core/bots/switch_relay.py coreman/core/bots/auto_switch_act.py coreman/runtime/scheduler/reaper.py coreman/core/i18n/messages.py tests/integration/test_evacuate_jobs.py
# 标题：feat(runtime): 切换作业认得迁出节点排的作业：同一台节点一个一个做，动手前复查，不只改绑定
git commit -F <提交信息文件>
```

---

### Task 4: 迁出的入口——接口与命令行

`POST /api/admin/runtime-nodes/{node_id}/evacuate`，与席位管理同一组角色（AI 委员会、平台管理员）。`dry_run=true` 只返回每位员工会换到哪；不带就真的排作业，并记一条审计 `runtime.evacuate`。命令行 `coreman runtimes evacuate` 是它的封装（`tests/unit/test_cli_coverage.py` 要求接口路径的字面段 `evacuate` 和请求体的字段 `provider`、`cross_backend` 都在命令行源码里出现）。

**Files:**
- Create: `coreman/api/routers/runtime_evacuate.py`
- Modify: `coreman/api/main.py`（登记路由器）
- Modify: `coreman/admin_cli/runtimes.py`
- Create: `tests/api/test_runtime_evacuate.py`
- Test: `tests/api/test_admin_cli_runtimes.py`（追加）

**Interfaces:**
- Consumes（任务 2）：`evacuate.evacuate(factory, *, node_id, provider, actor_id, dry_run, cross_backend, ip, now) -> Report`、`Report.items` / `counts()` / `cross_only()` / `assistants` / `sessions_left` / `background_left`、`Item.as_json()`。已有的 `runtime_nodes.transport.online`、`client_ip`、`record_audit`、`relay.models.Backend`；命令行的 `find_node`、`node_arg`、`add_yes`、`require_yes`、`PROVIDERS`、`NODES`。
- Produces: `POST /api/admin/runtime-nodes/{node_id}/evacuate`，查询参数 `dry_run`（默认 `false`），请求体可省略或 `{"provider": "claude"|"codex"|"opencode"|"antigravity"|null, "cross_backend": bool}`（默认 `false`）。返回 `data`：`{"node": {"id", "name"}, "provider", "dry_run", "cross_backend", "items": [Item.as_json()…], "counts": {状态: 个数}, "cross_only": 个数, "assistants": 个数, "left_behind": {"sessions": 个数, "background_runs": 个数}}`。节点不存在 404；节点已停用或不在线 409；角色不对 403；`provider` 不认识 422。
- Produces: 命令 `coreman runtimes evacuate <节点> [--provider AI] [--cross-backend] [--dry-run] [--yes] [--json]`（不带 `--dry-run` 时要 `--yes`）。

- [ ] **Step 1: 写失败的测试（接口）**

新建 `tests/api/test_runtime_evacuate.py`：

```python
"""迁出节点的接口：角色、预览与执行、返回的形状、审计。"""

from __future__ import annotations

import uuid

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import AuditLog, User
from tests.api.conftest import login_as
from tests.integration.auto_switch_helpers import other_relay
from tests.integration.evacuate_helpers import crew, events, switch_tasks

BASE = "/api/admin/runtime-nodes"


async def test_only_managers_can_evacuate_and_unknown_nodes_are_404(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    _, _, node = await crew(db_session)
    url = f"{BASE}/{node.id}/evacuate"
    for role in ("member", "team_lead"):
        await login_as(client, db_session, role=role)
        assert (await client.post(url, params={"dry_run": "true"})).status_code == 403
        assert (await client.post(url)).status_code == 403
    await login_as(client, db_session, role="ai_committee")
    assert (await client.post(url, params={"dry_run": "true"})).status_code == 200
    missing = f"{BASE}/{uuid.uuid4()}/evacuate"
    assert (await client.post(missing, params={"dry_run": "true"})).status_code == 404
    assert (await client.post(url, json={"provider": "nope"})).status_code == 422
    assert await switch_tasks(db_session) == []


async def test_preview_then_execute(client: httpx.AsyncClient, db_session: AsyncSession) -> None:
    from tests.integration.assistant_helpers import into_assistant

    bots, relay, node = await crew(db_session, 3)
    target = await other_relay(db_session, "node-2")
    await db_session.commit()
    admin = await login_as(client, db_session, role="platform_admin", login_name="ops")
    url = f"{BASE}/{node.id}/evacuate"

    r = await client.post(url, params={"dry_run": "true"})
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert data["node"] == {"id": str(node.id), "name": "node-1"}
    assert data["dry_run"] is True and data["provider"] is None
    assert data["cross_backend"] is False
    assert data["counts"] == {"planned": 3} and data["assistants"] == 0
    assert data["left_behind"] == {"sessions": 0, "background_runs": 0}
    assert data["items"][0] == {
        "bot_id": str(bots[0].id),
        "bot_key": "sales_bot",
        "bot_name": "演示00",
        "from_runtime": "node-1 / claude",
        "status": "planned",
        "reason": None,
        "target": {
            "relay_id": str(target.id),
            "runtime": "node-2 / claude",
            "provider": "claude",
            "account": "",
            "tier": 3,
            "lossy": False,
            "capacity": "ok",
        },
        "task_id": None,
    }
    # 预览不写任何东西，也不记审计。
    assert await switch_tasks(db_session) == []
    assert await db_session.scalar(select(AuditLog.id).limit(1)) is None

    # 其中一位改成个人助理：执行时不迁它，只报个数。
    owner = await db_session.get(User, bots[2].created_by)
    bots[2].platform = "feishu"
    await into_assistant(db_session, bots[2], owner)
    r = await client.post(url, json={"provider": "claude"})
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert data["dry_run"] is False and data["provider"] == "claude"
    assert data["counts"] == {"queued": 2} and data["assistants"] == 1
    queued = await switch_tasks(db_session)
    assert [item["task_id"] for item in data["items"]] == [t.id for t in queued]
    assert {t.payload["user_id"] for t in queued} == {str(admin.id)}
    assert {t.payload["origin"] for t in queued} == {"evacuate"}
    audit = await db_session.scalar(select(AuditLog).where(AuditLog.action == "runtime.evacuate"))
    assert audit is not None and audit.actor_login == "ops"
    assert audit.target_id == str(node.id) and audit.diff["queued"] == [None, 2]
    assert audit.diff["cross_backend"] == [None, False]
    assert await events(db_session) == []

    # 再点一次：都已经在切换中，不再排，也不再记审计。
    r = await client.post(url)
    assert r.json()["data"]["counts"] == {"skipped": 2}
    assert len(await switch_tasks(db_session)) == 2
    rows = await db_session.scalars(select(AuditLog).where(AuditLog.action == "runtime.evacuate"))
    assert len(list(rows)) == 1


async def test_offline_or_disabled_node_is_refused_and_a_draining_one_is_not(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    _, _, node = await crew(db_session)
    await other_relay(db_session, "node-2")
    await db_session.commit()
    await login_as(client, db_session, role="platform_admin")
    url = f"{BASE}/{node.id}/evacuate"
    # 排空中的节点照常可以迁：维护之前正是先排空再迁出。
    node.draining = True
    await db_session.commit()
    r = await client.post(url, params={"dry_run": "true"})
    assert r.status_code == 200 and r.json()["data"]["counts"] == {"planned": 1}
    for change in ({"is_active": False}, {"heartbeat_at": None}):
        for name, value in change.items():
            setattr(node, name, value)
        await db_session.commit()
        for params in ({"dry_run": "true"}, {}):
            r = await client.post(url, params=params)
            assert r.status_code == 409 and "不在线" in r.json()["message"], r.text
        node.is_active = True
    assert await switch_tasks(db_session) == []


async def test_another_backend_is_only_used_when_asked_for(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    _, _, node = await crew(db_session)
    await other_relay(db_session, "node-2", "codex")
    await db_session.commit()
    await login_as(client, db_session, role="platform_admin")
    url = f"{BASE}/{node.id}/evacuate"

    r = await client.post(url, params={"dry_run": "true"})
    (item,) = r.json()["data"]["items"]
    assert item["status"] == "no_candidate" and "另一种 AI" in item["reason"]
    assert r.json()["data"]["cross_only"] == 1

    r = await client.post(url, params={"dry_run": "true"}, json={"cross_backend": True})
    data = r.json()["data"]
    assert data["cross_backend"] is True and data["counts"] == {"planned": 1}
    assert data["cross_only"] == 0
    assert data["items"][0]["target"]["lossy"] is True
    assert data["items"][0]["target"]["runtime"] == "node-2 / codex"
```

- [ ] **Step 2: 写失败的测试（命令行）**

`cli`、`add_user` 是这个文件里已有的：

追加到 `tests/api/test_admin_cli_runtimes.py` 末尾：

```python


async def test_evacuate_previews_and_then_queues_one_job_per_employee(cli, db_session):  # noqa: F811
    from tests.integration.auto_switch_helpers import other_relay
    from tests.integration.evacuate_helpers import crew, switch_tasks

    await crew(db_session, 2)
    await other_relay(db_session, "node-2")
    await db_session.commit()
    await add_user(db_session, "bob")
    await add_user(db_session, "ops", "platform_admin")

    code, _, err = await cli("runtimes", "evacuate", "node-1", "--dry-run", "--as", "bob")
    assert code == 1 and err.strip()
    code, out, err = await cli("runtimes", "evacuate", "node-1", "--dry-run", "--as", "ops")
    assert code == 0, err
    lines = out.strip().splitlines()
    assert "演示00" in lines[1] and "node-1 / claude" in lines[1] and "会换到" in lines[1]
    assert "第 3 层 node-2 / claude" in lines[1]
    assert "合计：会换到 2" in out and "这是预览" in out
    assert await switch_tasks(db_session) == []

    # 不带 --dry-run 要 --yes。
    code, _, err = await cli("runtimes", "evacuate", "node-1", "--as", "ops")
    assert code == 1 and "--yes" in err
    assert await switch_tasks(db_session) == []
    code, out, err = await cli(
        "runtimes", "evacuate", "node-1", "--provider", "codex", "--yes", "--as", "ops"
    )
    assert code == 0 and "没有要迁的 AI 员工" in out, err
    code, out, err = await cli("runtimes", "evacuate", "node-1", "--yes", "--json", "--as", "ops")
    assert code == 0, err
    data = json.loads(out)
    assert data["counts"] == {"queued": 2} and data["dry_run"] is False
    queued = await switch_tasks(db_session)
    assert [item["task_id"] for item in data["items"]] == [t.id for t in queued]
    code, out, err = await cli("runtimes", "evacuate", "node-1", "--yes", "--as", "ops")
    assert code == 0 and "合计：跳过 2" in out and "已有切换" in out, err


async def test_evacuate_to_another_backend_needs_the_flag(cli, db_session):  # noqa: F811
    from tests.integration.auto_switch_helpers import other_relay
    from tests.integration.evacuate_helpers import crew

    await crew(db_session)
    await other_relay(db_session, "node-2", "codex")
    await db_session.commit()
    await add_user(db_session, "ops", "platform_admin")

    code, out, err = await cli("runtimes", "evacuate", "node-1", "--dry-run", "--as", "ops")
    assert code == 0 and "没有可去的运行时" in out and "--cross-backend" in out, err
    code, out, err = await cli(
        "runtimes", "evacuate", "node-1", "--dry-run", "--cross-backend", "--as", "ops"
    )
    assert code == 0 and "node-2 / codex" in out and "会换到 1" in out, err
```

- [ ] **Step 3: 跑测试确认失败**

Run: `uv run pytest tests/api/test_runtime_evacuate.py tests/api/test_admin_cli_runtimes.py -q -k evacuate`
Expected: 6 条全部 FAIL。接口的四条拿到 405（这个路径上还没有 POST）；命令行的两条是 argparse 报 `invalid choice: 'evacuate'`（`SystemExit: 2`）。

- [ ] **Step 4: 接口**

新建 `coreman/api/routers/runtime_evacuate.py`：

```python
"""迁出一台运行时节点上的全部员工：平台管理员与 AI 委员会在节点上发起（与席位管理同一组角色）。

怎么挑目标、怎么排作业都在 `coreman.core.bots.evacuate`；这里只做入口：`dry_run=true` 返回每位
员工会换到哪（什么都不写），不带就真的排切换作业，每位员工一个，同一台节点的一个一个做，进度看
各自的切换作业或自动切换记录（trigger=manual_evacuate）。
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.api.deps import client_ip, get_session
from coreman.api.errors import ApiError, not_found
from coreman.api.permissions import require_roles
from coreman.api.security import verify_csrf
from coreman.core.audit import record_audit
from coreman.core.bots import evacuate
from coreman.core.db.models import RuntimeNode, User
from coreman.core.relay.models import Backend
from coreman.core.runtime_nodes.transport import online

router = APIRouter(prefix="/api/admin/runtime-nodes", dependencies=[Depends(verify_csrf)])
MANAGERS = require_roles("ai_committee", "platform_admin")


class EvacuateIn(BaseModel):
    # 只迁这种 AI 上的员工；不填就是这台节点上的全部。
    provider: Backend | None = None
    # 允许把员工换到另一种 AI 上（模型会变）。默认不允许：只有另一种 AI 可去的员工留在原处。
    cross_backend: bool = False


@router.post("/{node_id}/evacuate")
async def evacuate_node(
    node_id: uuid.UUID,
    request: Request,
    body: EvacuateIn | None = None,
    dry_run: bool = False,
    actor: User = Depends(MANAGERS),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """给这台节点上的每位员工挑一个别的节点上的实例并排切换作业；`dry_run=true` 只返回方案。

    节点要在线：换运行时要从它读取员工的工作目录与记忆。正在排空（不再接新对话）的节点可以迁，
    那正是维护前的做法。
    """
    node = await session.get(RuntimeNode, node_id)
    if node is None:
        raise not_found("运行时不存在")
    if not node.is_active or not online(node):
        raise ApiError(
            409,
            409,
            "运行时不在线：换运行时要从它读取员工的工作目录与记忆。请等它上线后再迁出，"
            "或逐个员工手动切换并选择「使用已有目录」",
        )
    provider = body.provider if body else None
    cross_backend = bool(body and body.cross_backend)
    name, actor_id = node.name, actor.id
    # 下面逐个员工各开各的短事务，不占着这个请求的事务。
    await session.commit()
    report = await evacuate.evacuate(
        request.app.state.session_factory,
        node_id=node_id,
        provider=provider,
        actor_id=actor_id,
        dry_run=dry_run,
        cross_backend=cross_backend,
        ip=client_ip(request),
        now=datetime.now(UTC),
    )
    counts = report.counts()
    if not dry_run and counts.get("queued"):
        await record_audit(
            session,
            action="runtime.evacuate",
            actor_id=actor_id,
            actor_login=actor.login_name,
            target_type="runtime_node",
            target_id=str(node_id),
            diff={
                "provider": [None, provider],
                "cross_backend": [None, cross_backend],
                "queued": [None, counts["queued"]],
            },
            ip=client_ip(request),
        )
        await session.commit()
    return {
        "code": 0,
        "data": {
            "node": {"id": str(node_id), "name": name},
            "provider": provider,
            "dry_run": dry_run,
            "cross_backend": cross_backend,
            "items": [item.as_json() for item in report.items],
            "counts": counts,
            # 只因为没允许换到另一种 AI 而留在原处的员工数。
            "cross_only": report.cross_only(),
            "assistants": report.assistants,
            # 已经换到别处的员工留在这台节点上的东西（上限）：节点停掉之前最好等它们清零。
            "left_behind": {
                "sessions": report.sessions_left,
                "background_runs": report.background_left,
            },
        },
    }
```

`coreman/api/main.py` 登记路由器（导入列表按字母序加一项，`include_router` 加在席位那一行之后）：

在 `coreman/api/main.py` 里，把

```python
    relay_agent,
    relay_servers,
    runtime,
    runtime_nodes,
    runtime_protocol,
    runtime_seats,
```

改成：

```python
    relay_agent,
    relay_servers,
    runtime,
    runtime_evacuate,
    runtime_nodes,
    runtime_protocol,
    runtime_seats,
```

在 `coreman/api/main.py` 里，把

```python
    app.include_router(runtime_nodes.router)
    app.include_router(runtime_protocol.router)
    app.include_router(runtime_seats.router)
    app.include_router(feishu_personal.router)
    app.include_router(feishu_docs.router)
    app.include_router(feishu_apps.router)
```

改成：

```python
    app.include_router(runtime_nodes.router)
    app.include_router(runtime_protocol.router)
    app.include_router(runtime_seats.router)
    app.include_router(runtime_evacuate.router)
    app.include_router(feishu_personal.router)
    app.include_router(feishu_docs.router)
    app.include_router(feishu_apps.router)
```

几处说明：

- 进入 `evacuate.evacuate` 之前先 `await session.commit()`：它逐个员工各开各的短事务（从 `request.app.state.session_factory`），不占着这个请求的事务。
- 审计只在真的排上了作业时记一条（预览不记，全部被跳过也不记）。每位员工换过去时还会各记一条 `bot.switch_relay`（任务 3，操作人是这位管理员）。
- 这个路由器与席位管理的前缀相同（`/api/admin/runtime-nodes`），路径 `/{node_id}/evacuate` 与已有的 `/{node_id}/{provider}/seats…` 段数不同，不冲突。

- [ ] **Step 5: 命令行**

两处：在 `delete` 之后登记命令；在 `list_links` 之前加实现：

在 `coreman/admin_cli/runtimes.py` 里，把

```python
    p = leaf(ops, "delete", "删除节点及其 AI 实例（仍有 AI 员工在用时拒绝）", delete_node)
    node_arg(p)
    add_yes(p)

    leaf(ops, "links", "列出安装链接", list_links)
    p = leaf(ops, "link-create", "生成安装链接（24 小时有效，只能用一次）", create_link)
```

改成：

```python
    p = leaf(ops, "delete", "删除节点及其 AI 实例（仍有 AI 员工在用时拒绝）", delete_node)
    node_arg(p)
    add_yes(p)
    p = leaf(
        ops,
        "evacuate",
        "把节点上的 AI 员工全部换到别的节点（每位员工排一个切换作业）",
        evacuate,
    )
    node_arg(p)
    p.add_argument("--provider", choices=PROVIDERS, help="只迁这种 AI 上的员工")
    p.add_argument(
        "--cross-backend",
        action="store_true",
        help="允许把员工换到另一种 AI 上（模型会变）；默认只换到同一种 AI",
    )
    p.add_argument("--dry-run", action="store_true", help="只看每位员工会换到哪，不执行")
    add_yes(p)

    leaf(ops, "links", "列出安装链接", list_links)
    p = leaf(ops, "link-create", "生成安装链接（24 小时有效，只能用一次）", create_link)
```

在 `coreman/admin_cli/runtimes.py` 里，把

```python
# ---- 安装链接 ----


async def list_links(c: AdminClient, args: argparse.Namespace) -> int:
    rows = await c.get(f"{NODES}/install-links")
    if args.json:
```

改成：

```python
# ---- 安装链接 ----


EVACUATE_STATUS_TEXT = {
    "planned": "会换到",
    "queued": "已排队",
    "no_candidate": "没有可去的运行时",
    "skipped": "跳过",
    "denied": "被规则挡下",
    "failed": "失败",
}


def evacuate_target(row: dict[str, Any]) -> str:
    target = row.get("target")
    if not target:
        return "-"
    parts = [f"第 {target['tier']} 层 {target['runtime']}", target.get("account") or ""]
    return " · ".join(p for p in parts if p)


async def evacuate(c: AdminClient, args: argparse.Namespace) -> int:
    node = await find_node(c, args.node)
    if not args.dry_run:
        require_yes(args, f"把 {node['name']} 上的 AI 员工全部换到别的节点")
    data = await c.request(
        "POST",
        f"{NODES}/{node['id']}/evacuate",
        params={"dry_run": "true" if args.dry_run else None},
        body={"provider": args.provider, "cross_backend": args.cross_backend},
    )
    if args.json:
        output.dump(data)
        return 0
    output.table(
        data["items"],
        [
            ("AI 员工", "bot_name"),
            ("从", "from_runtime"),
            ("结果", lambda r: EVACUATE_STATUS_TEXT.get(r["status"], r["status"])),
            ("到", evacuate_target),
            ("换模型", lambda r: bool(r["target"] and r["target"]["lossy"])),
            ("说明", "reason"),
            ("作业", "task_id"),
        ],
        empty="（这台节点上没有要迁的 AI 员工）",
    )
    counts = "、".join(
        f"{EVACUATE_STATUS_TEXT.get(status, status)} {n}" for status, n in data["counts"].items()
    )
    if counts:
        print(f"合计：{counts}")
    if data["assistants"]:
        print(f"另有 {data['assistants']} 个个人助理不随迁出移动（只有所有者本人能给它换运行时）")
    if data["cross_only"]:
        print(
            f"{data['cross_only']} 位员工只有另一种 AI 的运行时可去："
            "要迁它们加 --cross-backend（模型会变）"
        )
    left = data["left_behind"]
    if left["sessions"] or left["background_runs"]:
        print(
            f"已经换到别处的员工在这台节点上还留着 {left['sessions']} 个没接过去的会话、"
            f"{left['background_runs']} 个在跑的后台任务：节点停掉后，这些会话的下一轮退回"
            "带对话原文续接，后台任务中断"
        )
    if args.dry_run:
        print("这是预览，什么都没改；确认无误后去掉 --dry-run、加 --yes 执行")
    elif data["counts"].get("queued"):
        print(
            "作业一个一个做。进度：coreman bots auto-switch-log，"
            "或 coreman bots switch-job <AI员工> <作业>"
        )
    return 0


async def list_links(c: AdminClient, args: argparse.Namespace) -> int:
    rows = await c.get(f"{NODES}/install-links")
    if args.json:
```

- [ ] **Step 6: 跑测试确认通过，并跑回归**

Run: `uv run pytest tests/api/test_runtime_evacuate.py tests/api/test_admin_cli_runtimes.py tests/api/test_runtime_nodes.py tests/api/test_runtime_seats.py tests/api/test_csrf.py tests/unit/test_cli_coverage.py -q`
Expected: 全部 PASS。

- [ ] **Step 7: 静态检查**

Run: `uv run ruff check coreman tests/api/test_runtime_evacuate.py tests/api/test_admin_cli_runtimes.py && uv run ruff format --check coreman tests/api/test_runtime_evacuate.py tests/api/test_admin_cli_runtimes.py && uv run mypy coreman`

- [ ] **Step 8: Commit**

```bash
git add coreman/api/routers/runtime_evacuate.py coreman/api/main.py coreman/admin_cli/runtimes.py tests/api/test_runtime_evacuate.py tests/api/test_admin_cli_runtimes.py
# 标题：feat(api): 迁出节点的接口与 coreman runtimes evacuate（先预览，确认后排作业）
git commit -F <提交信息文件>
```

---

### Task 5: 换了席位或运行时之后，等额度而排着的消息不再等到原定时间

第 2b 期里，哪儿都没有余量时消息被放回队列，`run_after` 定在预计恢复的时间（可能是几小时后），载荷上记着 `quota_wait_since`。之后管理员换了席位、把员工换到别处、或迁出了节点，这条消息仍然等到原定时间——排在它后面的新消息反而先处理。这个任务在员工换了账号的四个地方把这类任务的 `run_after` 提前到现在：

1. `seat_switch.activate`（换席位的领域函数；管理台手动换与自动换席位都经过它），只在真的换了席位时：这个实例上所有员工的。
2. 切换作业成功之后（处理器；切换卡片、管理台、自动切换、迁出四种来源）：这位员工的。
3. 请求内当场完成的切换（`POST /api/admin/bots/{id}/switch-relay` 不带 `background`，命令行默认走它）换了实例时：这位员工的。
4. 自动切换当场只改绑定成功之后（第 3b 期的 `auto_switch_act._try_rebind`）：这位员工别的等额度的消息。

再认领时照常先看额度：新账号有余量就直接跑；还是没有就接着等，载荷里记着「已经告诉过使用者」，不会再说一次。个人助理的任务载荷是封存的，`quota_wait_since` 不在明文里，筛不到，照旧等。全平台档位不是 `on` 时不会有任务带着这个键（只有自动切换会写它），这条 `UPDATE` 什么都不改（规则 16）。

**Files:**
- Modify: `coreman/core/bus/tasks.py`
- Modify: `coreman/runtime/worker/chat/capacity.py`（一行：常量改为引用）
- Modify: `coreman/core/relay/seat_switch.py`
- Modify: `coreman/runtime/worker/relay_switch.py`
- Modify: `coreman/api/routers/bots_extra.py`（路由 `switch_relay`）
- Modify: `coreman/core/bots/auto_switch_act.py`（`_try_rebind`）
- Modify: `tests/unit/test_assistant_sealed_ledger.py`（两处登记数）
- Modify: `tests/integration/evacuate_helpers.py`（追加两个助手）
- Create: `tests/integration/test_quota_waiters.py`
- Test: `tests/integration/test_evacuate_jobs.py`、`tests/integration/test_auto_switch_act.py`、`tests/api/test_runtime_seats.py`、`tests/api/test_bots_extra.py`（各追加一条）

**Interfaces:**
- Consumes（任务 2、3）：测试公共件 `crew`、`manager`、`run`；`tests/integration/test_evacuate_jobs.py` 里的 `prepared`、`run_job`。（第 3b 期）：`tests/integration/test_auto_switch_act.py` 里只改绑定的用例写法（`mirror_ready`）。
- Produces（`coreman/core/bus/tasks.py`）：`QUOTA_WAIT_KEY = "quota_wait_since"`；`async wake_quota_waiters(session, *, bot_id=None, relay_id=None) -> int`（二选一；在保存点里做；返回提前了几条；出错只记日志、返回 0；提交由调用方做）。`capacity.WAIT_SINCE_KEY` 的值不变，改为引用它。
- Produces（测试公共件）：`async parked(session, bot, *, waiting=True, status="queued") -> Task`（三小时后才到时间的一条排队任务）、`async due(session, task) -> bool`。

- [ ] **Step 1: 测试公共件加两个助手**

在 `tests/integration/evacuate_helpers.py` 里，把

```python

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.db.models import AutoSwitchEvent, Bot, RelayServer, RuntimeNode, Task, User
from coreman.core.db.session import make_session_factory
from coreman.core.relay.models import default_model, load_catalog
```

改成：

```python

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bus import tasks
from coreman.core.db.models import AutoSwitchEvent, Bot, RelayServer, RuntimeNode, Task, User
from coreman.core.db.session import make_session_factory
from coreman.core.relay.models import default_model, load_catalog
```

在 `tests/integration/evacuate_helpers.py` 里，把

```python
        dry_run=dry_run,
        **values,
    )
```

改成：

```python
        dry_run=dry_run,
        **values,
    )


async def parked(
    session: AsyncSession, bot: Bot, *, waiting: bool = True, status: str = "queued"
) -> Task:
    """三小时后才到时间的一条排队任务；`waiting` 表示它是等额度被放回去的。"""
    now = datetime.now(UTC)
    task = await tasks.enqueue(
        session,
        tasks.NewTask(
            bot_id=bot.id,
            kind="cron",
            payload={tasks.QUOTA_WAIT_KEY: now.isoformat()} if waiting else {"note": "later"},
            run_after=now + timedelta(hours=3),
        ),
    )
    assert task is not None
    task.status = status
    await session.commit()
    return task


async def due(session: AsyncSession, task: Task) -> bool:
    """这条任务现在是不是已经到时间、可以被认领了。"""
    await session.refresh(task)
    return task.run_after <= datetime.now(UTC) + timedelta(seconds=1)
```

- [ ] **Step 2: 写失败的测试**

新建 `tests/integration/test_quota_waiters.py`：

```python
"""换了账号之后，把等额度而放回队列的任务提前（tasks.wake_quota_waiters）。"""

from __future__ import annotations

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.bus import tasks
from tests.integration.auto_switch_helpers import other_relay
from tests.integration.evacuate_helpers import crew, due, parked


async def test_only_this_employees_parked_quota_waiters_are_brought_forward(
    db_session: AsyncSession,
) -> None:
    bots, _, _ = await crew(db_session, 2)
    mine, other = bots
    waiting = await parked(db_session, mine)
    later = await parked(db_session, mine, waiting=False)
    running = await parked(db_session, mine, status="running")
    theirs = await parked(db_session, other)

    assert await tasks.wake_quota_waiters(db_session, bot_id=mine.id) == 1
    await db_session.commit()

    assert await due(db_session, waiting)
    # 本来就定在以后的任务、正在跑的任务、别的员工的任务都不动。
    assert not await due(db_session, later)
    assert not await due(db_session, running)
    assert not await due(db_session, theirs)
    # 再叫一次没有可提前的了。
    assert await tasks.wake_quota_waiters(db_session, bot_id=mine.id) == 0


async def test_everyone_on_the_instance_is_brought_forward_after_a_seat_switch(
    db_session: AsyncSession,
) -> None:
    bots, relay, _ = await crew(db_session, 3)
    elsewhere = await other_relay(db_session, "node-2")
    bots[2].relay_server_id = elsewhere.id
    await db_session.commit()
    here = [await parked(db_session, bots[0]), await parked(db_session, bots[1])]
    away = await parked(db_session, bots[2])

    assert await tasks.wake_quota_waiters(db_session, relay_id=relay.id) == 2
    await db_session.commit()

    assert [await due(db_session, t) for t in here] == [True, True]
    assert not await due(db_session, away)


async def test_a_failure_while_waking_is_swallowed_and_leaves_the_transaction_usable(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bots, _, _ = await crew(db_session)
    waiting = await parked(db_session, bots[0])

    async def broken(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("notify failed")

    monkeypatch.setattr(tasks, "notify", broken)
    bots[0].name = "改过名字"

    assert await tasks.wake_quota_waiters(db_session, bot_id=bots[0].id) == 0
    await db_session.commit()

    # 调用方自己的改动照常提交；没提前成的任务还在原定时间。
    await db_session.refresh(bots[0])
    assert bots[0].name == "改过名字"
    assert not await due(db_session, waiting)


async def test_a_personal_assistants_waiters_are_not_matched(
    db_session: AsyncSession, assistant_master: None
) -> None:
    from coreman.core.db.models import User
    from tests.integration.assistant_helpers import into_assistant

    bots, relay, _ = await crew(db_session)
    owner = await db_session.get(User, bots[0].created_by)
    assert owner is not None
    bots[0].platform = "feishu"
    await into_assistant(db_session, bots[0], owner)
    waiting = await parked(db_session, bots[0])

    # 助理的任务载荷是封存的，等额度的标记不在明文里：筛不到，照旧等到原定时间。
    raw = await db_session.scalar(
        text("SELECT payload FROM tasks WHERE id = :id"), {"id": waiting.id}
    )
    assert "_sealed" in raw and tasks.QUOTA_WAIT_KEY not in raw
    assert await tasks.wake_quota_waiters(db_session, relay_id=relay.id) == 0
    await db_session.commit()
    assert not await due(db_session, waiting)
```

追加到 `tests/integration/test_evacuate_jobs.py` 末尾：

```python


async def test_messages_parked_for_quota_are_woken_once_the_employee_has_moved(
    db_engine: AsyncEngine, db_session: AsyncSession, prepared: list[dict]
) -> None:
    from tests.integration.evacuate_helpers import due, parked

    bots, _, node = await crew(db_session)
    await other_relay(db_session, "node-2")
    actor = await manager(db_session)
    waiting = await parked(db_session, bots[0])
    later = await parked(db_session, bots[0], waiting=False)
    await run(db_engine, node, actor)
    # 排作业本身不提前：员工还在原来的账号上。
    assert not await due(db_session, waiting)

    done = await run_job(db_engine, db_session)

    assert done.result["ok"] is True
    assert await due(db_session, waiting)
    assert not await due(db_session, later)
```

`scene`、`other_relay`、`served_model`、`act`、`Act` 与夹具 `prepared` 是这个文件里已有的（第 3b 期只改绑定的用例也用它们）；`mirror_ready`、`due`、`parked` 在用例里现导入：

追加到 `tests/integration/test_auto_switch_act.py` 末尾：

```python


async def test_rebinding_on_the_spot_wakes_the_employees_other_parked_messages(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    prepared: list[dict],
) -> None:
    from tests.integration.auto_switch_helpers import mirror_ready
    from tests.integration.evacuate_helpers import due, parked

    bot, relay, _, _ = await scene(db_session, monkeypatch)
    spare = await other_relay(db_session, "node-2")
    bot.model = await served_model(db_session)
    await db_session.commit()
    await mirror_ready(db_session, monkeypatch, relay, spare)
    waiting = await parked(db_session, bot)
    later = await parked(db_session, bot, waiting=False)

    assert await act(db_engine, bot, trigger="limit_hit") == Act("rebound")

    # 换到了有余量的账号：等额度的那条不用等到原定时间；本来就定在以后的不动。
    assert await due(db_session, waiting)
    assert not await due(db_session, later)
```

`prepare`、`fake_node`、`base`、`SEAT`、`select` 是这个文件里已有的：

追加到 `tests/api/test_runtime_seats.py` 末尾：

```python


async def test_switching_seats_wakes_messages_parked_for_quota(client, db_session, monkeypatch):
    from coreman.core.db.models import Bot
    from tests.integration.evacuate_helpers import due, parked

    node, relay = await prepare(client, db_session)
    fake_node(monkeypatch)
    bot = await db_session.scalar(select(Bot).where(Bot.relay_server_id == relay.id))
    waiting = await parked(db_session, bot)
    later = await parked(db_session, bot, waiting=False)

    # 换到本来就在用的席位：什么都没变，不提前。
    same = await client.post(f"{base(node)}/default/activate")
    assert same.status_code == 200, same.text
    assert not await due(db_session, waiting)

    switched = await client.post(f"{base(node)}/{SEAT}/activate")
    assert switched.status_code == 200, switched.text
    # 换了账号：等额度的那条不用等到原定时间了；本来就定在以后的不动。
    assert await due(db_session, waiting)
    assert not await due(db_session, later)
```

`_setup`、`Bot`、`uuid`、`httpx`、`AsyncSession` 是这个文件里已有的；这个文件有一个自动生效的夹具把「准备目标目录」换成了桩，请求内切换不连节点：

追加到 `tests/api/test_bots_extra.py` 末尾：

```python


async def test_switching_in_the_request_wakes_messages_parked_for_quota(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    from tests.integration.evacuate_helpers import due, parked

    created, ids, _ = await _setup(client, db_session)
    bot = await db_session.get(Bot, uuid.UUID(str(created["id"])))
    assert bot is not None
    waiting = await parked(db_session, bot)
    # 只换模型：账号没变，不提前。
    r = await client.post(
        f"/api/admin/bots/{bot.id}/switch-relay",
        json={"relay_server_id": ids["claude01"], "model": "claude-opus-5-5"},
        headers={"If-Match": f'"{created["version"]}"'},
    )
    assert r.status_code == 200, r.text
    assert not await due(db_session, waiting)

    r = await client.post(
        f"/api/admin/bots/{bot.id}/switch-relay",
        json={"relay_server_id": ids["codex01"]},
        headers={"If-Match": f'"{r.json()["data"]["bot"]["version"]}"'},
    )
    assert r.status_code == 200, r.text
    assert await due(db_session, waiting)
```

- [ ] **Step 3: 跑测试确认失败**

Run: `uv run pytest tests/integration/test_quota_waiters.py tests/integration/test_evacuate_jobs.py tests/integration/test_auto_switch_act.py tests/api/test_runtime_seats.py tests/api/test_bots_extra.py -q -k "parked or waiters or brought_forward or swallowed or wakes or woken"`
Expected: 8 条全部 FAIL：`AttributeError: module 'coreman.core.bus.tasks' has no attribute 'QUOTA_WAIT_KEY'`（测试公共件 `parked` 用到它）。

- [ ] **Step 4: `wake_quota_waiters`**

在 `coreman/core/bus/tasks.py` 里，把

```python
from coreman.core.assistants import sealed
from coreman.core.assistants.kinds import ORIGIN_KINDS
from coreman.core.bus.notify import notify
from coreman.core.db.models import Task
from coreman.core.observability.metrics import TASK_DURATION, after_commit

# 认领语句只 RETURNING id，随后按主键取回 ORM 行。工作目录未就绪的员工不认领任务；切换作业例外，
# 它本身就是让员工离开未就绪状态的途径（初始化失败、未分配运行时），被别的迁移占着时它自己会拒绝。
_CLAIM_SQL = text(
```

改成：

```python
from coreman.core.assistants import sealed
from coreman.core.assistants.kinds import ORIGIN_KINDS
from coreman.core.bus.notify import notify
from coreman.core.db.models import Bot, Task
from coreman.core.logging import get_logger
from coreman.core.observability.metrics import TASK_DURATION, after_commit

log = get_logger(__name__)
# 等运行时额度（或等换实例的作业）而放回队列的任务，载荷里带这个键，值是开始等的时间。
QUOTA_WAIT_KEY = "quota_wait_since"

# 认领语句只 RETURNING id，随后按主键取回 ORM 行。工作目录未就绪的员工不认领任务；切换作业例外，
# 它本身就是让员工离开未就绪状态的途径（初始化失败、未分配运行时），被别的迁移占着时它自己会拒绝。
_CLAIM_SQL = text(
```

在 `coreman/core/bus/tasks.py` 里，把

```python
    return True


async def has_newer(
    session: AsyncSession,
    bot_id: uuid.UUID,
```

改成：

```python
    return True


async def wake_quota_waiters(
    session: AsyncSession, *, bot_id: uuid.UUID | None = None, relay_id: uuid.UUID | None = None
) -> int:
    """员工换了账号（整机换席位、换运行时）之后，把它等额度而放回队列的任务提前到现在；返回
    提前了几条。`bot_id` 是这一位员工的，`relay_id` 是绑在这个实例上的所有员工的，二选一。

    只动还没到时间的排队任务。再认领时照常先看额度：还是没有就接着等，不会再告诉使用者一次。
    个人助理的任务载荷是封存的，这个键不在明文里，筛不到——它们照旧等到原定时间。
    在保存点里做，出错只记日志、返回 0：没提前只是多等一会儿，不能让调用方已经做完的切换回滚。
    提交由调用方做。
    """
    owner = (
        Task.bot_id == bot_id
        if bot_id is not None
        else Task.bot_id.in_(select(Bot.id).where(Bot.relay_server_id == relay_id))
    )
    try:
        async with session.begin_nested():
            rows = (
                await session.execute(
                    update(Task)
                    .where(
                        owner,
                        Task.status == "queued",
                        Task.run_after > func.now(),
                        Task.payload.has_key(QUOTA_WAIT_KEY),
                    )
                    .values(run_after=func.now())
                    .returning(Task.lane, Task.bot_id)
                    .execution_options(synchronize_session=False)
                )
            ).all()
            for lane, owner_id in {(row[0], row[1]) for row in rows}:
                await notify(session, "tasks_queued", {"lane": lane, "bot_id": str(owner_id)})
    except Exception:  # noqa: BLE001 见上：没提前也只是多等一会儿
        log.warning("quota_waiters_not_woken", exc_info=True)
        return 0
    return len(rows)


async def has_newer(
    session: AsyncSession,
    bot_id: uuid.UUID,
```

`coreman/runtime/worker/chat/capacity.py`（常量只留一处定义）：

在 `coreman/runtime/worker/chat/capacity.py` 里，把

```python
# 这条消息在开轮前已经引发过几次切换。
SWITCHES_KEY = "auto_switches"
# 这条消息从什么时候开始等（等换实例的作业或等额度，ISO 时间）：最长等 `auto_switch_act.WAIT_MAX`。
WAIT_SINCE_KEY = "quota_wait_since"
# 这条消息已经被告知在等额度：每条消息只说一次。
WAIT_TOLD_KEY = "quota_wait_told"
# 这条消息为等额度、等换实例被放回队列过几次：每次再认领都会让 attempts 加一，会话忙时的重试
```

改成：

```python
# 这条消息在开轮前已经引发过几次切换。
SWITCHES_KEY = "auto_switches"
# 这条消息从什么时候开始等（等换实例的作业或等额度，ISO 时间）：最长等 `auto_switch_act.WAIT_MAX`。
WAIT_SINCE_KEY = tasks.QUOTA_WAIT_KEY
# 这条消息已经被告知在等额度：每条消息只说一次。
WAIT_TOLD_KEY = "quota_wait_told"
# 这条消息为等额度、等换实例被放回队列过几次：每次再认领都会让 attempts 加一，会话忙时的重试
```

- [ ] **Step 5: 四处调用**

`coreman/core/relay/seat_switch.py` 的 `activate`（只在真的换了席位的那个分支里）：

在 `coreman/core/relay/seat_switch.py` 里，把

```python
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from coreman.core.db.models import RelayServer, RuntimeNode
from coreman.core.relay import accounts

```

改成：

```python
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from coreman.core.bus import tasks
from coreman.core.db.models import RelayServer, RuntimeNode
from coreman.core.relay import accounts

```

在 `coreman/core/relay/seat_switch.py` 里，把

```python
            new_account=new_account,
            seat_id=seat_id,
        )
    return previous


```

改成：

```python
            new_account=new_account,
            seat_id=seat_id,
        )
        # 这台节点上等额度而排着的消息不用等到原定时间了：换了账号，再认领时重新看额度。
        await tasks.wake_quota_waiters(session, relay_id=relay.id)
    return previous


```

`coreman/runtime/worker/relay_switch.py`，切换成功的那个分支里、记完结论之后（对四种来源都做；上下文里 `rebind=result.rebind,` 来自第 3b 期，`if auto or evacuating:` 来自任务 3）：

在 `coreman/runtime/worker/relay_switch.py` 里，把

```python
                        now=datetime.now(UTC),
                        rebind=result.rebind,
                    )
            if chat_id:
                await outbox.add(
                    session,
```

改成：

```python
                        now=datetime.now(UTC),
                        rebind=result.rebind,
                    )
                # 换好了：这位员工等额度而排着的消息不用等到原定时间了。
                await tasks.wake_quota_waiters(session, bot_id=bot.id)
            if chat_id:
                await outbox.add(
                    session,
```

`coreman/api/routers/bots_extra.py` 的路由 `switch_relay`（请求内当场完成的切换；只在换了实例时。`tasks` 在这个文件开头已经导入）：

在 `coreman/api/routers/bots_extra.py` 里，把

```python
        )
    except SwitchError as exc:
        raise ApiError(exc.status, exc.code, exc.message) from exc
    await session.commit()
    await session.refresh(bot)
    set_etag(response, bot.version)
```

改成：

```python
        )
    except SwitchError as exc:
        raise ApiError(exc.status, exc.code, exc.message) from exc
    if result.old_relay_id != result.new_relay_id:
        # 换了实例：这位员工等额度而排着的消息不用等到原定时间了。
        await tasks.wake_quota_waiters(session, bot_id=bot.id)
    await session.commit()
    await session.refresh(bot)
    set_etag(response, bot.version)
```

`coreman/core/bots/auto_switch_act.py` 的 `_try_rebind`，记完结论、提交之前：

在 `coreman/core/bots/auto_switch_act.py` 里，把

```python
                        await sessions.mark_switch_notice(session, bot.id, new_model)
            except Exception:  # noqa: BLE001 记录出错不能让已经做完的改绑回滚
                log.warning("auto_switch_result_not_recorded", bot_id=str(bot_id), exc_info=True)
            await session.commit()
    except (_Skip, SwitchError, AgentError, ApiError, TimeoutError, DBAPIError) as exc:
        message = exc.message if isinstance(exc, SwitchError) else str(exc)
```

改成：

```python
                        await sessions.mark_switch_notice(session, bot.id, new_model)
            except Exception:  # noqa: BLE001 记录出错不能让已经做完的改绑回滚
                log.warning("auto_switch_result_not_recorded", bot_id=str(bot_id), exc_info=True)
            # 换好了：这位员工等额度而排着的别的消息不用等到原定时间了。
            await tasks.wake_quota_waiters(session, bot_id=bot_id)
            await session.commit()
    except (_Skip, SwitchError, AgentError, ApiError, TimeoutError, DBAPIError) as exc:
        message = exc.message if isinstance(exc, SwitchError) else str(exc)
```

- [ ] **Step 6: 台账登记**

`wake_quota_waiters` 新增了一处 `Task.payload` 引用和一条 `update(Task)`，`coreman/core/bus/tasks.py` 的两个登记数各加一（下面按现在的 3 → 4、6 → 7 写；要是这两个数已经被改过，在它现在的数上加一，注释并到一起）：

在 `tests/unit/test_assistant_sealed_ledger.py` 里，把

```python
    "coreman/core/assistants/digest.py": 2,
    "coreman/core/assistants/notes.py": 1,  # 列索引时 defer 掉正文，不读它
    "coreman/core/assistants/transcripts.py": 1,  # 上传时 defer 掉旧的转录，不读它
    "coreman/core/bus/tasks.py": 3,  # 明文键 serialize_session、stale_hold
    "coreman/core/chat/busy_choice.py": 1,  # 明文键 platform_user_id
    # 后台阶段的观察任务、排队消息：明文键 run_id / background_hold；个人助理不进后台阶段
    "coreman/core/chat/background_runs.py": 4,
```

改成：

```python
    "coreman/core/assistants/digest.py": 2,
    "coreman/core/assistants/notes.py": 1,  # 列索引时 defer 掉正文，不读它
    "coreman/core/assistants/transcripts.py": 1,  # 上传时 defer 掉旧的转录，不读它
    # 明文键 serialize_session、stale_hold；提前等额度的任务按 quota_wait_since 筛：只有普通员工的
    # 载荷里这个键是明文，个人助理的筛不到，照旧等到原定时间
    "coreman/core/bus/tasks.py": 4,
    "coreman/core/chat/busy_choice.py": 1,  # 明文键 platform_user_id
    # 后台阶段的观察任务、排队消息：明文键 run_id / background_hold；个人助理不进后台阶段
    "coreman/core/chat/background_runs.py": 4,
```

在 `tests/unit/test_assistant_sealed_ledger.py` 里，把

```python
    "coreman/core/assistants/watch_inbox.py": 5,
    "coreman/core/bus/outbox.py": 8,  # add 封存载荷；其余只写状态与 last_error
    "coreman/core/bus/streams.py": 6,  # update_state / complete 封存；其余只写元数据
    "coreman/core/bus/tasks.py": 6,  # enqueue / finish 封存；其余只写状态
    # 交互状态：open_state 经 ORM 新建（flush 钩子封存）、patch_state 两条（助理的封存后写回）；
    # 其余只写状态
    "coreman/core/chat/interactions.py": 5,
```

改成：

```python
    "coreman/core/assistants/watch_inbox.py": 5,
    "coreman/core/bus/outbox.py": 8,  # add 封存载荷；其余只写状态与 last_error
    "coreman/core/bus/streams.py": 6,  # update_state / complete 封存；其余只写元数据
    # enqueue / finish 封存；其余只写状态，或把等额度的任务的 run_after 提前
    "coreman/core/bus/tasks.py": 7,
    # 交互状态：open_state 经 ORM 新建（flush 钩子封存）、patch_state 两条（助理的封存后写回）；
    # 其余只写状态
    "coreman/core/chat/interactions.py": 5,
```

- [ ] **Step 7: 跑测试确认通过**

Run: `uv run pytest tests/integration/test_quota_waiters.py tests/integration/test_evacuate_jobs.py tests/integration/test_auto_switch_act.py tests/api/test_runtime_seats.py tests/api/test_bots_extra.py -q`
Expected: 全部 PASS。

- [ ] **Step 8: `tests/unit` 整个目录与回归**

Run: `uv run pytest tests/unit -q`
Expected: 全部 PASS（台账的测试都在里面）。

Run: `uv run pytest tests/integration/test_bus_tasks.py tests/integration/test_auto_switch_turns.py tests/integration/test_cron_handler.py tests/integration/test_switch_jobs.py tests/integration/test_rebind_turns.py -q`
Expected: 全部 PASS，不需要改任何已有断言。

- [ ] **Step 9: 静态检查**

Run: `uv run ruff check coreman tests/unit/test_assistant_sealed_ledger.py tests/integration/evacuate_helpers.py tests/integration/test_quota_waiters.py tests/integration/test_evacuate_jobs.py tests/integration/test_auto_switch_act.py tests/api/test_runtime_seats.py tests/api/test_bots_extra.py && uv run ruff format --check coreman tests/unit/test_assistant_sealed_ledger.py tests/integration/evacuate_helpers.py tests/integration/test_quota_waiters.py tests/integration/test_evacuate_jobs.py tests/integration/test_auto_switch_act.py tests/api/test_runtime_seats.py tests/api/test_bots_extra.py && uv run mypy coreman`

- [ ] **Step 10: Commit**

```bash
git add coreman/core/bus/tasks.py coreman/runtime/worker/chat/capacity.py coreman/core/relay/seat_switch.py coreman/runtime/worker/relay_switch.py coreman/api/routers/bots_extra.py coreman/core/bots/auto_switch_act.py tests/unit/test_assistant_sealed_ledger.py tests/integration/evacuate_helpers.py tests/integration/test_quota_waiters.py tests/integration/test_evacuate_jobs.py tests/integration/test_auto_switch_act.py tests/api/test_runtime_seats.py tests/api/test_bots_extra.py
# 标题：feat(bus): 换了席位或运行时之后，等额度而排着的消息立刻重新认领
git commit -F <提交信息文件>
```

---

### Task 6: 管理台——自动切换记录页

新页面 `/auto-switch`（菜单「平台管理」里紧跟在「运行时管理」后面，只给 AI 委员会与平台管理员）。照审计日志页（`web/src/views/AuditLogsView.vue`）的写法：`usePaged` 分页、筛选条件写进地址栏、行可以展开。

- 顶上一栏：全平台档位（醒目），平台管理员有去「平台设置」的链接，AI 委员会看到的是「由平台管理员修改」；另外四项（会话状态镜像、跨存储增量同步、依赖目录跟着走、跨底座接续摘要）只读。
- 表格：时间、员工、原因、层（写成文字）、从 → 到、结果（加「有损」标记）、耗时、说明（失败原因；在等额度的写预计恢复时间）。
- 筛选：员工、结果、原因、时间范围。
- 展开一行：当时排好的候选（`detail.plan`），每个候选的层、去向、余量、已绑员工数、标记。切换作业的结论不存方案，只说当时有几个候选。
- 一条都没有时说明原因：筛选没命中 / 全平台档位是「关」/ 只是还没发生过。

这一期管理台的全部新文案放在新文件 `web/src/i18n/autoSwitch.ts`（规则 22），本任务一次建好，任务 7、8 只用不改；`zh.ts`、`en.ts`、`ja.ts` 只各加一个菜单名。

**Files:**
- Create: `web/src/api/autoSwitch.ts`、`web/src/views/AutoSwitchEventsView.vue`、`web/src/i18n/autoSwitch.ts`
- Modify: `web/src/i18n/index.ts`（合并新文案）、`web/src/i18n/zh.ts`、`web/src/i18n/en.ts`、`web/src/i18n/ja.ts`（菜单名）
- Modify: `web/src/layouts/AdminLayout.vue`、`web/src/router/index.ts`
- Create: `web/tests/AutoSwitchEventsView.spec.ts`
- Test: `web/tests/AdminLayout.spec.ts`（加一条）

**Interfaces:**
- Consumes（任务 1）：`GET /api/admin/auto-switch-events`（`bot_id`、`outcome`、`trigger`、`since`、`until`、分页）、`GET /api/admin/auto-switch-events/gates`。已有的 `settings.autoSwitchModes.*`、`audit.time` / `timeRange` / `since` / `until`、`common.search` / `reset` 文案，`usePaged`、`api/types` 里的 `AutoSwitchMode`、`Page`。
- Produces（`web/src/api/autoSwitch.ts`）：类型 `AutoSwitchEvent`、`AutoSwitchCandidate`、`AutoSwitchGates`、`AutoSwitchOutcome`、`AutoSwitchTrigger`；`autoSwitch.list(params)`、`autoSwitch.gates()`。
- Produces（`web/src/i18n/autoSwitch.ts`）：`autoSwitchZh`、`autoSwitchEn`、`autoSwitchJa`，在 `index.ts` 里挂到顶层命名空间 `autoSwitch`。其中 `autoSwitch.tiers.1`～`5`、`autoSwitch.lossy`、`autoSwitch.bot`、`autoSwitch.outcome`、`autoSwitch.to` 与子命名空间 `autoSwitch.evacuate.*`（任务 7）、`autoSwitch.preview.*`（任务 8）后面的任务用。
- Produces: 路由 `/auto-switch`（name `auto-switch`，`meta.roles: ['ai_committee', 'platform_admin']`）；菜单项 `{ key: 'autoSwitch', path: '/auto-switch', roles: [...] }`，文案 `menu.autoSwitch`。
- Produces: 页面上的 `data-test`：`auto-switch-gates`、`auto-switch-current-mode`、`auto-switch-settings`、`gate-<设置项>`（`session_state_mirror`、`workspace_delta_sync`、`workspace_env_carry`、`handoff_summary`）、`filter-bot`、`filter-outcome`、`filter-trigger`、`filter-range`、`search`、`reset`、`auto-switch-plan`、`plan-candidate`。

- [ ] **Step 1: 写失败的测试**

新建 `web/tests/AutoSwitchEventsView.spec.ts`：

```ts
import { flushPromises, mount, RouterLinkStub } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { createPinia, setActivePinia } from 'pinia'
import { beforeEach, describe, expect, it, vi } from 'vitest'

const seat = { tier: 1, kind: 'seat', node_name: 'node-1', provider: 'claude', seat_id: 'aaaaaaaaaaaa', account: 'b@example.com', capacity: 'ok', used: 20, lossy: false, needs_probe: false }
const other = { tier: 5, kind: 'relay', node_name: 'node-2', provider: 'codex', seat_id: null, account: 'c@example.com', capacity: 'unknown', used: null, lossy: true, needs_probe: true, bound: 3 }
const rows = [
  { id: 3, created_at: '2026-09-10T03:00:00Z', bot_id: 'b2', bot_key: 'demo-bot-2', bot_name: '演示员工二', trigger: 'manual_evacuate', mode: 'on', from_runtime: 'node-1 / claude', from_seat_id: 'default', from_account: 'a@example.com', tier: 5, kind: 'relay', target_runtime: 'node-2 / codex', target_seat_id: null, target_account: 'c@example.com', outcome: 'switched', lossy: true, duration_ms: 42000, detail: { plan: [], candidates: 0, candidates_at_decision: 3 }, error: null, resume_at: null },
  { id: 2, created_at: '2026-09-10T02:00:00Z', bot_id: 'b1', bot_key: 'demo-bot', bot_name: '演示员工', trigger: 'pre_turn', mode: 'on', from_runtime: 'node-1 / claude', from_seat_id: 'default', from_account: 'a@example.com', tier: null, kind: null, target_runtime: null, target_seat_id: null, target_account: null, outcome: 'waiting', lossy: false, duration_ms: null, detail: { plan: [], candidates: 0 }, error: null, resume_at: '2026-09-10T05:00:00Z' },
  { id: 1, created_at: '2026-09-10T00:00:00Z', bot_id: 'b1', bot_key: 'demo-bot', bot_name: '演示员工', trigger: 'limit_hit', mode: 'observe', from_runtime: 'node-1 / claude', from_seat_id: 'default', from_account: 'a@example.com', tier: 1, kind: 'seat', target_runtime: 'node-1 / claude', target_seat_id: 'aaaaaaaaaaaa', target_account: 'b@example.com', outcome: 'observed', lossy: false, duration_ms: 1500, detail: { plan: [seat, other], candidates: 2 }, error: null, resume_at: null },
]
const gates = { auto_switch_mode: 'observe', session_state_mirror: 'on', workspace_delta_sync: 'off', workspace_env_carry: 'off', handoff_summary: false }

vi.mock('@/api/autoSwitch', () => ({ autoSwitch: { list: vi.fn(), gates: vi.fn() } }))
vi.mock('@/api/admin', () => ({ bots: { list: vi.fn().mockResolvedValue({ items: [{ id: 'b1', name: '演示员工' }], total: 1, page: 1, per_page: 200 }) } }))

import { autoSwitch } from '@/api/autoSwitch'
import { i18n } from '@/i18n'
import { useAuthStore } from '@/stores/auth'
import AutoSwitchEventsView from '@/views/AutoSwitchEventsView.vue'

type Vm = { range: [Date, Date] | null; paged: { filters: { bot_id: string | null; outcome: string; trigger: string }; load: () => Promise<void> } }

function mountPage(role = 'platform_admin') {
  useAuthStore().user = { id: 'me', login_name: 'ops', display_name: 'Ops', role, locale: 'zh', email: null, avatar_url: null, source: 'sync', team_id: null }
  return mount(AutoSwitchEventsView, { global: { plugins: [ElementPlus, i18n], stubs: { RouterLink: RouterLinkStub } } })
}

describe('AutoSwitchEventsView', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    vi.mocked(autoSwitch.list).mockReset().mockResolvedValue({ items: rows, total: 3, page: 1, per_page: 50 } as never)
    vi.mocked(autoSwitch.gates).mockReset().mockResolvedValue(gates as never)
  })

  it('lists records in words and shows the mode with the other switches', async () => {
    const wrapper = mountPage()
    await flushPromises()
    const text = wrapper.text()
    expect(text).toContain('演示员工')
    expect(text).toContain('2026-09-10 08:00:00')
    // 原因、层、结果都写成文字。
    expect(text).toContain(i18n.global.t('autoSwitch.triggers.limit_hit'))
    expect(text).toContain(i18n.global.t('autoSwitch.tiers.1'))
    expect(text).toContain(i18n.global.t('autoSwitch.outcomes.observed'))
    expect(text).toContain('node-1 / claude · 席位 default · a@example.com')
    expect(text).toContain('→ node-1 / claude · 席位 aaaaaaaaaaaa · b@example.com')
    expect(text).toContain('1.5s')
    // 手动迁出、换到另一种 AI 的那条：层与「有损」都标出来。
    expect(text).toContain(i18n.global.t('autoSwitch.triggers.manual_evacuate'))
    expect(text).toContain(i18n.global.t('autoSwitch.tiers.5'))
    expect(text).toContain(i18n.global.t('autoSwitch.lossy'))
    // 在等额度的那条：没有目标，说明里写预计恢复时间。
    expect(text).toContain('→ ' + i18n.global.t('autoSwitch.noTarget'))
    expect(text).toContain('2026-09-10 13:00:00')
    // 顶上：档位醒目显示，平台管理员有去设置页的链接；另外几个开关只读。
    expect(wrapper.get('[data-test="auto-switch-current-mode"]').text()).toBe(i18n.global.t('settings.autoSwitchModes.observe'))
    expect(wrapper.getComponent(RouterLinkStub).props('to')).toBe('/settings')
    expect(wrapper.get('[data-test="gate-session_state_mirror"]').text()).toContain(i18n.global.t('autoSwitch.on'))
    expect(wrapper.get('[data-test="gate-workspace_delta_sync"]').text()).toContain(i18n.global.t('autoSwitch.off'))
    expect(wrapper.get('[data-test="gate-handoff_summary"]').text()).toContain(i18n.global.t('autoSwitch.notConfigured'))
    wrapper.unmount()
  })

  it('tells an AI committee member who can change the mode instead of linking to settings', async () => {
    const wrapper = mountPage('ai_committee')
    await flushPromises()
    expect(wrapper.find('[data-test="auto-switch-settings"]').exists()).toBe(false)
    expect(wrapper.get('[data-test="auto-switch-gates"]').text()).toContain(i18n.global.t('autoSwitch.changeModeAdmin'))
    wrapper.unmount()
  })

  // 空筛选项不进 query；时间范围转成 ISO 字符串（同审计日志页）。
  it('sends only the chosen filters', async () => {
    const wrapper = mountPage()
    await flushPromises()
    expect(autoSwitch.list).toHaveBeenLastCalledWith({ page: 1, per_page: 50 })
    const vm = wrapper.vm as unknown as Vm
    vm.paged.filters.bot_id = 'b1'
    vm.paged.filters.outcome = 'failed'
    vm.paged.filters.trigger = 'manual_evacuate'
    vm.range = [new Date('2026-09-01T00:00:00Z'), new Date('2026-09-10T00:00:00Z')]
    await flushPromises()
    await wrapper.get('[data-test="search"]').trigger('click')
    await flushPromises()
    expect(autoSwitch.list).toHaveBeenLastCalledWith({ page: 1, per_page: 50, bot_id: 'b1', outcome: 'failed', trigger: 'manual_evacuate', since: '2026-09-01T00:00:00.000Z', until: '2026-09-10T00:00:00.000Z' })
    await wrapper.get('[data-test="reset"]').trigger('click')
    await flushPromises()
    expect(autoSwitch.list).toHaveBeenLastCalledWith({ page: 1, per_page: 50 })
    wrapper.unmount()
  })

  it('expands a row to show the ranked plan stored with it', async () => {
    const wrapper = mountPage()
    await flushPromises()
    expect(wrapper.find('[data-test="auto-switch-plan"]').exists()).toBe(false)
    // 最后一行（只记录的那条）带着当时排好的两个候选。
    await wrapper.findAll('.el-table__expand-icon')[2].trigger('click')
    await flushPromises()
    const plan = wrapper.get('[data-test="auto-switch-plan"]')
    const lines = plan.findAll('[data-test="plan-candidate"]').map(tr => tr.text())
    expect(lines).toHaveLength(2)
    expect(lines[0]).toContain(i18n.global.t('autoSwitch.tiers.1'))
    expect(lines[0]).toContain('node-1 / claude · 席位 aaaaaaaaaaaa · b@example.com')
    expect(lines[0]).toContain('20%')
    expect(lines[1]).toContain(i18n.global.t('autoSwitch.tiers.5'))
    expect(lines[1]).toContain('node-2 / codex · c@example.com')
    expect(lines[1]).toContain(i18n.global.t('autoSwitch.lossy'))
    expect(lines[1]).toContain(i18n.global.t('autoSwitch.needsProbe'))
    // 切换作业的结论（这里是手动迁出）不存方案，只说当时有几个候选。
    await wrapper.findAll('.el-table__expand-icon')[0].trigger('click')
    await flushPromises()
    const job = wrapper.findAll('[data-test="auto-switch-plan"]')[0]
    expect(job.text()).toContain(i18n.global.t('autoSwitch.planHint', { n: 3 }))
    expect(job.text()).toContain(i18n.global.t('autoSwitch.noPlan'))
    expect(job.findAll('[data-test="plan-candidate"]')).toHaveLength(0)
    wrapper.unmount()
  })

  it('explains an empty list, differently when the platform mode is off', async () => {
    vi.mocked(autoSwitch.list).mockResolvedValue({ items: [], total: 0, page: 1, per_page: 50 })
    let wrapper = mountPage()
    await flushPromises()
    expect(wrapper.text()).toContain(i18n.global.t('autoSwitch.empty'))
    wrapper.unmount()
    vi.mocked(autoSwitch.gates).mockResolvedValue({ ...gates, auto_switch_mode: 'off' } as never)
    wrapper = mountPage()
    await flushPromises()
    expect(wrapper.text()).toContain(i18n.global.t('autoSwitch.emptyOff'))
    expect(wrapper.text()).not.toContain(i18n.global.t('autoSwitch.empty'))
    // 筛选没命中时说的是筛选，不是档位。
    ;(wrapper.vm as unknown as Vm).paged.filters.outcome = 'failed'
    await flushPromises()
    expect(wrapper.text()).toContain(i18n.global.t('autoSwitch.emptyFiltered'))
    wrapper.unmount()
    // 开关读不到（旧服务端）：列表照常，只是顶上那一栏不显示。
    vi.mocked(autoSwitch.gates).mockRejectedValue(new Error('404'))
    wrapper = mountPage()
    await flushPromises()
    expect(wrapper.find('[data-test="auto-switch-gates"]').exists()).toBe(false)
    expect(wrapper.text()).toContain(i18n.global.t('autoSwitch.empty'))
    wrapper.unmount()
  })
})
```

`web/tests/AdminLayout.spec.ts` 加一条：

在 `web/tests/AdminLayout.spec.ts` 里，把

```ts
    expect(entry?.roles).toEqual(['ai_committee', 'platform_admin'])
  })

  it('lists My WeCom next to My Feishu for every signed-in user', () => {
    const labels = mountAs('member').findAll('.el-menu-item').map((el) => el.text())
    const feishu = labels.indexOf(i18n.global.t('menu.myFeishu'))
```

改成：

```ts
    expect(entry?.roles).toEqual(['ai_committee', 'platform_admin'])
  })

  // 自动切换记录紧跟在运行时管理后面，只给能读记录的两种角色。
  it('lists the automatic switching log after runtime management for managers only', () => {
    const label = i18n.global.t('menu.autoSwitch')
    for (const role of ['ai_committee', 'platform_admin']) {
      const labels = mountAs(role).findAll('.el-menu-item').map((el) => el.text())
      const runtimes = labels.indexOf(i18n.global.t('menu.relays'))
      expect(runtimes).toBeGreaterThanOrEqual(0)
      expect(labels[runtimes + 1]).toBe(label)
    }
    expect(mountAs('member').text()).not.toContain(label)
    expect(mountAs('team_lead').text()).not.toContain(label)
    const entry = MENU.find((m) => m.key === 'autoSwitch')
    expect(entry?.path).toBe('/auto-switch')
    expect(entry?.roles).toEqual(['ai_committee', 'platform_admin'])
  })

  it('lists My WeCom next to My Feishu for every signed-in user', () => {
    const labels = mountAs('member').findAll('.el-menu-item').map((el) => el.text())
    const feishu = labels.indexOf(i18n.global.t('menu.myFeishu'))
```

- [ ] **Step 2: 跑测试确认失败**

Run: `cd web && npx vitest run tests/AutoSwitchEventsView.spec.ts tests/AdminLayout.spec.ts; cd ..`
Expected: `AutoSwitchEventsView.spec.ts` 整个文件失败（`Failed to resolve import "@/api/autoSwitch"`：新建的接口封装与页面还不存在，规则 23）；`AdminLayout.spec.ts` 新加的那条 FAIL（`expected '平台运行状态' to be 'menu.autoSwitch'`：「运行时管理」后面还不是这一项），其余 5 条 PASS。

- [ ] **Step 3: 接口封装**

新建 `web/src/api/autoSwitch.ts`：

```ts
import { call, http } from './client'
import type { AutoSwitchMode, Page } from './types'

export type AutoSwitchOutcome = 'observed' | 'switched' | 'waiting' | 'failed' | 'skipped'
export type AutoSwitchTrigger = 'pre_turn' | 'limit_hit' | 'manual_evacuate'
/** 方案里的一个候选：记录的 detail.plan 里按先后排着，第一个就是当时选中的。 */
export interface AutoSwitchCandidate {
  tier: number; kind: 'seat' | 'relay'; node_name: string; provider: string; seat_id: string | null
  account: string; capacity: 'ok' | 'tight' | 'unknown' | 'exhausted'; used: number | null
  lossy: boolean; needs_probe: boolean; bound?: number; until?: string | null; rebind?: boolean
}
/** 自动切换的一次决定（额度用完时平台自己换的，或管理员迁出节点时换的）。 */
export interface AutoSwitchEvent {
  id: number; created_at: string; bot_id: string; bot_key: string | null; bot_name: string | null
  trigger: AutoSwitchTrigger; mode: 'observe' | 'on'
  from_runtime: string | null; from_seat_id: string | null; from_account: string | null
  /** 选中的候选属于哪一层（1～5）；没有可选的为 null。 */
  tier: number | null; kind: 'seat' | 'relay' | null
  target_runtime: string | null; target_seat_id: string | null; target_account: string | null
  outcome: AutoSwitchOutcome; lossy: boolean; duration_ms: number | null
  detail: { plan?: AutoSwitchCandidate[]; candidates?: number; [key: string]: unknown }
  error: string | null; resume_at: string | null
}
/** 自动切换相关的几个开关此刻的状态（只读）。 */
export interface AutoSwitchGates {
  auto_switch_mode: AutoSwitchMode
  session_state_mirror: 'off' | 'on'; workspace_delta_sync: 'off' | 'on'; workspace_env_carry: 'off' | 'on'
  /** 部署是否配了跨底座接续摘要用的模型。 */
  handoff_summary: boolean
}
type Query = Record<string, string | number | boolean | undefined | null>
const base = '/api/admin/auto-switch-events'
export const autoSwitch = {
  list: (params: Query) => call<Page<AutoSwitchEvent>>(http.get(base, { params })),
  gates: () => call<AutoSwitchGates>(http.get(`${base}/gates`)),
}
```

- [ ] **Step 4: 文案**

三种语言的全部新文案（含任务 7、8 用的 `evacuate`、`preview` 两组）：

新建 `web/src/i18n/autoSwitch.ts`：

```ts
// 自动切换记录页（顶层各键）、迁出节点对话框（evacuate）、换运行时预检的补充说明（preview）的文案。
export const autoSwitchZh = {
  title: '自动切换记录', intro: '运行时账号的额度用完时，平台把 AI 员工换到了哪、结果如何；全平台档位为「只记录」时，记的是此刻会换到哪。管理员迁出节点的结果也记在这里。「底座」指 AI 的种类（Claude、Codex 等）：同底座是换到同一种 AI 的别的实例，跨底座是换到另一种 AI，模型会变。记录保留 90 天，个人助理的不在此列。', mode: '全平台档位', modeHint: { off: '额度用完时不自动换，也不记录，照旧发切换卡片。', observe: '不动手，只记下会换到哪：打开之前用来核对决定是否合理。', on: '额度用完时平台自己换运行时。' }, changeMode: '去平台设置修改', changeModeAdmin: '由平台管理员在平台设置里修改', gates: { session_state_mirror: '会话状态镜像', workspace_delta_sync: '跨存储增量同步', workspace_env_carry: '依赖目录跟着走', handoff_summary: '跨底座接续摘要' }, on: '开', off: '关', configured: '已配置', notConfigured: '未配置', gatesHint: '这几项只在这里显示。前三项用命令行 coreman settings set 设置项=on 或设置接口修改，默认都关；接续摘要的模型在部署的环境变量里配置。', bot: 'AI 员工', outcome: '结果', trigger: '原因', tier: '层', fromTo: '从 → 到', to: '换到', duration: '耗时', note: '说明', seat: '席位 {id}', noTarget: '没有可换的', resumeAt: '预计 {time} 恢复', lossy: '有损', rebind: '只改绑定', needsProbe: '先读额度', triggers: { pre_turn: '开轮前', limit_hit: '轮中撞限', manual_evacuate: '手动迁出' }, outcomes: { observed: '只记录', switched: '已切换', waiting: '等额度恢复', failed: '失败', skipped: '跳过' }, tiers: { 1: '换席位', 2: '同底座', 3: '同底座跨存储', 4: '跨底座', 5: '跨底座跨存储' }, plan: '方案', planHint: '当时排出的候选共 {n} 个，按先后顺序（最多保留前 20 个）：', noPlan: '这条记录没有保存候选：当时没有可换的，或它是切换作业的结论。', capacityTitle: '余量', capacity: { ok: '有余量', tight: '紧张', unknown: '不知道', exhausted: '已用完' }, bound: '已绑员工', flags: '备注', empty: '还没有自动切换记录。', emptyOff: '全平台档位是「关」：额度用完时不自动换，也不记录。改成「只记录」之后，这里会记下平台会把员工换到哪。', emptyFiltered: '没有符合筛选条件的记录。',
  evacuate: { action: '迁出', title: '迁出员工 · {name}', hint: '给这台运行时上的每位 AI 员工挑一个别的节点上的运行时，各排一个切换作业（和手动切换是同一个流程：等手上这一轮结束再搬；同一台运行时的作业一个一个做，换完之后原运行时上不留这位员工的会话和任务）。这是手动操作，不看全平台自动切换的档位，也不看员工自己的「额度用完时自动换运行时」设置。下面先列出每位员工会换到哪，确认之前不改任何东西。', scope: '范围', allProviders: '这台运行时上的全部 AI', from: '现在在', confirm: '迁出 {n} 位员工', queued: '已为 {n} 位员工排了切换作业', noneQueued: '没有排上任何切换作业，原因见列表', doneHint: '切换作业已排队，一个一个做，员工会陆续换过去；轮到之前员工照常在原运行时上工作。进度和结果看自动切换记录。', viewLog: '查看这次迁出的记录', crossBackend: '允许换到另一种 AI', crossBackendHint: '默认只换到同一种 AI 的运行时。勾选后，同一种 AI 没有可去之处的员工会换到另一种 AI：模型会变，原来的会话带不过去。', crossOnly: '{n} 位员工只有另一种 AI 的运行时可去，这次不迁。要迁它们请勾选「允许换到另一种 AI」。', leftBehind: '已经换到别处的员工在这台运行时上还留着 {sessions} 个没接过去的会话、{runs} 个在跑的后台任务（都是上限）。停掉这台运行时之后，这些会话的下一轮退回带对话原文续接，后台任务中断。', lossyWarning: '其中 {n} 位只能换到另一种 AI：模型会变，原来的会话带不过去（首轮带上之前的对话）。', assistants: '另有 {n} 个个人助理不随迁出移动：只有所有者本人能给它换运行时。', empty: '这台运行时上没有要迁的 AI 员工。', status: { planned: '会换到', queued: '已排队', no_candidate: '没有可去的运行时', skipped: '跳过', denied: '被规则挡下', failed: '失败' } },
  preview: { tier: '第 {n} 层 · {name}：{detail}', tierDetail: { 2: '同一种 AI，目标看得到同一份工作目录，不用搬文件。', 3: '同一种 AI，目标是另一份存储，要把工作目录搬过去。', 4: '另一种 AI，同一份工作目录；模型会变，原来的会话带不过去。', 5: '另一种 AI，另一份存储；要把工作目录搬过去，模型会变，原来的会话带不过去。' }, sessionsNote: '还在有效期内的会话（按当前状态预计，实际以切换时为准）：{parts}。', sessions: { native: '{n} 个原生续聊', summary: '{n} 个换新会话、首轮带接续摘要', text: '{n} 个换新会话、首轮带最近的对话原文' }, separator: '，' },
}
export const autoSwitchEn = {
  title: 'Automatic switching log', intro: 'Where the platform moved AI employees when a runtime account ran out of quota, and how it went. With the platform mode at "Record only" it logs where it would have switched. Results of evacuating a node are logged here too. A "backend" is the kind of AI (Claude, Codex and so on): same backend means another instance of the same AI, another backend means a different AI and a different model. Records are kept for 90 days; personal assistants are not listed.', mode: 'Platform mode', modeHint: { off: 'Nothing is switched or logged when quota runs out; the switch card is sent as before.', observe: 'Nothing is changed; only the would-be target is logged, so decisions can be reviewed before turning it on.', on: 'The platform switches runtimes by itself when quota runs out.' }, changeMode: 'Change in platform settings', changeModeAdmin: 'Changed by a platform admin in platform settings', gates: { session_state_mirror: 'Session state mirror', workspace_delta_sync: 'Incremental sync across storage', workspace_env_carry: 'Dependencies follow', handoff_summary: 'Handoff summary across backends' }, on: 'on', off: 'off', configured: 'configured', notConfigured: 'not configured', gatesHint: 'These are shown here only. The first three are changed with coreman settings set KEY=on or the settings API and are off by default; the handoff summary model is configured in the deployment environment.', bot: 'AI employee', outcome: 'Outcome', trigger: 'Trigger', tier: 'Tier', fromTo: 'From → to', to: 'Target', duration: 'Duration', note: 'Note', seat: 'seat {id}', noTarget: 'no target available', resumeAt: 'expected back at {time}', lossy: 'lossy', rebind: 'rebind only', needsProbe: 'read quota first', triggers: { pre_turn: 'Before a turn', limit_hit: 'Limit hit mid-turn', manual_evacuate: 'Manual evacuation' }, outcomes: { observed: 'Recorded only', switched: 'Switched', waiting: 'Waiting for quota', failed: 'Failed', skipped: 'Skipped' }, tiers: { 1: 'Seat switch', 2: 'Same backend', 3: 'Same backend, other storage', 4: 'Other backend', 5: 'Other backend, other storage' }, plan: 'Plan', planHint: '{n} candidates were ranked at the time, in this order (the first 20 are kept):', noPlan: 'No candidates were stored with this record: there was none, or it is the result of a switch job.', capacityTitle: 'Capacity', capacity: { ok: 'available', tight: 'tight', unknown: 'unknown', exhausted: 'exhausted' }, bound: 'Employees bound', flags: 'Notes', empty: 'No automatic switching records yet.', emptyOff: 'The platform mode is "Off": nothing is switched or logged when quota runs out. Set it to "Record only" to log where the platform would move employees.', emptyFiltered: 'No records match the filters.',
  evacuate: { action: 'Evacuate', title: 'Evacuate employees · {name}', hint: 'Picks a runtime on another node for every AI employee on this runtime and queues one switch job each (the same flow as a manual switch: it waits for the running turn before moving; jobs of one runtime run one at a time, and nothing of the employee stays behind on the old runtime). This is a manual action: it ignores the platform switching mode and each employee\'s own "Switch runtimes when quota runs out" setting. The list below shows where each employee would go; nothing changes until you confirm.', scope: 'Scope', allProviders: 'Every AI on this runtime', from: 'Now on', confirm: 'Evacuate {n} employees', queued: 'Queued switch jobs for {n} employees', noneQueued: 'No switch job was queued; see the list for the reasons', doneHint: 'Switch jobs are queued and run one at a time; until its turn comes an employee keeps working on the old runtime. Follow progress and results in the automatic switching log.', viewLog: 'View the records of this evacuation', crossBackend: 'Allow moving to another AI', crossBackendHint: 'By default employees only move to runtimes of the same AI. When checked, employees with nowhere to go on the same AI move to another AI: the model changes and their sessions cannot follow.', crossOnly: '{n} employees can only go to a runtime of another AI and are left where they are. Check "Allow moving to another AI" to move them.', leftBehind: 'Employees that already moved elsewhere still keep up to {sessions} sessions that were not brought over and up to {runs} running background tasks on this runtime. Once this runtime stops, those sessions fall back to continuing from the conversation text and the background tasks are interrupted.', lossyWarning: '{n} of them can only move to another AI: the model changes and their sessions cannot follow (the first turn carries the earlier conversation).', assistants: '{n} personal assistants stay where they are: only the owner can switch a personal assistant.', empty: 'No AI employee on this runtime needs to move.', status: { planned: 'Would move to', queued: 'Queued', no_candidate: 'No runtime available', skipped: 'Skipped', denied: 'Refused by policy', failed: 'Failed' } },
  preview: { tier: 'Tier {n} · {name}: {detail}', tierDetail: { 2: 'Same AI, and the target sees the same workspace: no files are moved.', 3: 'Same AI on other storage: the workspace is copied over.', 4: 'Another AI on the same workspace: the model changes and existing sessions cannot follow.', 5: 'Another AI on other storage: the workspace is copied over, the model changes and existing sessions cannot follow.' }, sessionsNote: 'Sessions still within their lifetime (an estimate from the current state; the switch itself decides): {parts}.', sessions: { native: '{n} continue natively', summary: '{n} start a new session with a handoff summary in the first turn', text: '{n} start a new session with the recent conversation in the first turn' }, separator: ', ' },
}
export const autoSwitchJa = {
  title: '自動切り替え記録', intro: '実行環境のアカウントの利用枠が尽きたとき、プラットフォームが AI 社員をどこへ切り替えたか、結果はどうだったかの記録です。全体のモードが「記録のみ」の場合は、その時点での切り替え先だけを記録します。管理者がノードから退避させた結果もここに記録されます。「基盤」は AI の種類（Claude、Codex など）を指します。同じ基盤は同じ種類の別インスタンスへ、別の基盤は別の AI への切り替えで、モデルが変わります。記録は 90 日間保持され、個人アシスタントの分は表示されません。', mode: '全体のモード', modeHint: { off: '利用枠が尽きても自動では切り替えず、記録もしません。これまでどおり切り替えカードを送ります。', observe: '何も変えず、切り替え先だけを記録します。オンにする前に判断が妥当か確認するためのものです。', on: '利用枠が尽きるとプラットフォームが自動で実行環境を切り替えます。' }, changeMode: 'プラットフォーム設定で変更', changeModeAdmin: 'プラットフォーム管理者がプラットフォーム設定で変更します', gates: { session_state_mirror: 'セッション状態のミラー', workspace_delta_sync: 'ストレージ間の差分同期', workspace_env_carry: '依存ディレクトリの引き継ぎ', handoff_summary: '別基盤への引き継ぎ要約' }, on: 'オン', off: 'オフ', configured: '設定済み', notConfigured: '未設定', gatesHint: 'これらはここでは表示のみです。最初の 3 つは coreman settings set 設定名=on または設定 API で変更します（既定はすべてオフ）。引き継ぎ要約のモデルはデプロイの環境変数で設定します。', bot: 'AI 社員', outcome: '結果', trigger: 'きっかけ', tier: '階層', fromTo: '切り替え元 → 切り替え先', to: '切り替え先', duration: '所要時間', note: '説明', seat: 'シート {id}', noTarget: '切り替え先なし', resumeAt: '{time} ごろ回復見込み', lossy: 'モデル変更あり', rebind: '割り当てのみ変更', needsProbe: '先に利用枠を確認', triggers: { pre_turn: 'ターン開始前', limit_hit: 'ターン中に上限', manual_evacuate: '手動退避' }, outcomes: { observed: '記録のみ', switched: '切り替え済み', waiting: '利用枠の回復待ち', failed: '失敗', skipped: 'スキップ' }, tiers: { 1: 'シート切り替え', 2: '同じ基盤', 3: '同じ基盤・別ストレージ', 4: '別の基盤', 5: '別の基盤・別ストレージ' }, plan: '候補', planHint: 'その時点の候補は {n} 件です。優先順に表示します（先頭 20 件まで保存）。', noPlan: 'この記録には候補が保存されていません。切り替え先がなかったか、切り替えジョブの結果です。', capacityTitle: '残り', capacity: { ok: '余裕あり', tight: '残りわずか', unknown: '不明', exhausted: '使い切り' }, bound: '割り当て済み', flags: '備考', empty: '自動切り替えの記録はまだありません。', emptyOff: '全体のモードが「オフ」です。利用枠が尽きても自動では切り替えず、記録もしません。「記録のみ」にすると、切り替え先がここに記録されます。', emptyFiltered: '条件に合う記録はありません。',
  evacuate: { action: '退避', title: 'AI 社員を退避 · {name}', hint: 'このランタイム上の AI 社員ごとに、別のノードのランタイムを選んで切り替えジョブを 1 件ずつ登録します（手動の切り替えと同じ流れで、実行中のターンが終わってから移動します。同じランタイムのジョブは 1 件ずつ実行され、切り替え後は元のランタイムにその AI 社員のセッションやタスクは残りません）。手動操作のため、全体の自動切り替えモードや各 AI 社員の「利用枠が尽きたら実行環境を切り替える」設定には左右されません。まず各 AI 社員の切り替え先を表示します。確定するまで何も変更しません。', scope: '対象', allProviders: 'このランタイム上のすべての AI', from: '現在のランタイム', confirm: '{n} 件を退避', queued: '{n} 件の切り替えジョブを登録しました', noneQueued: '切り替えジョブは登録されませんでした。理由は一覧を確認してください', doneHint: '切り替えジョブを登録しました。1 件ずつ実行され、順番が来るまでは元のランタイムで通常どおり動作します。進み具合と結果は自動切り替え記録で確認できます。', viewLog: '今回の退避の記録を見る', crossBackend: '別の AI への切り替えを許可', crossBackendHint: '既定では同じ種類の AI のランタイムにだけ切り替えます。チェックすると、同じ種類の AI に切り替え先がない AI 社員は別の AI に切り替わります。モデルが変わり、元のセッションは引き継げません。', crossOnly: '{n} 件は別の AI のランタイムにしか切り替えられないため、今回は退避しません。退避するには「別の AI への切り替えを許可」をチェックしてください。', leftBehind: 'すでに別の場所へ切り替えた AI 社員のうち、このランタイムにはまだ引き継がれていないセッションが最大 {sessions} 件、実行中のバックグラウンドタスクが最大 {runs} 件残っています。このランタイムを停止すると、これらのセッションは次のターンで会話本文からの引き継ぎに戻り、バックグラウンドタスクは中断されます。', lossyWarning: 'うち {n} 件は別の AI にしか切り替えられません。モデルが変わり、元のセッションは引き継げません（最初のターンにこれまでの会話を添えます）。', assistants: 'ほかに {n} 件の個人アシスタントがあり、退避の対象外です。実行環境を切り替えられるのは所有者本人だけです。', empty: 'このランタイムには退避する AI 社員がいません。', status: { planned: '切り替え予定', queued: '登録済み', no_candidate: '切り替え先なし', skipped: 'スキップ', denied: 'ルールにより不可', failed: '失敗' } },
  preview: { tier: '第 {n} 階層 · {name}：{detail}', tierDetail: { 2: '同じ種類の AI で、切り替え先から同じ作業ディレクトリが見えます。ファイルの移動はありません。', 3: '同じ種類の AI で、切り替え先は別のストレージです。作業ディレクトリを移します。', 4: '別の AI で、同じ作業ディレクトリです。モデルが変わり、元のセッションは引き継げません。', 5: '別の AI で、別のストレージです。作業ディレクトリを移し、モデルが変わり、元のセッションは引き継げません。' }, sessionsNote: '有効期間内のセッション（現在の状態からの見込みで、実際は切り替え時に決まります）：{parts}。', sessions: { native: '{n} 件はそのまま継続', summary: '{n} 件は新しいセッションで、最初のターンに引き継ぎ要約を添付', text: '{n} 件は新しいセッションで、最初のターンに直近の会話を添付' }, separator: '、' },
}
```

挂进 `web/src/i18n/index.ts`（导入一行；`createI18n` 那一整行里，三种语言各在 `knowledge: …` 之后加一项 `autoSwitch: …`。这一行很长，下面整行给出）：

在 `web/src/i18n/index.ts` 里，把

```ts
import { knowledgeZh, knowledgeEn, knowledgeJa } from './knowledge'

```

改成：

```ts
import { knowledgeZh, knowledgeEn, knowledgeJa } from './knowledge'
import { autoSwitchZh, autoSwitchEn, autoSwitchJa } from './autoSwitch'

```

在 `web/src/i18n/index.ts` 里，把

```ts

export const i18n = createI18n({ legacy: false, locale: saved(), fallbackLocale: 'zh', messages: { zh: { ...zh, workspaceFiles: workspaceFilesZh, collaboration: collaborationZh, apiAccess: apiAccessZh, apiTasksGuide: apiTasksGuideZh, skillEditor: skillEditorZh, assistant: assistantZh, knowledge: knowledgeZh }, ja: { ...ja, workspaceFiles: workspaceFilesEn, collaboration: collaborationJa, apiAccess: apiAccessJa, apiTasksGuide: apiTasksGuideJa, skillEditor: skillEditorJa, assistant: assistantJa, knowledge: knowledgeJa }, en: { ...en, workspaceFiles: workspaceFilesEn, collaboration: collaborationEn, apiAccess: apiAccessEn, apiTasksGuide: apiTasksGuideEn, skillEditor: skillEditorEn, assistant: assistantEn, knowledge: knowledgeEn } } })

```

改成：

```ts

export const i18n = createI18n({ legacy: false, locale: saved(), fallbackLocale: 'zh', messages: { zh: { ...zh, workspaceFiles: workspaceFilesZh, collaboration: collaborationZh, apiAccess: apiAccessZh, apiTasksGuide: apiTasksGuideZh, skillEditor: skillEditorZh, assistant: assistantZh, knowledge: knowledgeZh, autoSwitch: autoSwitchZh }, ja: { ...ja, workspaceFiles: workspaceFilesEn, collaboration: collaborationJa, apiAccess: apiAccessJa, apiTasksGuide: apiTasksGuideJa, skillEditor: skillEditorJa, assistant: assistantJa, knowledge: knowledgeJa, autoSwitch: autoSwitchJa }, en: { ...en, workspaceFiles: workspaceFilesEn, collaboration: collaborationEn, apiAccess: apiAccessEn, apiTasksGuide: apiTasksGuideEn, skillEditor: skillEditorEn, assistant: assistantEn, knowledge: knowledgeEn, autoSwitch: autoSwitchEn } } })

```

菜单名，三个文件的 `menu` 里在 `relays` 之后各加一项：

在 `web/src/i18n/zh.ts` 里，把

```ts
    home: '工作台', bots: 'AI 员工', relays: '运行时管理', users: '团队与用户', apps: '平台应用',
```

改成：

```ts
    home: '工作台', bots: 'AI 员工', relays: '运行时管理', autoSwitch: '自动切换记录', users: '团队与用户', apps: '平台应用',
```

在 `web/src/i18n/ja.ts` 里，把

```ts
    home: 'ワークスペース', bots: 'AI スタッフ', relays: 'ランタイム管理', users: 'チームとユーザー', apps: 'プラットフォームアプリ',
```

改成：

```ts
    home: 'ワークスペース', bots: 'AI スタッフ', relays: 'ランタイム管理', autoSwitch: '自動切り替え記録', users: 'チームとユーザー', apps: 'プラットフォームアプリ',
```

在 `web/src/i18n/en.ts` 里，把

```ts
    myAssistant: "My assistant", assistants: "Personal assistants", knowledge: "Knowledge base", myFeishu: "My Feishu", myWecom: "My WeCom", myCredentials: "My credentials", myApiTokens: "API tokens", skills: 'Skills', skillApprovals: 'Skill approvals', credentials: 'APIs and keys', home: 'Workspace', bots: 'AI employees', relays: 'Runtime management', users: 'Teams and users', apps: 'Platform apps', cron: 'Scheduled tasks', announcements: 'Announcements', batches: "Batch jobs", workTasks: 'Tasks', chatLogs: 'Conversation logs', statistics: 'Usage statistics', approvals: 'Approvals', systems: 'Business systems', runtime: 'Platform status', audit: 'Audit logs', settings: 'Settings' },
```

改成：

```ts
    myAssistant: "My assistant", assistants: "Personal assistants", knowledge: "Knowledge base", myFeishu: "My Feishu", myWecom: "My WeCom", myCredentials: "My credentials", myApiTokens: "API tokens", skills: 'Skills', skillApprovals: 'Skill approvals', credentials: 'APIs and keys', home: 'Workspace', bots: 'AI employees', relays: 'Runtime management', autoSwitch: 'Automatic switching log', users: 'Teams and users', apps: 'Platform apps', cron: 'Scheduled tasks', announcements: 'Announcements', batches: "Batch jobs", workTasks: 'Tasks', chatLogs: 'Conversation logs', statistics: 'Usage statistics', approvals: 'Approvals', systems: 'Business systems', runtime: 'Platform status', audit: 'Audit logs', settings: 'Settings' },
```

- [ ] **Step 5: 页面**

新建 `web/src/views/AutoSwitchEventsView.vue`：

```vue
<script setup lang="ts">
import LoadState from '@/components/LoadState.vue'
import { computed, onMounted, ref, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import { bots as botsApi } from '@/api/admin'
import { autoSwitch, type AutoSwitchCandidate, type AutoSwitchEvent, type AutoSwitchGates } from '@/api/autoSwitch'
import type { BotOut } from '@/api/types'
import { usePaged } from '@/composables/usePaged'
import { useAuthStore } from '@/stores/auth'
import { formatDateTime } from '@/utils/format'

/** 自动切换记录：额度用完时平台把员工换到了哪（或「只记录」时会换到哪），以及管理员迁出节点的结果。 */
const { t } = useI18n()
const auth = useAuthStore()

// 与 coreman/core/db/models/relay.py 的 AUTO_SWITCH_OUTCOMES / AUTO_SWITCH_TRIGGERS 一一对应。
const OUTCOMES = ['observed', 'switched', 'waiting', 'failed', 'skipped'] as const
const TRIGGERS = ['pre_turn', 'limit_hit', 'manual_evacuate'] as const
// 另外三个开关：只能用设置接口或命令行改，这里只显示。
const GATES = ['session_state_mirror', 'workspace_delta_sync', 'workspace_env_carry'] as const

type Filters = { bot_id: string | null; outcome: string; trigger: string; since: string | null; until: string | null }

/** 空筛选项不进 query（同 AuditLogsView）。 */
function clean(q: Record<string, unknown>): Record<string, string | number | boolean> {
  return Object.fromEntries(
    Object.entries(q).filter(([, v]) => v !== '' && v !== null && v !== undefined),
  ) as Record<string, string | number | boolean>
}

const paged = usePaged<AutoSwitchEvent, Filters>((q) => autoSwitch.list(clean(q)), {
  bot_id: null,
  outcome: '',
  trigger: '',
  since: null,
  until: null,
})
const gates = ref<AutoSwitchGates | null>(null)
const botList = ref<BotOut[]>([])
/** 档位在平台设置里改，那一页只有平台管理员进得去。 */
const canEditMode = computed(() => auth.user?.role === 'platform_admin')
const modeType = computed(() => ({ on: 'success', observe: 'warning', off: 'info' } as const)[gates.value?.auto_switch_mode ?? 'observe'])
const filtered = computed(() => Object.values(paged.filters).some(v => v !== '' && v !== null))
/** 一条都没有时说明原因：筛选没命中、档位关着（不会有记录）、或者只是还没发生过。 */
const emptyText = computed(() => {
  if (filtered.value) return t('autoSwitch.emptyFiltered')
  return gates.value?.auto_switch_mode === 'off' ? t('autoSwitch.emptyOff') : t('autoSwitch.empty')
})

// el-date-picker 的 v-model 是 Date[]，后端要 ISO 字符串，中间过一层（同 AuditLogsView）。
const range = ref<[Date, Date] | null>(paged.filters.since && paged.filters.until ? [new Date(paged.filters.since), new Date(paged.filters.until)] : null)
watch(() => [paged.filters.since, paged.filters.until], ([since, until]) => {
  const next = since && until && Number.isFinite(Date.parse(since)) && Number.isFinite(Date.parse(until)) ? [new Date(since), new Date(until)] as [Date, Date] : null
  if (JSON.stringify(range.value) !== JSON.stringify(next)) range.value = next
})
watch(range, (v) => {
  paged.filters.since = v?.[0] ? v[0].toISOString() : null
  paged.filters.until = v?.[1] ? v[1].toISOString() : null
})

// el-table-column 会先拿 `{ row: {} }` 空跑一次 default 插槽：列上的翻译一律过这几个守卫。
function triggerLabel(trigger: string | undefined): string {
  return trigger ? t(`autoSwitch.triggers.${trigger}`) : '—'
}
function outcomeLabel(outcome: string | undefined): string {
  return outcome ? t(`autoSwitch.outcomes.${outcome}`) : '—'
}
function tierLabel(tier: number | null | undefined): string {
  return tier ? t(`autoSwitch.tiers.${tier}`) : '—'
}
const OUTCOME_TYPES = { observed: 'info', switched: 'success', waiting: 'warning', failed: 'danger', skipped: 'info' } as const
function outcomeType(outcome: string | undefined) {
  return OUTCOME_TYPES[outcome as keyof typeof OUTCOME_TYPES] ?? 'info'
}
/** 记录里的一头：运行时、席位、账号，有哪样写哪样。 */
function side(runtime: string | null | undefined, seat: string | null | undefined, account: string | null | undefined): string {
  return [runtime, seat ? t('autoSwitch.seat', { id: seat }) : '', account].filter(Boolean).join(' · ') || '—'
}
function sourceOf(row: AutoSwitchEvent): string {
  return side(row.from_runtime, row.from_seat_id, row.from_account)
}
function targetOf(row: AutoSwitchEvent): string {
  if (row.tier == null) return t('autoSwitch.noTarget')
  return side(row.target_runtime, row.kind === 'seat' ? row.target_seat_id : null, row.target_account)
}
function durationOf(row: AutoSwitchEvent): string {
  return row.duration_ms == null ? '—' : `${(row.duration_ms / 1000).toFixed(1)}s`
}
/** 说明：失败或跳过的原因；在等额度的写预计恢复时间。 */
function noteOf(row: AutoSwitchEvent): string {
  const parts = [row.error ?? '']
  if (row.resume_at) parts.push(t('autoSwitch.resumeAt', { time: formatDateTime(row.resume_at) }))
  return parts.filter(Boolean).join(' · ') || '—'
}
function planOf(row: AutoSwitchEvent): AutoSwitchCandidate[] {
  return row.detail?.plan ?? []
}
/** 当时排出了几个候选：切换作业的结论不存方案，只记着排作业时的个数。 */
function candidateCount(row: AutoSwitchEvent): number {
  const atDecision = row.detail?.candidates_at_decision
  return typeof atDecision === 'number' ? atDecision : (row.detail?.candidates ?? planOf(row).length)
}
function candidateTarget(c: AutoSwitchCandidate): string {
  return side(`${c.node_name} / ${c.provider}`, c.kind === 'seat' ? c.seat_id : null, c.account)
}
function capacityLabel(c: AutoSwitchCandidate): string {
  const label = t(`autoSwitch.capacity.${c.capacity}`)
  return c.used == null ? label : `${label} · ${Math.round(c.used)}%`
}

function search() {
  paged.page.value = 1
  paged.load()
}
function resetFilters() {
  paged.reset()
  range.value = null
  paged.load()
}
function onPageChange(p: number) {
  paged.page.value = p
  paged.load()
}
function onSizeChange(size: number) {
  paged.perPage.value = size
  paged.page.value = 1
  paged.load()
}

onMounted(async () => {
  paged.load()
  // 开关与员工下拉各自加载：哪个失败都不影响列表。
  try { gates.value = await autoSwitch.gates() } catch { /* 顶上那一栏不显示 */ }
  try { botList.value = (await botsApi.list({ scope: 'all', per_page: 200 })).items } catch { /* 仍可不按员工筛选 */ }
})

defineExpose({ paged, range })
</script>

<template>
  <div class="auto-switch-view">
    <div class="page-header cm-page-header">
      <h2>{{ t('autoSwitch.title') }}</h2>
      <p class="cm-page-intro">
        {{ t('autoSwitch.intro') }}
      </p>
    </div>

    <section
      v-if="gates"
      class="gates"
      data-test="auto-switch-gates"
    >
      <div class="gate-mode">
        <span>{{ t('autoSwitch.mode') }}</span>
        <el-tag
          :type="modeType"
          size="large"
          effect="dark"
          data-test="auto-switch-current-mode"
        >
          {{ t(`settings.autoSwitchModes.${gates.auto_switch_mode}`) }}
        </el-tag>
        <span class="muted">{{ t(`autoSwitch.modeHint.${gates.auto_switch_mode}`) }}</span>
        <router-link
          v-if="canEditMode"
          to="/settings"
          data-test="auto-switch-settings"
        >
          {{ t('autoSwitch.changeMode') }}
        </router-link>
        <span
          v-else
          class="muted"
        >{{ t('autoSwitch.changeModeAdmin') }}</span>
      </div>
      <div class="gate-others">
        <el-tag
          v-for="key in GATES"
          :key="key"
          :type="gates[key] === 'on' ? 'success' : 'info'"
          :data-test="'gate-' + key"
        >
          {{ t(`autoSwitch.gates.${key}`) }}：{{ t(gates[key] === 'on' ? 'autoSwitch.on' : 'autoSwitch.off') }}
        </el-tag>
        <el-tag
          :type="gates.handoff_summary ? 'success' : 'info'"
          data-test="gate-handoff_summary"
        >
          {{ t('autoSwitch.gates.handoff_summary') }}：{{ t(gates.handoff_summary ? 'autoSwitch.configured' : 'autoSwitch.notConfigured') }}
        </el-tag>
      </div>
      <p class="muted">
        {{ t('autoSwitch.gatesHint') }}
      </p>
    </section>

    <el-form
      :inline="true"
      @submit.prevent
    >
      <el-form-item
        :label="t('autoSwitch.bot')"
        data-test="filter-bot"
      >
        <el-select
          v-model="paged.filters.bot_id"
          filterable
          clearable
          style="width: 200px"
        >
          <el-option
            v-for="b in botList"
            :key="b.id"
            :label="b.name"
            :value="b.id"
          />
        </el-select>
      </el-form-item>
      <el-form-item
        :label="t('autoSwitch.outcome')"
        data-test="filter-outcome"
      >
        <el-select
          v-model="paged.filters.outcome"
          clearable
          style="width: 150px"
        >
          <el-option
            v-for="o in OUTCOMES"
            :key="o"
            :label="t(`autoSwitch.outcomes.${o}`)"
            :value="o"
          />
        </el-select>
      </el-form-item>
      <el-form-item
        :label="t('autoSwitch.trigger')"
        data-test="filter-trigger"
      >
        <el-select
          v-model="paged.filters.trigger"
          clearable
          style="width: 150px"
        >
          <el-option
            v-for="g in TRIGGERS"
            :key="g"
            :label="t(`autoSwitch.triggers.${g}`)"
            :value="g"
          />
        </el-select>
      </el-form-item>
      <el-form-item
        :label="t('audit.timeRange')"
        data-test="filter-range"
      >
        <el-date-picker
          v-model="range"
          type="datetimerange"
          unlink-panels
          :start-placeholder="t('audit.since')"
          :end-placeholder="t('audit.until')"
        />
      </el-form-item>
      <el-form-item>
        <el-button
          type="primary"
          data-test="search"
          @click="search"
        >
          {{ t('common.search') }}
        </el-button>
        <el-button
          data-test="reset"
          @click="resetFilters"
        >
          {{ t('common.reset') }}
        </el-button>
      </el-form-item>
    </el-form>

    <LoadState
      :error="paged.error.value"
      @retry="paged.load"
    />
    <el-table
      v-loading="paged.loading.value"
      :data="paged.items.value"
      row-key="id"
      :empty-text="emptyText"
    >
      <el-table-column
        type="expand"
        :label="t('autoSwitch.plan')"
        width="80"
      >
        <template #default="{ row }: { row: AutoSwitchEvent }">
          <div
            class="plan"
            data-test="auto-switch-plan"
          >
            <p class="muted">
              {{ t('autoSwitch.planHint', { n: candidateCount(row) }) }}
            </p>
            <table v-if="planOf(row).length">
              <thead>
                <tr>
                  <th>#</th>
                  <th>{{ t('autoSwitch.tier') }}</th>
                  <th>{{ t('autoSwitch.to') }}</th>
                  <th>{{ t('autoSwitch.capacityTitle') }}</th>
                  <th>{{ t('autoSwitch.bound') }}</th>
                  <th>{{ t('autoSwitch.flags') }}</th>
                </tr>
              </thead>
              <tbody>
                <tr
                  v-for="(c, i) in planOf(row)"
                  :key="i"
                  data-test="plan-candidate"
                >
                  <td>{{ i + 1 }}</td>
                  <td>{{ tierLabel(c.tier) }}</td>
                  <td>{{ candidateTarget(c) }}</td>
                  <td>{{ capacityLabel(c) }}</td>
                  <td>{{ c.kind === 'relay' ? (c.bound ?? 0) : '—' }}</td>
                  <td>
                    <el-tag
                      v-if="c.lossy"
                      size="small"
                      type="warning"
                    >
                      {{ t('autoSwitch.lossy') }}
                    </el-tag>
                    <el-tag
                      v-if="c.rebind"
                      size="small"
                      type="success"
                    >
                      {{ t('autoSwitch.rebind') }}
                    </el-tag>
                    <el-tag
                      v-if="c.needs_probe"
                      size="small"
                      type="info"
                    >
                      {{ t('autoSwitch.needsProbe') }}
                    </el-tag>
                  </td>
                </tr>
              </tbody>
            </table>
            <span
              v-else
              class="muted"
            >{{ t('autoSwitch.noPlan') }}</span>
          </div>
        </template>
      </el-table-column>
      <el-table-column
        :label="t('audit.time')"
        width="170"
      >
        <template #default="{ row }: { row: AutoSwitchEvent }">
          {{ formatDateTime(row.created_at) }}
        </template>
      </el-table-column>
      <el-table-column
        :label="t('autoSwitch.bot')"
        min-width="120"
      >
        <template #default="{ row }: { row: AutoSwitchEvent }">
          {{ row.bot_name || row.bot_id }}
        </template>
      </el-table-column>
      <el-table-column
        :label="t('autoSwitch.trigger')"
        width="110"
      >
        <template #default="{ row }: { row: AutoSwitchEvent }">
          {{ triggerLabel(row.trigger) }}
        </template>
      </el-table-column>
      <el-table-column
        :label="t('autoSwitch.tier')"
        width="130"
      >
        <template #default="{ row }: { row: AutoSwitchEvent }">
          {{ tierLabel(row.tier) }}
        </template>
      </el-table-column>
      <el-table-column
        :label="t('autoSwitch.fromTo')"
        min-width="280"
      >
        <template #default="{ row }: { row: AutoSwitchEvent }">
          <div>{{ sourceOf(row) }}</div>
          <div>→ {{ targetOf(row) }}</div>
        </template>
      </el-table-column>
      <el-table-column
        :label="t('autoSwitch.outcome')"
        width="130"
      >
        <template #default="{ row }: { row: AutoSwitchEvent }">
          <el-tag
            :type="outcomeType(row.outcome)"
            size="small"
          >
            {{ outcomeLabel(row.outcome) }}
          </el-tag>
          <el-tag
            v-if="row.lossy"
            size="small"
            type="warning"
          >
            {{ t('autoSwitch.lossy') }}
          </el-tag>
        </template>
      </el-table-column>
      <el-table-column
        :label="t('autoSwitch.duration')"
        width="90"
      >
        <template #default="{ row }: { row: AutoSwitchEvent }">
          {{ durationOf(row) }}
        </template>
      </el-table-column>
      <el-table-column
        :label="t('autoSwitch.note')"
        min-width="200"
      >
        <template #default="{ row }: { row: AutoSwitchEvent }">
          {{ noteOf(row) }}
        </template>
      </el-table-column>
    </el-table>

    <el-pagination
      :total="paged.total.value"
      :current-page="paged.page.value"
      :page-size="paged.perPage.value"
      :page-sizes="[20, 50, 100, 200]"
      layout="total, prev, pager, next, sizes"
      @current-change="onPageChange"
      @size-change="onSizeChange"
    />
  </div>
</template>

<style scoped>
.muted { color: var(--el-text-color-secondary); font-size: 12px; }
.gates { margin-bottom: 16px; padding: 12px 16px; border: 1px solid var(--el-border-color-lighter); border-radius: 6px; }
.gate-mode { display: flex; align-items: center; flex-wrap: wrap; gap: 10px; }
.gate-others { display: flex; flex-wrap: wrap; gap: 8px; margin: 10px 0 6px; }
.gates p { margin: 0; }
.plan { padding: 4px 12px 8px; }
.plan table { border-collapse: collapse; font-size: 12px; }
.plan th, .plan td { padding: 4px 12px 4px 0; text-align: left; vertical-align: top; }
.plan p { margin: 0 0 6px; }
</style>
```

- [ ] **Step 6: 菜单与路由**

`web/src/layouts/AdminLayout.vue`（四处：`MENU` 加一项；图标的 import 加一个；`icons` 加 `autoSwitch`；「平台管理」那一组的 `keys` 里在 `'relays'` 之后加 `'autoSwitch'`。图标那两行很长，下面整行给出）：

在 `web/src/layouts/AdminLayout.vue` 里，把

```vue
  { key: 'myCredentials', path: '/my-credentials' },
  { key: 'myApiTokens', path: '/my-api-tokens' },
  { key: 'relays', path: '/runtimes' },
  { key: 'skills', path: '/skills' },
  { key: 'skillApprovals', path: '/skill-approvals', roles: ['ai_committee', 'platform_admin'] },
  { key: 'cron', path: '/cron' },
```

改成：

```vue
  { key: 'myCredentials', path: '/my-credentials' },
  { key: 'myApiTokens', path: '/my-api-tokens' },
  { key: 'relays', path: '/runtimes' },
  { key: 'autoSwitch', path: '/auto-switch', roles: ['ai_committee', 'platform_admin'] },
  { key: 'skills', path: '/skills' },
  { key: 'skillApprovals', path: '/skill-approvals', roles: ['ai_committee', 'platform_admin'] },
  { key: 'cron', path: '/cron' },
```

在 `web/src/layouts/AdminLayout.vue` 里，把

```vue
<script setup lang="ts">
import BrandLogo from '@/components/BrandLogo.vue'
import { computed, ref, watch } from 'vue'
import { Menu as MenuIcon, Close, Grid, User, Collection, Timer, AlarmClock, ChatDotRound, ChatLineRound, DataLine, DocumentChecked, Bell, Monitor, Reading, Setting, Connection, Document, Key, Lock, OfficeBuilding, SwitchButton, Moon, Tickets, Service, Avatar, Operation, MagicStick } from '@element-plus/icons-vue'
import { useI18n } from 'vue-i18n'
import { useRoute, useRouter } from 'vue-router'
import { getLocale, setLocale, type Locale } from '@/i18n'
```

改成：

```vue
<script setup lang="ts">
import BrandLogo from '@/components/BrandLogo.vue'
import { computed, ref, watch } from 'vue'
import { Menu as MenuIcon, Close, Grid, User, Collection, Timer, AlarmClock, ChatDotRound, ChatLineRound, DataLine, DocumentChecked, Bell, Monitor, Reading, Setting, Connection, Document, Key, Lock, OfficeBuilding, SwitchButton, Moon, Tickets, Service, Avatar, Operation, MagicStick, Switch } from '@element-plus/icons-vue'
import { useI18n } from 'vue-i18n'
import { useRoute, useRouter } from 'vue-router'
import { getLocale, setLocale, type Locale } from '@/i18n'
```

在 `web/src/layouts/AdminLayout.vue` 里，把

```vue
const locale = ref<Locale>(getLocale())
const dark = ref(document.documentElement.classList.contains('dark'))
const mobileOpen = ref(false)
const icons: Record<string, typeof Grid> = { myAssistant: Service, assistants: Avatar, knowledge: Reading, bots: User, skills: Collection, cron: Timer, selfReminders: AlarmClock, myWecom: ChatLineRound, myCredentials: Lock, myApiTokens: Key, chatLogs: ChatDotRound, workTasks: Tickets, batches: Operation, statistics: DataLine, skillApprovals: DocumentChecked, announcements: Bell, releaseNotes: MagicStick, relays: Connection, runtime: Monitor, users: User, apps: Connection, audit: Document, systems: OfficeBuilding, credentials: Key, settings: Setting }
const groups = [
  { key: 'collaboration', keys: ['bots', 'workTasks', 'batches', 'skills', 'cron', 'chatLogs'] },
  { key: 'personal', keys: ['myAssistant', 'myFeishu', 'myWecom', 'myCredentials', 'myApiTokens', 'selfReminders'] },
  { key: 'governance', keys: ['statistics', 'releaseNotes', 'skillApprovals', 'announcements', 'audit'] },
  { key: 'platform', keys: ['relays', 'runtime', 'assistants', 'knowledge', 'users', 'apps', 'systems', 'credentials', 'settings'] },
]
const organizationKeys = ['users', 'apps', 'systems', 'credentials']
function visible(item: MenuItem): boolean { return !item.roles || !!auth.user && item.roles.includes(auth.user.role as Role) }
```

改成：

```vue
const locale = ref<Locale>(getLocale())
const dark = ref(document.documentElement.classList.contains('dark'))
const mobileOpen = ref(false)
const icons: Record<string, typeof Grid> = { myAssistant: Service, assistants: Avatar, knowledge: Reading, bots: User, skills: Collection, cron: Timer, selfReminders: AlarmClock, myWecom: ChatLineRound, myCredentials: Lock, myApiTokens: Key, chatLogs: ChatDotRound, workTasks: Tickets, batches: Operation, statistics: DataLine, skillApprovals: DocumentChecked, announcements: Bell, releaseNotes: MagicStick, relays: Connection, autoSwitch: Switch, runtime: Monitor, users: User, apps: Connection, audit: Document, systems: OfficeBuilding, credentials: Key, settings: Setting }
const groups = [
  { key: 'collaboration', keys: ['bots', 'workTasks', 'batches', 'skills', 'cron', 'chatLogs'] },
  { key: 'personal', keys: ['myAssistant', 'myFeishu', 'myWecom', 'myCredentials', 'myApiTokens', 'selfReminders'] },
  { key: 'governance', keys: ['statistics', 'releaseNotes', 'skillApprovals', 'announcements', 'audit'] },
  { key: 'platform', keys: ['relays', 'autoSwitch', 'runtime', 'assistants', 'knowledge', 'users', 'apps', 'systems', 'credentials', 'settings'] },
]
const organizationKeys = ['users', 'apps', 'systems', 'credentials']
function visible(item: MenuItem): boolean { return !item.roles || !!auth.user && item.roles.includes(auth.user.role as Role) }
```

在 `web/src/router/index.ts` 里，把

```ts
        { path: 'bots/:id', name: 'bot-detail', component: () => import('@/views/BotDetailView.vue') },
        { path: 'relays', redirect: '/runtimes' },
        { path: 'runtimes', name: 'relays', component: () => import('@/views/RuntimeNodesView.vue') },
        { path: 'skills', name: 'skills', component: () => import('@/views/SkillsView.vue') },
        { path: 'skill-approvals', name: 'skill-approvals', component: () => import('@/views/SkillApprovalsView.vue'), meta: { roles: ['ai_committee', 'platform_admin'] } },
        { path: 'cron', name: 'cron', component: () => import('@/views/CronView.vue') },
```

改成：

```ts
        { path: 'bots/:id', name: 'bot-detail', component: () => import('@/views/BotDetailView.vue') },
        { path: 'relays', redirect: '/runtimes' },
        { path: 'runtimes', name: 'relays', component: () => import('@/views/RuntimeNodesView.vue') },
        {
          path: 'auto-switch',
          name: 'auto-switch',
          component: () => import('@/views/AutoSwitchEventsView.vue'),
          meta: { roles: ['ai_committee', 'platform_admin'] },
        },
        { path: 'skills', name: 'skills', component: () => import('@/views/SkillsView.vue') },
        { path: 'skill-approvals', name: 'skill-approvals', component: () => import('@/views/SkillApprovalsView.vue'), meta: { roles: ['ai_committee', 'platform_admin'] } },
        { path: 'cron', name: 'cron', component: () => import('@/views/CronView.vue') },
```

- [ ] **Step 7: 跑测试确认通过，并跑回归**

Run: `cd web && npx vitest run tests/AutoSwitchEventsView.spec.ts tests/AdminLayout.spec.ts tests/i18n.spec.ts tests/router.spec.ts tests/SettingsView.spec.ts tests/AuditLogsView.spec.ts && npx vue-tsc --noEmit && npx eslint src/api/autoSwitch.ts src/views/AutoSwitchEventsView.vue src/i18n/autoSwitch.ts src/i18n/index.ts src/layouts/AdminLayout.vue src/router/index.ts src/i18n/zh.ts src/i18n/en.ts src/i18n/ja.ts tests/AutoSwitchEventsView.spec.ts tests/AdminLayout.spec.ts; cd ..`
Expected: 全部通过，`vue-tsc` 与 `eslint` 没有输出。`tests/i18n.spec.ts` 要是报英文里有中日文字符或参数不一致，对照上面的文案逐字核对，不要改那个测试。

- [ ] **Step 8: Commit**

```bash
git add web/src/api/autoSwitch.ts web/src/views/AutoSwitchEventsView.vue web/src/i18n/autoSwitch.ts web/src/i18n/index.ts web/src/i18n/zh.ts web/src/i18n/en.ts web/src/i18n/ja.ts web/src/layouts/AdminLayout.vue web/src/router/index.ts web/tests/AutoSwitchEventsView.spec.ts web/tests/AdminLayout.spec.ts
# 标题：feat(web): 自动切换记录页（档位与各开关、筛选、展开当时的候选）
git commit -F <提交信息文件>
```

---

### Task 7: 管理台——运行时管理页上迁出节点的员工

运行时管理页每台节点的操作里加一个「迁出」按钮（与「席位」同一组角色才看得到；节点上没有员工时是灰的）。点开是一个对话框：打开就先请求预览（`dry_run`），列出每位员工会换到哪、哪些迁不了及原因；可以把范围缩到一种 AI、勾选「允许换到另一种 AI」（都会重新预览，后者默认不勾，勾上之后要换模型的员工单独提醒）；只因为没允许换到另一种 AI 而留在原处的员工、个人助理、已经换走的员工留在这台节点上的东西各有一条提示。点「迁出 N 位员工」才真的排作业，之后同一张表显示结果，并给出去记录页的入口。

**Files:**
- Create: `web/src/components/RuntimeEvacuateDialog.vue`
- Modify: `web/src/api/runtimeNodes.ts`、`web/src/views/RuntimeNodesView.vue`
- Create: `web/tests/RuntimeEvacuateDialog.spec.ts`
- Test: `web/tests/RuntimeNodesView.spec.ts`（一处桩、追加一条）

**Interfaces:**
- Consumes（任务 4）：`POST /api/admin/runtime-nodes/{id}/evacuate`。（任务 6）：文案 `autoSwitch.evacuate.*`、`autoSwitch.tiers.*`、`autoSwitch.lossy`、`autoSwitch.bot`、`autoSwitch.outcome`、`autoSwitch.to`；路由 `/auto-switch`（带 `?trigger=manual_evacuate`）。已有的 `bots.backend.<AI>`、`common.close` / `cancel`、`RuntimeNode` 类型、`errorMessage`、`BACKENDS`。
- Produces（`web/src/api/runtimeNodes.ts`）：类型 `EvacuateItem`、`EvacuateReport`；`runtimeNodes.evacuate(id, body: { provider: string | null; cross_backend: boolean }, dryRun: boolean)`（请求超时 5 分钟）。
- Produces: 组件 `RuntimeEvacuateDialog`（props `node: RuntimeNode`、`visible: boolean`；emits `update:visible`、`changed`）；`data-test`：`evacuate-runtime`（节点行上的按钮）、`evacuate-provider`、`evacuate-cross-backend`、`evacuate-items`、`evacuate-lossy`、`evacuate-cross-only`、`evacuate-assistants`、`evacuate-left-behind`、`evacuate-error`、`evacuate-done`、`evacuate-confirm`、`evacuate-close`。

- [ ] **Step 1: 写失败的测试**

新建 `web/tests/RuntimeEvacuateDialog.spec.ts`：

```ts
import { flushPromises, mount, RouterLinkStub } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { beforeEach, describe, expect, it, vi } from 'vitest'

const { item, report } = vi.hoisted(() => {
  const item = (name: string, status: string, target: Record<string, unknown> | null, reason: string | null = null) => ({
    bot_id: name, bot_key: name, bot_name: name, from_runtime: 'node-1 / claude', status, reason, task_id: null,
    target: target && { relay_id: 'r2', runtime: 'node-2 / claude', provider: 'claude', account: 'b@example.com', tier: 3, lossy: false, capacity: 'ok', ...target },
  })
  const report = (dryRun: boolean, items: ReturnType<typeof item>[], assistants = 0, extra: Record<string, unknown> = {}) => ({
    node: { id: 'n1', name: 'node-1' }, provider: null, dry_run: dryRun, cross_backend: false, items, assistants,
    cross_only: 0, left_behind: { sessions: 0, background_runs: 0 }, ...extra,
    counts: items.reduce<Record<string, number>>((all, row) => ({ ...all, [row.status]: (all[row.status] ?? 0) + 1 }), {}),
  })
  return { item, report }
})

vi.mock('@/api/runtimeNodes', () => ({ runtimeNodes: { evacuate: vi.fn() } }))
import { runtimeNodes } from '@/api/runtimeNodes'
import RuntimeEvacuateDialog from '@/components/RuntimeEvacuateDialog.vue'
import { i18n } from '@/i18n'

const node = { id: 'n1', name: 'node-1', capabilities: {}, backends: [{ id: 'r1', model_provider: 'claude', bot_count: 3 }, { id: 'r9', model_provider: 'codex', bot_count: 0 }] }
const plan = [
  item('演示00', 'planned', {}),
  item('演示01', 'planned', { runtime: 'node-3 / codex', provider: 'codex', tier: 5, lossy: true }),
  item('演示02', 'no_candidate', null, '别的节点上没有这位员工能用、且有余量的运行时'),
]

// el-dialog 渲染到 body 下，元素都从 document 里找。
const q = <T extends Element = HTMLElement>(selector: string) => document.querySelector(selector) as T | null
function open() {
  return mount(RuntimeEvacuateDialog, {
    props: { node: node as never, visible: true },
    global: { plugins: [ElementPlus, i18n], stubs: { RouterLink: RouterLinkStub } },
    attachTo: document.body,
  })
}

describe('RuntimeEvacuateDialog', () => {
  beforeEach(() => {
    document.body.innerHTML = ''
    vi.mocked(runtimeNodes.evacuate).mockReset()
  })

  it('shows where every employee would go before anything is changed', async () => {
    vi.mocked(runtimeNodes.evacuate).mockResolvedValueOnce(report(true, plan, 2) as never)
    const wrapper = open()
    await flushPromises()
    // 打开就是预览：只发 dry_run。
    expect(runtimeNodes.evacuate).toHaveBeenCalledTimes(1)
    expect(runtimeNodes.evacuate).toHaveBeenLastCalledWith('n1', { provider: null, cross_backend: false }, true)
    const text = q('[data-test="evacuate-items"]')!.textContent!
    expect(text).toContain('演示00')
    expect(text).toContain('node-2 / claude · b@example.com')
    expect(text).toContain(i18n.global.t('autoSwitch.tiers.3'))
    expect(text).toContain(i18n.global.t('autoSwitch.evacuate.status.planned'))
    expect(text).toContain(i18n.global.t('autoSwitch.evacuate.status.no_candidate'))
    expect(text).toContain('别的节点上没有这位员工能用、且有余量的运行时')
    // 要换到另一种 AI 的单独提醒；个人助理只报个数。
    expect(q('[data-test="evacuate-lossy"]')!.textContent).toContain(i18n.global.t('autoSwitch.evacuate.lossyWarning', { n: 1 }))
    expect(q('[data-test="evacuate-assistants"]')!.textContent).toContain(i18n.global.t('autoSwitch.evacuate.assistants', { n: 2 }))
    const confirm = q<HTMLButtonElement>('[data-test="evacuate-confirm"]')!
    expect(confirm.textContent).toContain(i18n.global.t('autoSwitch.evacuate.confirm', { n: 2 }))
    expect(confirm.disabled).toBe(false)
    expect(wrapper.emitted('changed')).toBeUndefined()
    wrapper.unmount()
  })

  it('queues the jobs on confirm and then shows the result instead of the button', async () => {
    vi.mocked(runtimeNodes.evacuate)
      .mockResolvedValueOnce(report(true, plan) as never)
      .mockResolvedValueOnce(report(false, [item('演示00', 'queued', {}), item('演示01', 'skipped', null, '已有切换或工作目录操作在进行')]) as never)
    const wrapper = open()
    await flushPromises()
    q<HTMLButtonElement>('[data-test="evacuate-confirm"]')!.click()
    await flushPromises()
    expect(runtimeNodes.evacuate).toHaveBeenLastCalledWith('n1', { provider: null, cross_backend: false }, false)
    expect(wrapper.emitted('changed')).toHaveLength(1)
    const text = q('[data-test="evacuate-items"]')!.textContent!
    expect(text).toContain(i18n.global.t('autoSwitch.evacuate.status.queued'))
    expect(text).toContain('已有切换或工作目录操作在进行')
    // 执行之后不能再点一次；给出去看记录的入口（带上「手动迁出」的筛选）。
    expect(q('[data-test="evacuate-confirm"]')).toBeNull()
    expect(q('[data-test="evacuate-done"]')).not.toBeNull()
    expect(wrapper.getComponent(RouterLinkStub).props('to')).toEqual({ path: '/auto-switch', query: { trigger: 'manual_evacuate' } })
    expect(q('[data-test="evacuate-close"]')!.textContent).toContain(i18n.global.t('common.close'))
    wrapper.unmount()
  })

  it('previews again when the scope is narrowed to one AI', async () => {
    vi.mocked(runtimeNodes.evacuate).mockResolvedValue(report(true, plan) as never)
    const wrapper = open()
    await flushPromises()
    const select = wrapper.findComponent('[data-test="evacuate-provider"]') as unknown as { vm: { $emit: (name: string, value: string) => void } }
    select.vm.$emit('update:modelValue', 'codex')
    select.vm.$emit('change', 'codex')
    await flushPromises()
    expect(runtimeNodes.evacuate).toHaveBeenLastCalledWith('n1', { provider: 'codex', cross_backend: false }, true)
    q<HTMLButtonElement>('[data-test="evacuate-confirm"]')!.click()
    await flushPromises()
    expect(runtimeNodes.evacuate).toHaveBeenLastCalledWith('n1', { provider: 'codex', cross_backend: false }, false)
    wrapper.unmount()
  })

  // 换到另一种 AI 要先勾选：默认不带，勾了重新预览，执行时照这次预览的范围。
  it('only moves employees to another AI after the box is ticked', async () => {
    const stuck = item('演示03', 'no_candidate', null, '别的节点上只有另一种 AI 的运行时可去（换过去模型会变），这次没有允许')
    vi.mocked(runtimeNodes.evacuate)
      .mockResolvedValueOnce(report(true, [plan[0], stuck], 0, { cross_only: 1 }) as never)
      .mockResolvedValue(report(true, [plan[0], plan[1]], 0, { cross_backend: true }) as never)
    const wrapper = open()
    await flushPromises()
    expect(q('[data-test="evacuate-cross-only"]')!.textContent).toContain(i18n.global.t('autoSwitch.evacuate.crossOnly', { n: 1 }))
    const box = wrapper.findComponent('[data-test="evacuate-cross-backend"]') as unknown as { vm: { $emit: (name: string, value: boolean) => void } }
    box.vm.$emit('update:modelValue', true)
    box.vm.$emit('change', true)
    await flushPromises()
    expect(runtimeNodes.evacuate).toHaveBeenLastCalledWith('n1', { provider: null, cross_backend: true }, true)
    expect(q('[data-test="evacuate-cross-only"]')).toBeNull()
    expect(q('[data-test="evacuate-lossy"]')).not.toBeNull()
    q<HTMLButtonElement>('[data-test="evacuate-confirm"]')!.click()
    await flushPromises()
    expect(runtimeNodes.evacuate).toHaveBeenLastCalledWith('n1', { provider: null, cross_backend: true }, false)
    wrapper.unmount()
  })

  // 已经只改绑定换走的员工还留在这台节点上的会话与后台任务：提醒停机之前先看一眼。
  it('warns about what employees that already left still keep on the runtime', async () => {
    vi.mocked(runtimeNodes.evacuate).mockResolvedValueOnce(report(true, [plan[0]]) as never)
    let wrapper = open()
    await flushPromises()
    expect(q('[data-test="evacuate-left-behind"]')).toBeNull()
    wrapper.unmount()
    document.body.innerHTML = ''
    vi.mocked(runtimeNodes.evacuate).mockResolvedValueOnce(report(true, [plan[0]], 0, { left_behind: { sessions: 3, background_runs: 1 } }) as never)
    wrapper = open()
    await flushPromises()
    expect(q('[data-test="evacuate-left-behind"]')!.textContent).toContain(i18n.global.t('autoSwitch.evacuate.leftBehind', { sessions: 3, runs: 1 }))
    wrapper.unmount()
  })

  it('cannot be confirmed when nobody can move or the preview failed', async () => {
    vi.mocked(runtimeNodes.evacuate).mockResolvedValueOnce(report(true, [plan[2]]) as never)
    let wrapper = open()
    await flushPromises()
    expect(q<HTMLButtonElement>('[data-test="evacuate-confirm"]')!.disabled).toBe(true)
    wrapper.unmount()
    document.body.innerHTML = ''
    vi.mocked(runtimeNodes.evacuate).mockResolvedValueOnce(report(true, []) as never)
    wrapper = open()
    await flushPromises()
    expect(q('[data-test="evacuate-items"]')!.textContent).toContain(i18n.global.t('autoSwitch.evacuate.empty'))
    expect(q<HTMLButtonElement>('[data-test="evacuate-confirm"]')!.disabled).toBe(true)
    wrapper.unmount()
    document.body.innerHTML = ''
    vi.mocked(runtimeNodes.evacuate).mockRejectedValueOnce(new Error('没有权限执行该操作'))
    wrapper = open()
    await flushPromises()
    expect(q('[data-test="evacuate-error"]')!.textContent).toContain('没有权限执行该操作')
    expect(q('[data-test="evacuate-items"]')).toBeNull()
    expect(q<HTMLButtonElement>('[data-test="evacuate-confirm"]')!.disabled).toBe(true)
    expect(runtimeNodes.evacuate).toHaveBeenCalledTimes(3)
    wrapper.unmount()
  })
})
```

`web/tests/RuntimeNodesView.spec.ts`：文件开头对 `@/api/runtimeNodes` 的桩里加上 `evacuate`（页面打开对话框时会调它），文件末尾追加一条：

在 `web/tests/RuntimeNodesView.spec.ts` 里，把

```ts
  list: vi.fn(async () => [{ id: 'node1', name: 'AI Server', hostname: 'host1', username: 'ai', platform: 'linux', architecture: 'arm64', environment: 'host', workspace_root: '/work', online: true, is_active: true, draining: false,
    team_id: null, team_name: null, visibility: 'all', owner_id: null, owner_name: null, can_manage: true, root_edit_supported: true, capabilities: { claude: { installed: true, version: '2.1.310 (Claude Code)', login: 'ready', account: 'ops@example.com' }, codex: { installed: true, version: 'codex-cli 0.164.0', login: 'required' }, opencode: { installed: true, version: '1.19.5', login: 'ready', account: 'opencode-go' } }, backends: [] }]),
  links: vi.fn().mockResolvedValue([]), createLink: vi.fn().mockResolvedValue({ id: 'link1', command: 'curl -fsSL https://example.test/install | sh', expires_at: '2026-09-14T00:00:00Z' }), patch: vi.fn(), remove: vi.fn(), revokeLink: vi.fn(),
} }))
vi.mock('@/api/admin', () => ({ relays: { probe: vi.fn() }, teams: { list: vi.fn().mockResolvedValue([{ id: 'team1', slug: 'dev', name_zh: '研发', name_ja: null, name_en: null }]) }, catalog: { list: vi.fn().mockResolvedValue([]) } }))
type EditVm = { editForm: { name: string; team_id: string | null }; editDialog: boolean; saveEdit: () => Promise<void> }
```

改成：

```ts
  list: vi.fn(async () => [{ id: 'node1', name: 'AI Server', hostname: 'host1', username: 'ai', platform: 'linux', architecture: 'arm64', environment: 'host', workspace_root: '/work', online: true, is_active: true, draining: false,
    team_id: null, team_name: null, visibility: 'all', owner_id: null, owner_name: null, can_manage: true, root_edit_supported: true, capabilities: { claude: { installed: true, version: '2.1.310 (Claude Code)', login: 'ready', account: 'ops@example.com' }, codex: { installed: true, version: 'codex-cli 0.164.0', login: 'required' }, opencode: { installed: true, version: '1.19.5', login: 'ready', account: 'opencode-go' } }, backends: [] }]),
  links: vi.fn().mockResolvedValue([]), createLink: vi.fn().mockResolvedValue({ id: 'link1', command: 'curl -fsSL https://example.test/install | sh', expires_at: '2026-09-14T00:00:00Z' }), patch: vi.fn(), remove: vi.fn(), revokeLink: vi.fn(),
  evacuate: vi.fn().mockResolvedValue({ node: { id: 'node1', name: 'AI Server' }, provider: null, dry_run: true, cross_backend: false, items: [], counts: {}, cross_only: 0, assistants: 0, left_behind: { sessions: 0, background_runs: 0 } }),
} }))
vi.mock('@/api/admin', () => ({ relays: { probe: vi.fn() }, teams: { list: vi.fn().mockResolvedValue([{ id: 'team1', slug: 'dev', name_zh: '研发', name_ja: null, name_en: null }]) }, catalog: { list: vi.fn().mockResolvedValue([]) } }))
type EditVm = { editForm: { name: string; team_id: string | null }; editDialog: boolean; saveEdit: () => Promise<void> }
```

在 `web/tests/RuntimeNodesView.spec.ts` 里，把

```ts
  expect(tags[0].text()).toContain('待升级：后台任务')
  wrapper.unmount()
})
```

改成：

```ts
  expect(tags[0].text()).toContain('待升级：后台任务')
  wrapper.unmount()
})
// 迁出员工与席位管理同一组角色；节点上没有员工时按钮是灰的。
it('lets managers evacuate a runtime that has employees and opens the preview first', async () => {
  const [node] = await vi.mocked(runtimeNodes.list)()
  const busy = { ...node, backends: [{ id: 'relay1', model_provider: 'claude', bot_count: 2, effective_models: [] }] }
  for (const [role, visible] of [['platform_admin', true], ['ai_committee', true], ['team_lead', false], ['member', false]] as const) {
    vi.mocked(runtimeNodes.list).mockResolvedValueOnce([{ ...busy }] as never)
    const wrapper = mountPage(role); await flushPromises()
    expect(wrapper.find('[data-test="evacuate-runtime"]').exists()).toBe(visible)
    wrapper.unmount()
  }
  // 没有员工绑在上面：不用迁。
  let wrapper = mountPage('platform_admin'); await flushPromises()
  expect(wrapper.get('[data-test="evacuate-runtime"]').attributes('disabled')).toBeDefined()
  wrapper.unmount()
  vi.mocked(runtimeNodes.list).mockResolvedValueOnce([{ ...busy }] as never)
  vi.mocked(runtimeNodes.evacuate).mockClear()
  wrapper = mountPage('platform_admin'); await flushPromises()
  await wrapper.get('[data-test="evacuate-runtime"]').trigger('click'); await flushPromises()
  // 点开只是预览（dry_run），不排任何作业。
  expect(runtimeNodes.evacuate).toHaveBeenCalledTimes(1)
  expect(runtimeNodes.evacuate).toHaveBeenLastCalledWith('node1', { provider: null, cross_backend: false }, true)
  wrapper.unmount()
})
```

- [ ] **Step 2: 跑测试确认失败**

Run: `cd web && npx vitest run tests/RuntimeEvacuateDialog.spec.ts tests/RuntimeNodesView.spec.ts; cd ..`
Expected: `RuntimeEvacuateDialog.spec.ts` 整个文件失败（`Failed to resolve import "@/components/RuntimeEvacuateDialog.vue"`，规则 23）；`RuntimeNodesView.spec.ts` 新加的那条 FAIL（`expected false to be true`：找不到 `data-test="evacuate-runtime"`），其余 22 条 PASS。

- [ ] **Step 3: 接口封装**

在 `web/src/api/runtimeNodes.ts` 里，把

```ts
  /** ca_pem：私有 CA 证书（PEM，≤64 KB）；留空时不传该键。 */
  options: { control_proxy?: string; environment?: string; proxy: string; ca_pem?: string; claude_path: string; codex_path: string; git_hosts: string[]; max_concurrent: number }
}
const base = '/api/admin/runtime-nodes'
export const runtimeNodes = {
  list: () => call<RuntimeNode[]>(http.get(base)),
  /** team_id 传 null 表示改为公共池；不传表示不改团队。 */
  patch: (id: string, body: { name?: string; workspace_root?: string; team_id?: string | null; visibility?: Visibility; is_active?: boolean; draining?: boolean }) => call<null>(http.patch(`${base}/${id}`, body)),
  remove: (id: string) => call<null>(http.delete(`${base}/${id}`)),
  createLink: (body: InstallInput) => call<InstallLink>(http.post(`${base}/install-links`, body)),
}
const seatBase = (node: string, provider: string) => `${base}/${node}/${provider}/seats`
```

改成：

```ts
  /** ca_pem：私有 CA 证书（PEM，≤64 KB）；留空时不传该键。 */
  options: { control_proxy?: string; environment?: string; proxy: string; ca_pem?: string; claude_path: string; codex_path: string; git_hosts: string[]; max_concurrent: number }
}
/** 迁出节点时一位员工的结论：planned 只在预览里出现，queued 是已经排了切换作业。 */
export interface EvacuateItem {
  bot_id: string; bot_key: string; bot_name: string; from_runtime: string
  status: 'planned' | 'queued' | 'no_candidate' | 'skipped' | 'denied' | 'failed'
  reason: string | null
  target: { relay_id: string; runtime: string; provider: string; account: string; tier: number; lossy: boolean; capacity: string } | null
  task_id: number | null
}
export interface EvacuateReport {
  node: { id: string; name: string }; provider: string | null; dry_run: boolean
  /** 这次是否允许把员工换到另一种 AI 上。 */
  cross_backend: boolean
  items: EvacuateItem[]; counts: Partial<Record<EvacuateItem['status'], number>>
  /** 只因为没允许换到另一种 AI 而留在原处的员工数。 */
  cross_only: number
  /** 这台节点上不随迁出移动的个人助理个数。 */
  assistants: number
  /** 已经换到别处的员工留在这台节点上、没接过去的会话数与在跑的后台任务数（上限）。 */
  left_behind: { sessions: number; background_runs: number }
}
const base = '/api/admin/runtime-nodes'
export const runtimeNodes = {
  list: () => call<RuntimeNode[]>(http.get(base)),
  /** team_id 传 null 表示改为公共池；不传表示不改团队。 */
  patch: (id: string, body: { name?: string; workspace_root?: string; team_id?: string | null; visibility?: Visibility; is_active?: boolean; draining?: boolean }) => call<null>(http.patch(`${base}/${id}`, body)),
  remove: (id: string) => call<null>(http.delete(`${base}/${id}`)),
  /** 迁出节点上的 AI 员工：dryRun 只返回每位员工会换到哪，不改任何东西。员工多时要逐个校验、排作业，放宽超时。 */
  evacuate: (id: string, body: { provider: string | null; cross_backend: boolean }, dryRun: boolean) =>
    call<EvacuateReport>(http.post(`${base}/${id}/evacuate`, body, { params: dryRun ? { dry_run: true } : {}, timeout: 300000 })),
  createLink: (body: InstallInput) => call<InstallLink>(http.post(`${base}/install-links`, body)),
}
const seatBase = (node: string, provider: string) => `${base}/${node}/${provider}/seats`
```

- [ ] **Step 4: 对话框**

新建 `web/src/components/RuntimeEvacuateDialog.vue`：

```vue
<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { ElMessage } from 'element-plus'
import { useI18n } from 'vue-i18n'
import { runtimeNodes, type EvacuateItem, type EvacuateReport, type RuntimeNode } from '@/api/runtimeNodes'
import { errorMessage } from '@/utils/errors'
import { BACKENDS } from '@/utils/models'

/** 迁出一台运行时上的全部 AI 员工：先看每位员工会换到哪（预览，不改任何东西），确认后才排切换作业。只给平台管理员与 AI 委员会。 */
const props = defineProps<{ node: RuntimeNode; visible: boolean }>()
const emit = defineEmits<{ 'update:visible': [boolean]; changed: [] }>()
const { t } = useI18n()

/** 只迁这种 AI 上的员工；空串是全部。 */
const provider = ref('')
/** 允许把员工换到另一种 AI 上（模型会变）；默认不允许。 */
const crossBackend = ref(false)
const scope = () => ({ provider: provider.value || null, cross_backend: crossBackend.value })
const providers = computed(() => BACKENDS.filter(p => props.node.backends.some(b => b.model_provider === p)))
const report = ref<EvacuateReport | null>(null)
const loading = ref(false)
const running = ref(false)
const failed = ref('')
let seq = 0

const planned = computed(() => report.value?.items.filter(i => i.status === 'planned').length ?? 0)
const lossy = computed(() => report.value?.items.filter(i => i.status === 'planned' && i.target?.lossy).length ?? 0)
/** 执行之后同一张表显示的是结果，按钮不再出现。 */
const done = computed(() => !!report.value && !report.value.dry_run)
const queued = computed(() => report.value?.counts.queued ?? 0)

async function preview() {
  const current = ++seq
  loading.value = true
  failed.value = ''
  try {
    const result = await runtimeNodes.evacuate(props.node.id, scope(), true)
    if (current === seq) report.value = result
  } catch (error) {
    if (current === seq) { report.value = null; failed.value = errorMessage(error) }
  } finally {
    if (current === seq) loading.value = false
  }
}
watch(() => [props.visible, props.node.id] as const, () => {
  if (!props.visible) return
  provider.value = ''
  crossBackend.value = false
  void preview()
}, { immediate: true })

async function execute() {
  if (!planned.value || running.value) return
  running.value = true
  try {
    report.value = await runtimeNodes.evacuate(props.node.id, scope(), false)
    if (queued.value) ElMessage.success(t('autoSwitch.evacuate.queued', { n: queued.value }))
    else ElMessage.warning(t('autoSwitch.evacuate.noneQueued'))
    emit('changed')
  } catch (error) {
    ElMessage.error(errorMessage(error))
  } finally {
    running.value = false
  }
}

const STATUS_TYPES = { planned: 'primary', queued: 'success', no_candidate: 'warning', skipped: 'info', denied: 'danger', failed: 'danger' } as const
// el-table-column 会先拿 `{ row: {} }` 空跑一次 default 插槽：列上的翻译过守卫。
function statusLabel(status: EvacuateItem['status'] | undefined): string {
  return status ? t(`autoSwitch.evacuate.status.${status}`) : '—'
}
function statusType(status: EvacuateItem['status'] | undefined) {
  return status ? STATUS_TYPES[status] : 'info'
}
function tierLabel(tier: number | undefined): string {
  return tier ? t(`autoSwitch.tiers.${tier}`) : ''
}
</script>

<template>
  <el-dialog
    :model-value="visible"
    :title="t('autoSwitch.evacuate.title', { name: node.name })"
    width="960px"
    :close-on-click-modal="false"
    :close-on-press-escape="!running"
    :show-close="!running"
    @update:model-value="emit('update:visible', $event)"
  >
    <p class="muted">
      {{ t('autoSwitch.evacuate.hint') }}
    </p>
    <div class="evacuate-scope">
      <span>{{ t('autoSwitch.evacuate.scope') }}</span>
      <el-select
        v-model="provider"
        :disabled="loading || running || done"
        style="width: 220px"
        data-test="evacuate-provider"
        @change="preview"
      >
        <el-option
          value=""
          :label="t('autoSwitch.evacuate.allProviders')"
        />
        <el-option
          v-for="p in providers"
          :key="p"
          :value="p"
          :label="t(`bots.backend.${p}`)"
        />
      </el-select>
      <el-checkbox
        v-model="crossBackend"
        :disabled="loading || running || done"
        :title="t('autoSwitch.evacuate.crossBackendHint')"
        data-test="evacuate-cross-backend"
        @change="preview"
      >
        {{ t('autoSwitch.evacuate.crossBackend') }}
      </el-checkbox>
    </div>
    <el-alert
      v-if="failed"
      :title="failed"
      type="error"
      :closable="false"
      data-test="evacuate-error"
    />
    <template v-if="report">
      <el-alert
        v-if="done"
        :title="t('autoSwitch.evacuate.doneHint')"
        type="success"
        :closable="false"
        data-test="evacuate-done"
      >
        <router-link :to="{ path: '/auto-switch', query: { trigger: 'manual_evacuate' } }">
          {{ t('autoSwitch.evacuate.viewLog') }}
        </router-link>
      </el-alert>
      <el-alert
        v-else-if="lossy"
        :title="t('autoSwitch.evacuate.lossyWarning', { n: lossy })"
        type="warning"
        :closable="false"
        show-icon
        data-test="evacuate-lossy"
      />
      <el-alert
        v-if="!done && report.cross_only"
        :title="t('autoSwitch.evacuate.crossOnly', { n: report.cross_only })"
        type="info"
        :closable="false"
        data-test="evacuate-cross-only"
      />
      <el-alert
        v-if="report.left_behind.sessions || report.left_behind.background_runs"
        :title="t('autoSwitch.evacuate.leftBehind', { sessions: report.left_behind.sessions, runs: report.left_behind.background_runs })"
        type="warning"
        :closable="false"
        data-test="evacuate-left-behind"
      />
      <el-table
        v-loading="loading"
        :data="report.items"
        row-key="bot_id"
        max-height="420"
        :empty-text="t('autoSwitch.evacuate.empty')"
        data-test="evacuate-items"
      >
        <el-table-column
          :label="t('autoSwitch.bot')"
          min-width="130"
        >
          <template #default="{ row }: { row: EvacuateItem }">
            {{ row.bot_name }}
          </template>
        </el-table-column>
        <el-table-column
          prop="from_runtime"
          :label="t('autoSwitch.evacuate.from')"
          min-width="150"
        />
        <el-table-column
          :label="t('autoSwitch.outcome')"
          width="150"
        >
          <template #default="{ row }: { row: EvacuateItem }">
            <el-tag
              :type="statusType(row.status)"
              size="small"
            >
              {{ statusLabel(row.status) }}
            </el-tag>
          </template>
        </el-table-column>
        <el-table-column
          :label="t('autoSwitch.to')"
          min-width="260"
        >
          <template #default="{ row }: { row: EvacuateItem }">
            <template v-if="row.target">
              <div>{{ row.target.runtime }}<span v-if="row.target.account"> · {{ row.target.account }}</span></div>
              <el-tag
                size="small"
                type="info"
              >
                {{ tierLabel(row.target.tier) }}
              </el-tag>
              <el-tag
                v-if="row.target.lossy"
                size="small"
                type="warning"
              >
                {{ t('autoSwitch.lossy') }}
              </el-tag>
            </template>
            <span
              v-else
              class="muted"
            >{{ row.reason || '—' }}</span>
          </template>
        </el-table-column>
      </el-table>
      <p
        v-if="report.assistants"
        class="muted"
        data-test="evacuate-assistants"
      >
        {{ t('autoSwitch.evacuate.assistants', { n: report.assistants }) }}
      </p>
    </template>
    <template #footer>
      <el-button
        data-test="evacuate-close"
        :disabled="running"
        @click="emit('update:visible', false)"
      >
        {{ done ? t('common.close') : t('common.cancel') }}
      </el-button>
      <el-button
        v-if="!done"
        type="primary"
        :loading="running"
        :disabled="loading || !planned"
        data-test="evacuate-confirm"
        @click="execute"
      >
        {{ t('autoSwitch.evacuate.confirm', { n: planned }) }}
      </el-button>
    </template>
  </el-dialog>
</template>

<style scoped>
.muted { color: var(--el-text-color-secondary); font-size: 12px; }
.evacuate-scope { display: flex; align-items: center; gap: 10px; margin: 10px 0; }
.el-alert { margin-bottom: 10px; }
</style>
```

几处说明：

- 打开（`visible` 变真）就预览一次，范围与「允许换到另一种 AI」都回到默认；`seq` 让后发先至的旧结果不会盖掉新的（切换范围时会连着发两次）。
- 执行之后 `report.dry_run` 为假，同一张表显示的是结果：确认按钮不再出现（不能点第二次），底部的按钮从「取消」变成「关闭」。
- 「查看这次迁出的记录」跳到记录页并带上 `?trigger=manual_evacuate`：记录页的筛选条件本来就从地址栏恢复。

- [ ] **Step 5: 节点行上的按钮**

`web/src/views/RuntimeNodesView.vue`（五处：import、一个状态、一个计算属性与一个小函数、操作列加宽、按钮、对话框）：

在 `web/src/views/RuntimeNodesView.vue` 里，把

```vue
import { quotaWindows as observedQuotaWindows, modelHealth } from '@/utils/runtimeTelemetry'
import CatalogPanel from '@/views/CatalogPanel.vue'
import RuntimeSeatsDialog from '@/components/RuntimeSeatsDialog.vue'
import { formatDateTime } from '@/utils/format'
import { BACKENDS } from '@/utils/models'
const { t } = useI18n()
```

改成：

```vue
import { quotaWindows as observedQuotaWindows, modelHealth } from '@/utils/runtimeTelemetry'
import CatalogPanel from '@/views/CatalogPanel.vue'
import RuntimeSeatsDialog from '@/components/RuntimeSeatsDialog.vue'
import RuntimeEvacuateDialog from '@/components/RuntimeEvacuateDialog.vue'
import { formatDateTime } from '@/utils/format'
import { BACKENDS } from '@/utils/models'
const { t } = useI18n()
```

在 `web/src/views/RuntimeNodesView.vue` 里，把

```vue
const visibilityOptions = computed<Visibility[]>(() => canManage.value ? ['all', 'private', 'admins'] : ['all', 'private'])
const seatNodeId = ref('')
const seatNode = computed(() => nodes.value.find(n => n.id === seatNodeId.value))
const nodes = ref<RuntimeNode[]>([])
const teamList = ref<TeamOut[]>([])
const query = ref('')
```

改成：

```vue
const visibilityOptions = computed<Visibility[]>(() => canManage.value ? ['all', 'private', 'admins'] : ['all', 'private'])
const seatNodeId = ref('')
const seatNode = computed(() => nodes.value.find(n => n.id === seatNodeId.value))
/** 正在迁出员工的节点（打开迁出对话框）。 */
const evacuateNodeId = ref('')
const evacuateNode = computed(() => nodes.value.find(n => n.id === evacuateNodeId.value))
const boundBots = (node: RuntimeNode) => node.backends.reduce((sum, backend) => sum + backend.bot_count, 0)
const nodes = ref<RuntimeNode[]>([])
const teamList = ref<TeamOut[]>([])
const query = ref('')
```

在 `web/src/views/RuntimeNodesView.vue` 里，把

```vue
            <el-table-column
              v-if="anyManaged"
              :label="t('common.actions')"
              min-width="290"
            >
              <template #default="{ row }: { row: RuntimeNode }">
                <div
```

改成：

```vue
            <el-table-column
              v-if="anyManaged"
              :label="t('common.actions')"
              min-width="350"
            >
              <template #default="{ row }: { row: RuntimeNode }">
                <div
```

在 `web/src/views/RuntimeNodesView.vue` 里，把

```vue
                  >
                    {{ t('runtimeSeats.manage') }}
                  </el-button>
                  <el-switch
                    :model-value="row.is_active"
                    :aria-label="t('runtimeNodes.enable')"
```

改成：

```vue
                  >
                    {{ t('runtimeSeats.manage') }}
                  </el-button>
                  <el-button
                    v-if="canManage"
                    text
                    type="primary"
                    :disabled="!boundBots(row)"
                    data-test="evacuate-runtime"
                    @click="evacuateNodeId = row.id"
                  >
                    {{ t('autoSwitch.evacuate.action') }}
                  </el-button>
                  <el-switch
                    :model-value="row.is_active"
                    :aria-label="t('runtimeNodes.enable')"
```

在 `web/src/views/RuntimeNodesView.vue` 里，把

```vue
      @update:visible="seatNodeId = $event ? seatNodeId : ''"
      @changed="refresh(true)"
    />
    <el-dialog
      v-model="editDialog"
      :title="t('runtimeNodes.edit')"
```

改成：

```vue
      @update:visible="seatNodeId = $event ? seatNodeId : ''"
      @changed="refresh(true)"
    />
    <RuntimeEvacuateDialog
      v-if="evacuateNode"
      :node="evacuateNode"
      :visible="!!evacuateNode"
      @update:visible="evacuateNodeId = $event ? evacuateNodeId : ''"
      @changed="refresh(true)"
    />
    <el-dialog
      v-model="editDialog"
      :title="t('runtimeNodes.edit')"
```

- [ ] **Step 6: 跑测试确认通过，并跑回归**

Run: `cd web && npx vitest run tests/RuntimeEvacuateDialog.spec.ts tests/RuntimeNodesView.spec.ts tests/RuntimeSeatsDialog.spec.ts tests/i18n.spec.ts && npx vue-tsc --noEmit && npx eslint src/components/RuntimeEvacuateDialog.vue src/api/runtimeNodes.ts src/views/RuntimeNodesView.vue tests/RuntimeEvacuateDialog.spec.ts tests/RuntimeNodesView.spec.ts; cd ..`
Expected: 全部通过，`vue-tsc` 与 `eslint` 没有输出。

- [ ] **Step 7: Commit**

```bash
git add web/src/components/RuntimeEvacuateDialog.vue web/src/api/runtimeNodes.ts web/src/views/RuntimeNodesView.vue web/tests/RuntimeEvacuateDialog.spec.ts web/tests/RuntimeNodesView.spec.ts
# 标题：feat(web): 运行时管理页可迁出节点上的员工（先看预览，确认后排作业）
git commit -F <提交信息文件>
```

---

### Task 8: 换运行时的预检——属于哪一层、各会话预计怎么接上

预检（`POST /api/admin/bots/{id}/workspace/switch-preview`）在第 3b、4b 期之后已经有 `rebind`（预计只改绑定）、`reauthorize`（要重新授权的 MCP 技能）、`env`（依赖目录预计怎么处理）。这个任务再加两项，都只看库里的状态、不连节点、不读对话内容（规则 19）：

- `tier`：候选分层里的第 2～5 层（同一种 AI 还是另一种，同一份工作目录还是另一份存储）；同一个实例、员工还没绑运行时为 `null`。「同一份目录」用预检已经得出的结论：探测出是共享盘（`shared`），或同一台节点上的同一个路径。
- `sessions`：有效期内的会话换过去之后预计怎么接上，按结论计数 `{"native", "summary", "text"}`；个人助理为 `null`。

`sessions` 的规则（按已实现的第 3b、5 期写的，是预计）：

| 情况 | 结论 |
|---|---|
| 没换实例（只换模型或目录） | 全部 `native` |
| 个人助理 | 不估（`null`） |
| 换了底座 | 部署配了摘要模型（`handoff.from_settings` 不是 `None`）、会话在 `min(handoff.ACTIVE_WITHIN, 有效期)` 之内聊过：`summary`；否则 `text` |
| 同底座、预计只改绑定（第 3b 期） | 这种 AI 的会话都 `native`，只有后台任务还在跑的那个 `text`（与 `rebind.carry_sessions` 的规则一致） |
| 同底座、普通切换 | 原运行时在线、这种 AI 支持搬会话文件（`SESSION_CAPABILITY`）、会话就是这种 AI 的：`native`；否则 `text` |

**Files:**
- Create: `coreman/core/bots/switch_outlook.py`
- Modify: `coreman/api/routers/bots_extra.py`（`workspace_switch_preview`）
- Modify: `coreman/admin_cli/bot_extras.py`（`switch_relay` 的预览输出）
- Modify: `web/src/api/workspace.ts`、`web/src/views/SwitchRelayDialog.vue`
- Create: `tests/integration/test_switch_outlook.py`
- Test: `tests/api/test_workspace_migration.py`（追加）、`tests/api/test_admin_cli_bot_extras.py`（三行断言）、`web/tests/SwitchRelayDialog.spec.ts`（追加）

**Interfaces:**
- Consumes（第 3b 期）：预检里的局部变量 `rebind_only`、`shared`、`source_online`、`directory`。（第 4b 期）：预检返回值末尾的 `env` 一项与函数开头的局部导入 `from coreman.core.bots import rebind, workspace_env`；命令行预览字段表里的 `("预计只改绑定", "rebind"), ("记忆快照", "memory_snapshot_at")`。（第 5 期）：`handoff.from_settings(settings)`、`handoff.ACTIVE_WITHIN`。已有的 `workspace_transfer.SESSION_CAPABILITY`、`rate_limit.allowed_providers`、`backend_of`、`sessions.list_for_bot`、`is_assistant`、`BackgroundRun`、设置项 `session_ttl_hours`。（任务 6）：文案 `autoSwitch.tiers.*`、`autoSwitch.preview.*`。
- Produces（`coreman/core/bots/switch_outlook.py`）：`tier_of(source, target, *, same_directory) -> int | None`；`async outlook(session, bot, target, directory, *, shared, source_online, rebind_only, summarizing, ttl_hours, now) -> {"tier": int | None, "sessions": {"native": int, "summary": int, "text": int} | None}`。
- Produces: 预检返回值多两项 `tier`、`sessions`；命令行预览多两行「属于哪一层」「会话预计怎么接上」。
- Produces（管理台）：`SwitchPreview.tier?`、`SwitchPreview.sessions?`；对话框里的 `data-test="switch-outlook"`（标题说哪一层，说明里是会话的计数）。

- [ ] **Step 1: 写失败的测试（领域函数）**

新建 `tests/integration/test_switch_outlook.py`：

```python
"""换运行时的预检：属于哪一层，各会话换过去之后怎么接上（预计）。"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.chat import handoff
from coreman.core.db.models import Bot, ChatSession, RelayServer, User
from tests.integration.auto_switch_helpers import other_relay
from tests.integration.evacuate_helpers import crew

NOW = datetime.now(UTC)


async def talk(
    session: AsyncSession, bot: Bot, key: str, *, backend: str = "claude", ago: timedelta
) -> ChatSession:
    row = ChatSession(
        bot_id=bot.id,
        session_key=key,
        relay_session_id=uuid.uuid4(),
        backend=backend,
        last_active_at=NOW - ago,
    )
    session.add(row)
    await session.flush()
    return row


async def look(  # type: ignore[no-untyped-def]
    session: AsyncSession, bot: Bot, target: RelayServer, directory: str | None = None, **kw
) -> dict:
    # 现导入：模块还不存在时是用例失败，不是整个文件收集出错。
    from coreman.core.bots import switch_outlook

    values = {
        "shared": False,
        "source_online": True,
        "rebind_only": False,
        "summarizing": False,
        "ttl_hours": 72,
        "now": NOW,
        **kw,
    }
    return await switch_outlook.outlook(
        session, bot, target, directory or "/data/other/sales_bot", **values
    )


async def test_tier_follows_backend_and_directory(db_session: AsyncSession) -> None:
    bots, relay, node = await crew(db_session)
    bot = bots[0]
    far = await other_relay(db_session, "node-2")
    far_codex = await other_relay(db_session, "node-3", "codex")
    here_codex = await other_relay(db_session, "node-1", "codex", node=node)

    assert (await look(db_session, bot, far))["tier"] == 3
    # 探测出是共享盘上的同一份目录。
    assert (await look(db_session, bot, far, shared=True))["tier"] == 2
    assert (await look(db_session, bot, far_codex))["tier"] == 5
    assert (await look(db_session, bot, far_codex, shared=True))["tier"] == 4
    # 本机的另一种 AI：还是原来那个目录才算同一份。
    assert (await look(db_session, bot, here_codex, bot.working_dir))["tier"] == 4
    assert (await look(db_session, bot, here_codex))["tier"] == 5
    # 同一个实例（只换模型或只换目录）不属于任何一层。
    assert (await look(db_session, bot, relay, bot.working_dir))["tier"] is None


async def test_same_backend_sessions_continue_natively_when_their_files_can_move(
    db_session: AsyncSession,
) -> None:
    bots, relay, _ = await crew(db_session)
    bot = bots[0]
    await talk(db_session, bot, "zs", ago=timedelta(hours=1))
    await talk(db_session, bot, "group-1", ago=timedelta(hours=30))
    # 过了有效期的会话下次本来就从头开始，不算。
    await talk(db_session, bot, "old", ago=timedelta(hours=80))
    target = await other_relay(db_session, "node-2")

    assert (await look(db_session, bot, target))["sessions"] == {
        "native": 2,
        "summary": 0,
        "text": 0,
    }
    # 原运行时离线：会话文件搬不过去，带对话原文。
    assert (await look(db_session, bot, target, source_online=False))["sessions"] == {
        "native": 0,
        "summary": 0,
        "text": 2,
    }
    # 没换实例：都还在原处。
    assert (await look(db_session, bot, relay, bot.working_dir))["sessions"]["native"] == 2
    # 有效期短一些，就只剩一小时前聊过的那一个。
    assert (await look(db_session, bot, target, ttl_hours=24))["sessions"]["native"] == 1


async def test_rebind_keeps_every_session_but_the_one_with_a_running_background_task(
    db_session: AsyncSession,
) -> None:
    from coreman.core.db.models import BackgroundRun

    bots, relay, _ = await crew(db_session)
    bot = bots[0]
    await talk(db_session, bot, "zs", ago=timedelta(hours=1))
    busy = await talk(db_session, bot, "group-1", ago=timedelta(hours=2))
    db_session.add(
        BackgroundRun(
            bot_id=bot.id,
            session_key="group-1",
            relay_session_id=busy.relay_session_id,
            relay_server_id=relay.id,
            origin_task_id=1,
            owner_platform_user_id="zhangsan",
            platform="wecom",
            chat_id="group-1",
            chat_type="group",
            state="running",
            deadline=NOW + timedelta(hours=1),
        )
    )
    await db_session.flush()
    target = await other_relay(db_session, "node-2")

    seen = await look(db_session, bot, target, shared=True, rebind_only=True, source_online=False)

    # 只改绑定不搬会话文件，原运行时在不在线不影响这个预计；后台任务还在跑的那个换新。
    assert seen == {"tier": 2, "sessions": {"native": 1, "summary": 0, "text": 1}}
    # 不是只改绑定时按搬会话文件算。
    assert (await look(db_session, bot, target, shared=True))["sessions"]["native"] == 2


async def test_another_backend_means_summary_or_text(db_session: AsyncSession) -> None:
    bots, _, _ = await crew(db_session)
    bot = bots[0]
    await talk(db_session, bot, "zs", ago=timedelta(hours=1))
    await talk(db_session, bot, "group-1", ago=timedelta(hours=40))
    # 超过了写摘要的时限（只给最近聊过的会话写），但还在会话有效期内。
    stale = handoff.ACTIVE_WITHIN + timedelta(hours=2)
    await talk(db_session, bot, "quiet", ago=stale)
    target = await other_relay(db_session, "node-2", "codex")

    # 没配摘要模型：都带对话原文。
    assert (await look(db_session, bot, target, ttl_hours=120))["sessions"] == {
        "native": 0,
        "summary": 0,
        "text": 3,
    }
    assert (await look(db_session, bot, target, ttl_hours=120, summarizing=True))["sessions"] == {
        "native": 0,
        "summary": 2,
        "text": 1,
    }
    # 会话有效期比写摘要的时限短时，按有效期算。
    assert (await look(db_session, bot, target, ttl_hours=24, summarizing=True))["sessions"] == {
        "native": 0,
        "summary": 1,
        "text": 0,
    }


async def test_personal_assistant_gets_no_session_outlook(db_session: AsyncSession) -> None:
    from tests.integration.assistant_helpers import into_assistant

    bots, _, _ = await crew(db_session)
    bot = bots[0]
    await talk(db_session, bot, "main", ago=timedelta(hours=1))
    owner = await db_session.get(User, bot.created_by)
    assert owner is not None
    bot.platform = "feishu"
    await into_assistant(db_session, bot, owner)
    target = await other_relay(db_session, "node-2")

    # 助理的会话不估（内容是封存的，换运行时也不带目录内容）；层照常给。
    assert await look(db_session, bot, target, summarizing=True) == {"tier": 3, "sessions": None}
```

- [ ] **Step 2: 写失败的测试（接口与命令行）**

`seed_bot`、`add_node_relay`、`login_existing`、`agent_client`、`User`、`uuid` 是这个文件里已有的；`app` 是 `tests/api/conftest.py` 里的夹具：

追加到 `tests/api/test_workspace_migration.py` 末尾：

```python


async def test_preview_says_which_tier_it_is_and_how_sessions_continue(
    app, client, db_session, monkeypatch
):
    """预检：这次切换属于候选分层里的哪一层，各会话换过去之后预计怎么接上（只看库里的状态）。"""
    from pydantic import SecretStr

    from coreman.core.bots import workspace_transfer
    from coreman.core.db.models import ChatSession

    bot, old, _ = await seed_bot(db_session, model="claude-sonnet-5-5")
    target = await add_node_relay(db_session, name="target")
    codex = await add_node_relay(db_session, name="other", provider="codex")
    db_session.add(
        ChatSession(
            bot_id=bot.id, session_key="zs", relay_session_id=uuid.uuid4(), backend="claude"
        )
    )
    await db_session.commit()
    seen: list[str] = []

    async def call(relay, cipher, operation, payload=None):
        assert operation in agent_client.OPERATIONS, operation
        seen.append(operation)
        if operation == "ping":
            return {"success": True, "workspace_protocol": 1}
        if operation == "workspace-info":
            return {"success": True, "exists": False, "empty": True, "owned": False}
        raise AssertionError(operation)

    monkeypatch.setattr(agent_client, "call_agent", call)
    monkeypatch.setattr(workspace_transfer, "call_agent", call)
    await login_existing(client, db_session, await db_session.get(User, bot.created_by))

    async def preview(relay):
        response = await client.post(
            f"/api/admin/bots/{bot.id}/workspace/switch-preview",
            json={"relay_server_id": str(relay.id)},
        )
        assert response.status_code == 200, response.text
        return response.json()["data"]

    # 同一种 AI、另一台节点上的空目录：第 3 层，会话文件预计跟着搬过去。
    data = await preview(target)
    assert data["tier"] == 3
    assert data["sessions"] == {"native": 1, "summary": 0, "text": 0}
    # 这两项只看库里的状态，没有为它们多连节点：目标一次 ping、一次目录信息，原运行时一次 ping。
    assert seen == ["ping", "workspace-info", "ping"]
    # 另一种 AI：第 5 层，会话换新；没配摘要模型时首轮带对话原文，配了预计带接续摘要。
    data = await preview(codex)
    assert data["tier"] == 5
    assert data["sessions"] == {"native": 0, "summary": 0, "text": 1}
    cfg = app.state.settings
    cfg.handoff_summary_base_url = "https://llm.example.com/v1"
    cfg.handoff_summary_model = "demo-model"
    cfg.handoff_summary_api_key = SecretStr("k")
    assert (await preview(codex))["sessions"] == {"native": 0, "summary": 1, "text": 0}
    # 预检不改任何东西。
    await db_session.refresh(bot)
    assert bot.relay_server_id == old.id
```

`tests/api/test_admin_cli_bot_extras.py` 的 `test_switch_relay_previews_first_and_approvers`，在第 4b 期加的「不提依赖目录」那条断言之后加：

在 `tests/api/test_admin_cli_bot_extras.py` 里，把

```python
    assert "换过去之后预计要在目标节点的 CLI 里重新授权：docs" in out
    # 环境跟着走没打开：不提依赖目录。
    assert "依赖目录" not in out
    await db_session.refresh(bot)
    assert bot.relay_server_id != target.id
    # 同一运行时只换模型：不预览目录，同样要 --yes 才执行
```

改成：

```python
    assert "换过去之后预计要在目标节点的 CLI 里重新授权：docs" in out
    # 环境跟着走没打开：不提依赖目录。
    assert "依赖目录" not in out
    # 预检里说明这次切换属于哪一层、各会话预计怎么接上（同一种 AI 的另一台节点，还没有会话）。
    assert "第 3 层：同一种 AI，另一份存储（要搬文件）" in out
    assert "会话预计怎么接上" in out
    await db_session.refresh(bot)
    assert bot.relay_server_id != target.id
    # 同一运行时只换模型：不预览目录，同样要 --yes 才执行
```

- [ ] **Step 3: 写失败的测试（对话框）**

在 `web/tests/SwitchRelayDialog.spec.ts` 里，把

```ts
      for (const locale of ['zh', 'en'] as const) expect(i18n.global.t(`workspaceFiles.${key}`, {}, { locale })).toMatch(locale === 'zh' ? /预计/ : /expect/i)
    }
  })
})
```

改成：

```ts
      for (const locale of ['zh', 'en'] as const) expect(i18n.global.t(`workspaceFiles.${key}`, {}, { locale })).toMatch(locale === 'zh' ? /预计/ : /expect/i)
    }
  })

  // 预检：说明这次切换属于哪一层，以及还在有效期内的会话换过去之后预计怎么接上。
  it('says which tier the switch is and how the sessions are expected to continue', async () => {
    const open = async (extra: Record<string, unknown>) => {
      vi.mocked(workspace.preview).mockClear().mockResolvedValueOnce({ ...fresh, ...extra } as never)
      const wrapper = mount(SwitchRelayDialog, {
        props: { bot: { id: 'b1', version: 1, relay_server_id: 'r1', model: 'vllm/claude-sonnet-4-6', backend: 'claude', working_dir: '/home/ai/project' } as never, visible: true },
        global: { plugins: [ElementPlus, i18n] }, attachTo: document.body,
      })
      await flushPromises()
      await (wrapper.vm as unknown as { pick: (id: string) => Promise<void> }).pick('r2')
      await flushPromises()
      return wrapper
    }
    const note = () => document.querySelector('[data-test="switch-outlook"]')
    let wrapper = await open({ tier: 5, sessions: { native: 0, summary: 2, text: 1 } })
    expect(note()!.textContent).toContain(i18n.global.t('autoSwitch.tiers.5'))
    expect(note()!.textContent).toContain(i18n.global.t('autoSwitch.preview.tierDetail.5'))
    expect(note()!.textContent).toContain(i18n.global.t('autoSwitch.preview.sessions.summary', { n: 2 }))
    expect(note()!.textContent).toContain(i18n.global.t('autoSwitch.preview.sessions.text', { n: 1 }))
    // 个数为 0 的不提。
    expect(note()!.textContent).not.toContain(i18n.global.t('autoSwitch.preview.sessions.native', { n: 0 }))
    expect(note()!.querySelector('.el-alert__description')).not.toBeNull()
    wrapper.unmount()
    document.body.innerHTML = ''
    // 没有还在有效期内的会话、个人助理（不估会话）：只说属于哪一层。
    for (const sessions of [{ native: 0, summary: 0, text: 0 }, null]) {
      wrapper = await open({ tier: 3, sessions })
      expect(note()!.textContent).toContain(i18n.global.t('autoSwitch.tiers.3'))
      expect(note()!.querySelector('.el-alert__description')).toBeNull()
      wrapper.unmount()
      document.body.innerHTML = ''
    }
    // 同一个实例（没有层）、升级前的服务端（不返回这两项）：不显示这一条。
    for (const extra of [{ tier: null, sessions: { native: 1, summary: 0, text: 0 } }, {}]) {
      wrapper = await open(extra)
      expect(note()).toBeNull()
      wrapper.unmount()
      document.body.innerHTML = ''
    }
    // 会话怎么接上是估的：文案里说明是预计。
    expect(i18n.global.t('autoSwitch.preview.sessionsNote', { parts: '' }, { locale: 'zh' })).toMatch(/预计/)
    expect(i18n.global.t('autoSwitch.preview.sessionsNote', { parts: '' }, { locale: 'en' })).toMatch(/estimate/i)
  })
})
```

- [ ] **Step 4: 跑测试确认失败**

Run: `uv run pytest tests/integration/test_switch_outlook.py -q`
Expected: 5 条全部 FAIL：`ImportError: cannot import name 'switch_outlook' from 'coreman.core.bots'`（在用例里现导入时报的，不是收集错误）。

Run: `uv run pytest tests/api/test_workspace_migration.py tests/api/test_admin_cli_bot_extras.py -q -k "which_tier or previews_first"`
Expected: 两条都 FAIL：预检返回值里没有 `tier`（`KeyError: 'tier'`）；命令行的预览里没有「第 3 层：同一种 AI，另一份存储（要搬文件）」。

Run: `cd web && npx vitest run tests/SwitchRelayDialog.spec.ts; cd ..`
Expected: 新加的那条 FAIL（找不到 `[data-test="switch-outlook"]`），其余 15 条 PASS。

- [ ] **Step 5: 领域函数**

新建 `coreman/core/bots/switch_outlook.py`：

```python
"""换运行时的预检里两项「换过去会怎样」的说明：这次切换属于候选分层里的哪一层，各会话换过去
之后怎么接上。只看库里此刻的状态，不连节点，不读对话内容——是预计，真正换的时候以实际为准。
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.assistants.records import is_assistant
from coreman.core.bots.workspace_transfer import SESSION_CAPABILITY
from coreman.core.chat import handoff, sessions
from coreman.core.chat.rate_limit import allowed_providers
from coreman.core.db.models import BackgroundRun, Bot, RelayServer
from coreman.core.relay.models import backend_of


def tier_of(source: RelayServer | None, target: RelayServer, *, same_directory: bool) -> int | None:
    """候选分层（见 `auto_switch.Candidate`）里的第 2～5 层：同一种底座还是另一种，同一份工作
    目录还是另一份存储。同一个实例（只换模型或只换目录）、员工还没绑运行时的为 None。"""
    if source is None or source.id == target.id:
        return None
    same_backend = target.model_provider in allowed_providers(source.model_provider)
    return (2 if same_directory else 3) if same_backend else (4 if same_directory else 5)


async def outlook(
    session: AsyncSession,
    bot: Bot,
    target: RelayServer,
    directory: str,
    *,
    shared: bool,
    source_online: bool,
    rebind_only: bool,
    summarizing: bool,
    ttl_hours: int,
    now: datetime,
) -> dict[str, Any]:
    """`tier`：属于哪一层。`sessions`：有效期内的各个会话换过去之后预计怎么接上，按结论计数——

    - `native`：原生续聊（同一个 relay 会话接着用）；
    - `summary`：换新会话，首轮带接续摘要（换了底座、部署配了摘要模型、最近聊过的会话）；
    - `text`：换新会话，首轮带最近的对话原文。

    `shared`、`source_online`、`rebind_only` 是预检已经得出的结论（目标是不是同一份目录、原运行时
    在不在线、这次预计是不是只改绑定），`summarizing` 是部署有没有配摘要模型。都是按规则估的，
    真正换的时候以实际为准：

    - 同底座的普通切换按「会话文件搬得过去」算（两端节点太旧、单个会话超过上限、搬的时候超时，
      实际会退回原文）；
    - 只改绑定时，这种 AI 的会话都留着，只有后台任务还在跑的那个换新（留着的里面，原实例之后
      连不上的实际会退回原文）；
    - 摘要是换过去之后各会话第一轮开轮前才写的，这里按「最近聊过」估（对话太少、含只给本人看的
      轮次或挂过本人个人工具、摘要接口没答上来时实际带原文）。

    个人助理的会话内容是封存的、换运行时不带目录内容：不估，`sessions` 为 None。
    """
    source = await session.get(RelayServer, bot.relay_server_id) if bot.relay_server_id else None
    same_node = bool(source and source.runtime_node_id == target.runtime_node_id)
    tier = tier_of(
        source, target, same_directory=shared or (same_node and directory == bot.working_dir)
    )
    if is_assistant(bot):
        return {"tier": tier, "sessions": None}
    backend = backend_of(bot.model, target.model_provider)
    rows = [
        row
        for row in await sessions.list_for_bot(session, bot.id)
        if row.last_active_at >= now - timedelta(hours=ttl_hours)
    ]
    counts = {"native": 0, "summary": 0, "text": 0}
    if source is None or source.id == target.id:
        # 没换实例：会话都还在原处。
        counts["native"] = len(rows)
        return {"tier": tier, "sessions": counts}
    if source.model_provider != target.model_provider:
        # 换了底座：原生会话带不过去。配了摘要模型时，最近聊过的会话首轮带摘要（与写摘要时的
        # 时限同一个，见 core/chat/handoff.py 的 ensure）。
        recent = now - min(handoff.ACTIVE_WITHIN, timedelta(hours=ttl_hours))
        for row in rows:
            counts["summary" if summarizing and row.last_active_at >= recent else "text"] += 1
        return {"tier": tier, "sessions": counts}
    if rebind_only:
        # 与只改绑定时处理会话的规则一致（rebind.carry_sessions）：后台任务还在跑的换新。
        running = set(
            await session.scalars(
                select(BackgroundRun.relay_session_id).where(
                    BackgroundRun.bot_id == bot.id, BackgroundRun.state == "running"
                )
            )
        )
        for row in rows:
            kept = row.backend == backend and row.relay_session_id not in running
            counts["native" if kept else "text"] += 1
        return {"tier": tier, "sessions": counts}
    # 会话文件搬得过去的前提：这种 AI 支持搬会话、原运行时在线。
    movable = source_online and target.model_provider in SESSION_CAPABILITY
    for row in rows:
        counts["native" if movable and row.backend == backend else "text"] += 1
    return {"tier": tier, "sessions": counts}
```

- [ ] **Step 6: 预检接口**

`coreman/api/routers/bots_extra.py` 的 `workspace_switch_preview`（三处：函数开头的两行局部导入；返回值末尾、第 4b 期的 `"env": env,` 之后加两项。`utcnow` 在这个文件开头已经导入）：

在 `coreman/api/routers/bots_extra.py` 里，把

```python
    user: User = Depends(current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    from coreman.core.bots import rebind, workspace_env
    from coreman.core.bots.permissions import relay_allowed_for_bot
    from coreman.core.bots.relay_policy import relay_available, relay_visible
    from coreman.core.bots.workspace_transfer import (
```

改成：

```python
    user: User = Depends(current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    from coreman.core.bots import rebind, switch_outlook, workspace_env
    from coreman.core.bots.permissions import relay_allowed_for_bot
    from coreman.core.bots.relay_policy import relay_available, relay_visible
    from coreman.core.bots.workspace_transfer import (
```

在 `coreman/api/routers/bots_extra.py` 里，把

```python
        shared_directory,
        target_path,
    )
    from coreman.core.knowledge.memory_transfer import active_counts
    from coreman.core.relay.agent_client import AgentError, call_agent

```

改成：

```python
        shared_directory,
        target_path,
    )
    from coreman.core.chat import handoff
    from coreman.core.knowledge.memory_transfer import active_counts
    from coreman.core.relay.agent_client import AgentError, call_agent

```

在 `coreman/api/routers/bots_extra.py` 里，把

```python
            # 依赖目录预计怎么处理：off 不涉及，carry 预计随文件带过去，reinstall 预计不带、
            # 员工换过去之后重装。真正换的时候才问节点，以那时的为准。
            "env": env,
        },
    }
```

改成：

```python
            # 依赖目录预计怎么处理：off 不涉及，carry 预计随文件带过去，reinstall 预计不带、
            # 员工换过去之后重装。真正换的时候才问节点，以那时的为准。
            "env": env,
            # 属于候选分层里的哪一层（tier），以及各会话换过去之后预计怎么接上（sessions）：只看
            # 库里的状态，不为它们连节点，是预计。
            **await switch_outlook.outlook(
                session,
                bot,
                target,
                directory,
                shared=shared,
                source_online=source_online,
                rebind_only=rebind_only,
                summarizing=handoff.from_settings(request.app.state.settings) is not None,
                ttl_hours=int(
                    await request.app.state.settings_store.get("session_ttl_hours", default=72)
                ),
                now=utcnow(),
            ),
        },
    }
```

- [ ] **Step 7: 命令行的预览**

`coreman/admin_cli/bot_extras.py`（两处：`switch_relay` 之前加文字表与两个小函数；预览的字段列表末尾、`("记忆快照", "memory_snapshot_at")` 之后加两行）：

在 `coreman/admin_cli/bot_extras.py` 里，把

```python
    p.add_argument("users", nargs="*", metavar="成员", help="登录名、邮箱、姓名或 id")


async def switch_relay(c: AdminClient, args: argparse.Namespace) -> int:
    bot = await c.bot(args.bot)
    target = await _relay(c, args.runtime)
```

改成：

```python
    p.add_argument("users", nargs="*", metavar="成员", help="登录名、邮箱、姓名或 id")


# 候选分层的第 2～5 层（第 1 层是换席位，不经过这条命令）。
SWITCH_TIER_TEXT = {
    2: "第 2 层：同一种 AI，同一份工作目录",
    3: "第 3 层：同一种 AI，另一份存储（要搬文件）",
    4: "第 4 层：另一种 AI，同一份工作目录（模型会变）",
    5: "第 5 层：另一种 AI，另一份存储（要搬文件，模型会变）",
}


def switch_tier_text(preview: dict[str, Any]) -> str:
    return SWITCH_TIER_TEXT.get(preview.get("tier") or 0, "-")


def switch_sessions_text(preview: dict[str, Any]) -> str:
    """预检里各会话换过去之后预计怎么接上。"""
    counts = preview.get("sessions") or {}
    parts = [
        f"{label} {counts[key]}"
        for key, label in (
            ("native", "原生续聊"),
            ("summary", "带接续摘要"),
            ("text", "带对话原文"),
        )
        if counts.get(key)
    ]
    return "、".join(parts) or "-"


async def switch_relay(c: AdminClient, args: argparse.Namespace) -> int:
    bot = await c.bot(args.bot)
    target = await _relay(c, args.runtime)
```

在 `coreman/admin_cli/bot_extras.py` 里，把

```python
                    ("与原目录共享", "shared"),
                    ("预计只改绑定", "rebind"),
                    ("记忆快照", "memory_snapshot_at"),
                ],
            )
            env = {
```

改成：

```python
                    ("与原目录共享", "shared"),
                    ("预计只改绑定", "rebind"),
                    ("记忆快照", "memory_snapshot_at"),
                    ("属于哪一层", switch_tier_text),
                    ("会话预计怎么接上", switch_sessions_text),
                ],
            )
            env = {
```

- [ ] **Step 8: 管理台**

`web/src/api/workspace.ts`：`SwitchPreview` 接口是一整行，在它末尾（第 4b 期加的 `env?: …` 之后、右花括号之前）加两个可选字段：

在 `web/src/api/workspace.ts` 里，把

```ts
export interface WorkspaceFile { content: string | null; data: string; size: number; hash: string; editable: boolean; eof: boolean }
export interface GitStatus { initialized: boolean; remote?: string; branch?: string; upstream?: string; ahead?: number | null; head?: { hash: string; subject: string; date: string } | null; files?: { path: string; status: string }[]; truncated?: boolean }
export interface GitDiff { path: string; diff: string; truncated: boolean }
export interface SwitchPreview { directory: string; exists: boolean; empty: boolean; owned: boolean; marked: boolean; source_online: boolean; shared: boolean; rebind?: boolean; memory_snapshot_at: string | null; active_tasks?: Record<string, number>; target_health?: string; target_health_detail?: string | null; reauthorize?: { skill_id: string; name: string }[]; reauthorize_console?: boolean; env?: 'off' | 'carry' | 'reinstall' }
const base = (id: string) => `/api/admin/bots/${id}/workspace`
export const workspace = {
  get: (id: string) => call<WorkspaceInfo>(http.get(base(id))),
```

改成：

```ts
export interface WorkspaceFile { content: string | null; data: string; size: number; hash: string; editable: boolean; eof: boolean }
export interface GitStatus { initialized: boolean; remote?: string; branch?: string; upstream?: string; ahead?: number | null; head?: { hash: string; subject: string; date: string } | null; files?: { path: string; status: string }[]; truncated?: boolean }
export interface GitDiff { path: string; diff: string; truncated: boolean }
export interface SwitchPreview { directory: string; exists: boolean; empty: boolean; owned: boolean; marked: boolean; source_online: boolean; shared: boolean; rebind?: boolean; memory_snapshot_at: string | null; active_tasks?: Record<string, number>; target_health?: string; target_health_detail?: string | null; reauthorize?: { skill_id: string; name: string }[]; reauthorize_console?: boolean; env?: 'off' | 'carry' | 'reinstall'; tier?: number | null; sessions?: { native: number; summary: number; text: number } | null }
const base = (id: string) => `/api/admin/bots/${id}/workspace`
export const workspace = {
  get: (id: string) => call<WorkspaceInfo>(http.get(base(id))),
```

`web/src/views/SwitchRelayDialog.vue`（两处：脚本里加两个计算属性；模板里加一条提示）：

在 `web/src/views/SwitchRelayDialog.vue` 里，把

```vue
const activeTasks = computed(() => Object.entries(preview.value?.active_tasks ?? {}).map(([kind, n]) => `${kind} ${n}`).join('、'))
const targetUnhealthy = computed(() => !!preview.value?.target_health && ['down', 'auth_fail', 'timeout'].includes(preview.value.target_health))
const reauthorize = computed(() => (preview.value?.reauthorize ?? []).map((item) => item.name).join('、'))
const moving = computed(() => !!targetId.value && (targetId.value !== props.bot.relay_server_id || targetDirectory.value !== props.bot.working_dir))
// 使用已有目录：本员工的，或没有任何员工认领（如另一套机器人系统在用的目录，直接接管）。
// 复制当前文件会整体覆盖目标目录，但不能覆盖其他员工的目录。
```

改成：

```vue
const activeTasks = computed(() => Object.entries(preview.value?.active_tasks ?? {}).map(([kind, n]) => `${kind} ${n}`).join('、'))
const targetUnhealthy = computed(() => !!preview.value?.target_health && ['down', 'auth_fail', 'timeout'].includes(preview.value.target_health))
const reauthorize = computed(() => (preview.value?.reauthorize ?? []).map((item) => item.name).join('、'))
/** 这次切换属于候选分层里的哪一层（2～5）；同一个实例、旧服务端没有这一项时为空。 */
const tierNote = computed(() => {
  const tier = preview.value?.tier
  return tier ? t('autoSwitch.preview.tier', { n: tier, name: t(`autoSwitch.tiers.${tier}`), detail: t(`autoSwitch.preview.tierDetail.${tier}`) }) : ''
})
/** 有效期内的各个会话换过去之后预计怎么接上（服务端按当前状态估的）；没有会话、个人助理时为空。 */
const sessionsNote = computed(() => {
  const counts = preview.value?.sessions
  if (!counts) return ''
  const parts = (['native', 'summary', 'text'] as const).filter(key => counts[key] > 0).map(key => t(`autoSwitch.preview.sessions.${key}`, { n: counts[key] }))
  return parts.length ? t('autoSwitch.preview.sessionsNote', { parts: parts.join(t('autoSwitch.preview.separator')) }) : ''
})
const moving = computed(() => !!targetId.value && (targetId.value !== props.bot.relay_server_id || targetDirectory.value !== props.bot.working_dir))
// 使用已有目录：本员工的，或没有任何员工认领（如另一套机器人系统在用的目录，直接接管）。
// 复制当前文件会整体覆盖目标目录，但不能覆盖其他员工的目录。
```

在 `web/src/views/SwitchRelayDialog.vue` 里，把

```vue
            :closable="false"
            data-test="switch-env"
          />
          <el-alert
            v-if="preview.rebind"
            :title="t('workspaceFiles.rebind')"
```

改成：

```vue
            :closable="false"
            data-test="switch-env"
          />
          <el-alert
            v-if="tierNote"
            :title="tierNote"
            :description="sessionsNote || undefined"
            type="info"
            :closable="false"
            data-test="switch-outlook"
          />
          <el-alert
            v-if="preview.rebind"
            :title="t('workspaceFiles.rebind')"
```

- [ ] **Step 9: 跑测试确认通过，并跑回归**

Run: `uv run pytest tests/integration/test_switch_outlook.py tests/api/test_workspace_migration.py tests/api/test_admin_cli_bot_extras.py tests/api/test_bots_extra.py tests/api/test_assistant_closed_features.py -q`
Expected: 全部 PASS。

Run: `cd web && npx vitest run tests/SwitchRelayDialog.spec.ts tests/i18n.spec.ts && npx vue-tsc --noEmit && npx eslint src/views/SwitchRelayDialog.vue src/api/workspace.ts tests/SwitchRelayDialog.spec.ts; cd ..`
Expected: 全部通过。

- [ ] **Step 10: `tests/unit` 整个目录**

Run: `uv run pytest tests/unit -q`
Expected: 全部 PASS（新模块没有引用内容表，台账不用改）。

- [ ] **Step 11: 静态检查**

Run: `uv run ruff check coreman tests/integration/test_switch_outlook.py tests/api/test_workspace_migration.py tests/api/test_admin_cli_bot_extras.py && uv run ruff format --check coreman tests/integration/test_switch_outlook.py tests/api/test_workspace_migration.py tests/api/test_admin_cli_bot_extras.py && uv run mypy coreman`

- [ ] **Step 12: Commit**

```bash
git add coreman/core/bots/switch_outlook.py coreman/api/routers/bots_extra.py coreman/admin_cli/bot_extras.py web/src/api/workspace.ts web/src/views/SwitchRelayDialog.vue tests/integration/test_switch_outlook.py tests/api/test_workspace_migration.py tests/api/test_admin_cli_bot_extras.py web/tests/SwitchRelayDialog.spec.ts
# 标题：feat(bots): 换运行时的预检说明属于哪一层、各会话预计怎么接上
git commit -F <提交信息文件>
```

---

### Task 9: 更新日志、功能文档与检查

**Files:**
- Modify: `CHANGELOG.md`（`## [Unreleased]` 下的 `### Added` 与 `### Changed`）
- Modify: `docs/features/runtime-auto-switch.md`（第 2b 期一节的一条已知局限改写；文件末尾加一节）
- Modify: `docs/admin-cli.md`（`auto-switch-log` 的例子；运行时一节）

- [ ] **Step 1: 更新日志**

`### Added` 的最前面加三条，`### Changed` 的最前面加一条（各一段，和相邻条目一样不换行）：

在 `CHANGELOG.md` 里，把

```markdown
## [Unreleased]

### Added

```

改成：

```markdown
## [Unreleased]

### Added

- Admin console page for automatic runtime switching (AI committee and platform admins; under platform management, next to runtime management). It lists the records in `auto_switch_events` with the trigger, the tier in words (seat switch, same backend, same backend on other storage, other backend, other backend on other storage), where the employee moved from and to, the outcome, whether the move was lossy, how long it took and the reason for a failure or skip; filters by employee, outcome, trigger and time range; expanding a row shows the ranked candidates stored with it. The top of the page shows the platform mode (with a link to settings for platform admins) and, read-only, the state of the other switches: session state mirror, incremental sync across storage, dependencies follow, and whether a handoff summary model is configured (as seen by the API process). The records API gains the `until` and `trigger` filters, and `GET /api/admin/auto-switch-events/gates` returns the switch states; `coreman bots auto-switch-log` gains `--until`, `--trigger` and `--gates`.
- Evacuate a runtime node. `POST /api/admin/runtime-nodes/{id}/evacuate` (AI committee and platform admins; `coreman runtimes evacuate <node> [--provider AI] [--cross-backend] [--dry-run]`, and an "Evacuate" action on the node row in the console that shows the plan before anything changes) picks a runtime on another node for every AI employee bound to the node and queues one switch job each. It is a manual action: it works whatever the platform switching mode is and ignores each employee's own switching setting. Targets come from the same ranking as automatic switching, with the admin who started it as the acting person, instances on other nodes only, the same account on another node allowed, recently failed targets avoided, and employees spread over the targets; candidates whose quota is unknown are used without probing. Another backend is used only when explicitly allowed (`cross_backend`, off by default); such moves are flagged before confirming and raise the existing cross-backend alert. Personal assistants are not moved (only their number is reported), and disabled employees, employees whose workspace is not ready and employees that already have a switch in flight are reported with the reason. Jobs carry `origin: "evacuate"`, run one at a time per evacuated node (a job whose turn has not come waits in the queue without fencing its employee, for at most six hours), re-check before acting (the employee is still on the original instance and the target is still usable), never take the bind-only shortcut (so that nothing of the employee stays behind on the node), pre-sync before fencing like a console switch only while the employee's current account still has quota, send no chat receipt, are audited under the admin (`bot.switch_relay`, plus one `runtime.evacuate` per request) and are logged in `auto_switch_events` with trigger `manual_evacuate`. The response also counts what employees that already left by a bind-only switch still keep on the node (sessions not yet brought over, running background tasks). All platform processes must be upgraded before the first evacuation. No migration, no new setting, no node upgrade.
- The switch pre-flight (`POST /api/admin/bots/{id}/workspace/switch-preview`, the switch dialog and `coreman bots switch-relay` without `--yes`) now says which tier the switch is (`tier`, 2 to 5) and how the employee's live sessions are expected to continue (`sessions`: counts of sessions that continue natively, start fresh with a handoff summary, or start fresh with the recent conversation as text; `null` for personal assistants). Both are estimates from what the platform has stored; no node is contacted for them and no conversation content is read.
```

在 `CHANGELOG.md` 里，把

```markdown
- Unattended switching decisions treat the employee's creator as a plain member. `plan_switch` without an acting person, and the validation of automatic switches, no longer use the creator's manager role: runtimes visible to admins only and other teams' runtimes are never automatic targets, while public-pool runtimes, runtimes of the employee's or the creator's team and the creator's own private runtimes are. This also changes the plans recorded while `auto_switch_mode` is `observe`. The switch card, which a person clicks, and manual switches by an administrator still use that person's permissions.
```

改成：

```markdown
- Messages parked waiting for runtime quota no longer wait for the recorded time once the employee's account has changed. After a seat switch (manual or automatic) every employee on that instance, and after a runtime switch (quota card, console, CLI, automatic switching including the on-the-spot rebind, or a node evacuation) that employee, has its queued tasks that carry the quota-wait marker brought forward to now; when claimed again they check the quota as usual and wait again if there still is none, without telling the user a second time. Not covered: adding a seat without switching to it, and personal assistants (their task payloads are sealed, so the marker cannot be matched).
- Unattended switching decisions treat the employee's creator as a plain member. `plan_switch` without an acting person, and the validation of automatic switches, no longer use the creator's manager role: runtimes visible to admins only and other teams' runtimes are never automatic targets, while public-pool runtimes, runtimes of the employee's or the creator's team and the creator's own private runtimes are. This also changes the plans recorded while `auto_switch_mode` is `observe`. The switch card, which a person clicks, and manual switches by an administrator still use that person's permissions.
```

- [ ] **Step 2: 功能文档**

「自动切换（第 2b 期）」一节的「已知局限」里改写一条；「工具轨迹与跨底座的接续摘要（第 5 期）」一节的「已知局限」里，说管理台看不到摘要是否启用的那一条改写（记录页顶上现在显示）；并在文件末尾（前面各期的小节之后）加「管理台（第 6 期）」一节：

在 `docs/features/runtime-auto-switch.md` 里，把

```markdown
- 一条在等额度的消息会一直排到预计恢复的时间，即使管理员在这期间加了席位或把员工换到了别处；同一会话里要排在它后面处理的消息也跟着等。
- 被打断那一次已经生成的文件附在那行状态下面发出，续跑可能再生成一遍。
```

改成：

```markdown
- 一条在等额度的消息会排到预计恢复的时间。这期间员工所在的实例换了席位、或员工被换到了别的运行时（手动、迁出、自动排的切换作业或自动切换当场只改绑定），它会立刻被重新认领（见「管理台（第 6 期）」）；只是加了席位而没有换、以及个人助理的消息，仍等到原定时间。同一会话里要排在它后面处理的消息跟着它等。
- 被打断那一次已经生成的文件附在那行状态下面发出，续跑可能再生成一遍。
```

在 `docs/features/runtime-auto-switch.md` 里，把

```markdown
- 配置在环境变量里，管理台看不到是否启用；可以从 worker 日志里的 `handoff_summary`（`outcome` 为 `written`、`failed`、`unusable`、`skipped`、`paused`、`stale`）判断。
- **没有在真实的模型接口和真实运行时上验证过。** 见下面的清单。
```

改成：

```markdown
- 配置在环境变量里。管理台只在自动切换记录页顶上显示 api 进程读到的这三项是否都填了（第 6 期），真正用它的是 worker 进程，两类进程配得不一样时那里不准；有没有在工作可以从 worker 日志里的 `handoff_summary`（`outcome` 为 `written`、`failed`、`unusable`、`skipped`、`paused`、`stale`）判断。
- **没有在真实的模型接口和真实运行时上验证过。** 见下面的清单。
```

追加到 `docs/features/runtime-auto-switch.md` 末尾：

````markdown

## 管理台（第 6 期）

这一期只动平台和管理台：没有迁移，没有新的设置项，不需要升级运行时节点。

### 自动切换记录页

「平台管理 → 自动切换记录」（`/auto-switch`），AI 委员会与平台管理员可见。内容与 `coreman bots auto-switch-log` 相同，都来自 `auto_switch_events`（保留 90 天，个人助理的不列）。

- 每行是一次决定：时间、员工、原因（开轮前 / 轮中撞限 / 手动迁出）、层、从哪到哪、结果、是否有损、耗时、说明（失败或跳过的原因；在等额度的写预计恢复时间）。
- 层写成文字：换席位、同底座、同底座跨存储、跨底座、跨底座跨存储，对应「怎么排候选」里的第 1～5 层。「底座」指 AI 的种类：同底座是换到同一种 AI 的别的实例，跨底座是换到另一种 AI，模型会变。
- 可以按员工、结果、原因、时间范围筛选；筛选条件写在地址栏里，刷新后还在。
- 展开一行看当时排好的候选（最多保留前 20 个）：每个候选的层、去向、余量、已绑员工数，以及「有损」「只改绑定」「先读额度」这些标记（都是排方案时的提示）。切换作业的结论（已切换 / 失败 / 跳过）不存候选，只写当时有几个。
- 顶上一栏是开关的状态：全平台档位（平台管理员有去「平台设置」的链接）；另外四项只显示——会话状态镜像（`session_state_mirror`）、跨存储增量同步（`workspace_delta_sync`）、依赖目录跟着走（`workspace_env_carry`）、跨底座接续摘要（有没有配 `HANDOFF_SUMMARY_*` 三个环境变量）。前三项仍用 `coreman settings set <设置项>=on` 或设置接口修改。前三项读的是进程里 60 秒的设置缓存，刚改完最多晚一分钟；接续摘要那一项看的是 api 进程自己的环境变量，而真正用它的是 worker 进程——两类进程的环境变量配得不一样时，这里显示的不代表实际。
- 一条记录都没有时会说明原因：筛选没有命中；全平台档位是「关」（不自动换也不记录）；或者只是还没发生过。

接口：`GET /api/admin/auto-switch-events` 多了 `until`（结束时间）与 `trigger`（原因）两个筛选；`GET /api/admin/auto-switch-events/gates` 返回上面那一栏的数据。命令行：`coreman bots auto-switch-log` 多了 `--until`、`--trigger`，`--gates` 只看上面那一栏。

### 迁出节点

维护一台机器、或要下线一台节点之前，把上面的 AI 员工全部换到别的节点：运行时管理页节点行上的「迁出」，或者

```bash
coreman runtimes evacuate node-1 --dry-run          # 只看每位员工会换到哪，什么都不改
coreman runtimes evacuate node-1 --yes              # 排切换作业
coreman runtimes evacuate node-1 --provider claude --yes   # 只迁这种 AI 上的员工
coreman runtimes evacuate node-1 --cross-backend --yes     # 同一种 AI 没处去的员工允许换到另一种 AI
```

AI 委员会与平台管理员可用（与席位管理同一组角色）。管理台点「迁出」先看到的是预览：每位员工会换到哪台、属于哪一层、哪些迁不了及原因；点确认之前不改任何东西。

平台对节点上的每位员工做一次「怎么排候选」，然后给它排一个切换作业——与管理台手动切换是同一个流程：员工此刻的账号还能用时，隔离之前先预同步（「跨存储增量同步」开着、目标上已有这位员工的副本时；账号已经用完的员工本来就干不了活，一开始就隔离），等员工手上这一轮结束，再搬文件和会话、改绑定。和自动切换的不同之处：

- 这是人发起的：不看全平台档位，也不看员工自己的「额度用完时自动换运行时」设置（设成「不换」「只换席位」的照样迁）。
- 目标按发起迁出的管理员的身份过可见性与团队策略，和他手动切换时一样。所以管理者发起的迁出可以把员工放到「仅管理员可见」或别的团队的运行时上；别人的私有运行时不会被选。
- 只选别的节点上的运行时：换席位、本机的另一种 AI 都不算迁出。
- 另一台节点上登录着同一个账号的运行时可以去（自动切换不会换回同一个账号，因为那是它刚用完的）；账号已知用完的照旧不选。
- **默认只换到同一种 AI。** 同一种 AI 没有可去之处的员工留在原处，结果里说明「只有另一种 AI 的运行时可去」。勾选「允许换到另一种 AI」（命令行 `--cross-backend`）之后这些员工才会换过去：模型会变、原来的会话带不过去，预览里标「有损」并单独提醒，换成之后照旧触发「有 AI 员工被换到了另一种 AI」的告警。
- 余量不知道的运行时不先读额度，排在同一层有余量的后面，轮到了就用。
- 同一批里的员工会分散到几个目标上；这位员工半小时内失败过的目标先不选，所以失败后再迁一次会换一个目标。
- **同一台节点迁出的作业一个一个做。** 节点上的目录操作本来就是串行的，一起开始只会让排在后面的员工隔离着干等前面的搬完，等久了还会超时白等一场。排在后面的作业每 30 秒看一次前面的做完没有，不占任务槽位；轮到之前员工照常在原节点上工作，但已经算「有切换在进行」，不能再手动切换（要先取消那个作业：`POST /api/admin/bots/{id}/switch-jobs/{作业}/cancel`，作业号在迁出的结果里）。从排上算起等了 6 小时还没轮到的作业不做了，记成跳过。
- **迁出从不「只改绑定」。** 目标看得到同一份工作目录时，手动切换和自动切换会只改绑定（第 3b 期）：手上的轮次、后台任务留在原节点上跑完，没接过来的会话要等各自的下一轮才从原节点取。迁出是为了让原节点可以停，所以照原来的流程换：隔离、等手上这一轮结束、把会话搬过去、关掉还在后台阶段的会话；这位员工之前只改绑定时留在更早的节点上、还没接过来的会话也在这时取过来。代价是这段时间它的新消息排队等着，不像只改绑定那样立即生效。

不迁的：

- 个人助理——它换运行时不带目录内容，而且只有所有者本人能给它换。结果里只报个数。
- 已停用的员工（要迁请手动切换）、工作目录不是就绪状态的员工、已经有切换在进行的员工，逐个列出原因。
- 没有可去的地方的员工（别的节点上没有它能用、且有余量的运行时，或只有另一种 AI 的而这次没有允许）。

节点必须在线：换运行时要从它读取员工的工作目录与记忆。已经连不上的节点只能逐个员工手动切换，并选择「使用已有目录」。正在排空的节点可以迁——先排空、再迁出，正是维护前的做法。

**停掉节点之前再看一眼。** 迁出只管此刻还绑在这台节点上的员工。之前只改绑定换走的员工可能还有东西留在这台节点上：没接过去的会话（它们各自的下一轮才从这台节点取），和还在这台节点上跑的后台任务。预览和结果里会给出这两个数（都是上限：作废了的记号也数在内）；不是零的时候，停掉节点之后那些会话的下一轮退回带对话原文续接，后台任务中断。等它们各自聊过一轮、后台任务结束之后再停，或者接受这个结果。这两个数不包括正在这台节点上跑的普通轮次：停机前在「平台运行状态」里确认没有进行中的任务。

结果在哪看：

- 每位员工的作业结束后在自动切换记录里有一条，原因是「手动迁出」：已切换、失败（原因在说明里）、或跳过（作业开始时发现员工已经被换走，目标已经离线、在下线、状态异常、账号额度用完，或排队等了太久）。迁出对话框执行之后有「查看这次迁出的记录」。
- 审计：这次请求记一条 `runtime.evacuate`；每位员工换过去时记一条 `bot.switch_relay`，操作人是发起迁出的管理员。
- 聊天里不发任何回执。换了模型的也不加「额度原因，已改用〈模型〉接着处理」那一句（那句话说的是额度）。
- 没有候选、被跳过的员工只出现在这次请求的返回里（对话框里的列表、命令行的输出），不进记录。被取消的作业、进程中断被看护收走的作业也不进记录（看切换作业本身）。

已知局限：

- 没有「一键取消这次迁出」：要停下来得逐个取消还排着的作业。
- 一个作业等员工手上很长的一轮时，排在它后面的都等着（每个作业自己有时限：预同步最长 20 分钟，隔离之后约 25 分钟；取消挡路的那个，后面的就接着做）。
- 已停用的员工不迁，节点上还绑着它们时删不掉节点。
- 预览时挑的目标和执行时挑的可能不一样（两次各排一遍）；执行的结果里是实际排上的。

### 换运行时的预检

换运行时的对话框选中目标之后、`coreman bots switch-relay` 不带 `--yes` 时，除了前几期已有的内容（预计只改绑定、要重新授权的 MCP 技能、依赖目录预计怎么处理），再说明两件事：

- **属于哪一层**：同一种 AI 还是另一种，目标看得到同一份工作目录还是另一份存储（第 2～5 层）。
- **各会话预计怎么接上**：还在有效期内的会话里，几个原生续聊，几个换新会话并在首轮带接续摘要，几个换新会话并在首轮带最近的对话原文。

这两项都是按平台库里此刻的状态估的，不为它们连节点，也不读对话内容，真正换的时候以实际为准：

- 同一种 AI 的普通切换按「会话文件搬得过去」算；两端节点太旧、单个会话的文件超过上限、搬的时候超时，那个会话实际会退回带原文。
- 预计只改绑定时，这种 AI 的会话都算原生续聊，只有后台任务还在跑的那个算换新；留着的会话里，原实例之后连不上的实际会退回带原文。
- 换到另一种 AI 时，api 进程读到了摘要模型的配置、最近 3 天（会话有效期更短时按有效期）聊过的会话算带摘要。摘要是换过去之后各会话第一轮开轮前才写的：对话不足 3 轮、含只给本人看的轮次或挂过本人的个人工具、摘要接口没答上来时，实际带原文。
- 个人助理不估会话（它的对话内容是封存的，换运行时也不带目录内容），只说属于哪一层。

预检不估要同步的数据量：平台没有存文件清单，现算要两台节点各走一遍目录。

### 等额度的消息提前

哪儿都没有余量时，消息会排到预计额度恢复的时间。从这一期起，员工的账号一换，这些消息就立刻被重新认领：

- 节点换了席位（管理台手动换，或自动换席位）：这个实例上所有员工等额度的消息；
- 员工换了运行时（切换卡片、管理台、命令行、自动排的切换作业、自动切换当场只改绑定、迁出）：这位员工等额度的消息。

重新认领时照常先看额度：新账号有余量就直接处理；还是没有就接着等，不会再告诉使用者一次。定时任务、撞限之后排着的续跑也一样被提前；续跑被提前之后新账号也没有余量时，会用掉它三次续跑里的一次。

没有覆盖的：只是加了席位、没有任何员工被换过去；个人助理的消息（它的任务内容是封存的，平台筛不出哪些在等额度）。

### 升级说明

没有迁移，没有新的设置项，不需要升级运行时节点。**平台各进程（api、worker、scheduler）都升级完再用迁出**：

- 旧版本的 worker 不认识迁出排的作业，会把它当成切换卡片排的作业直接换——不排队、不复查、不记进自动切换记录，目标看得到同一份目录时还会只改绑定。
- 旧版本的 scheduler 收走一个中断的迁出作业时会把它当成一轮对话：给这位员工补一条「超时」的对话记录。

回滚到上一个版本之前，先取消还排着的迁出作业。

### 没有验证过的

这一期的自动化测试用的都是假节点和模拟的浏览器环境。上线前在真实环境里看一遍：

1. 记录页在真实数据下的排版（长的运行时名与账号、展开后的候选表、窄屏），三种语言的文案（日文、英文是翻译稿）。
2. 迁出一台真实节点：作业确实一个一个做，排在后面的员工在轮到之前照常工作；员工正在跑长任务时作业等它结束，取消它之后下一个接着做；目标是共享盘上的节点时没有只改绑定，换完之后原节点上没有这位员工的轮次、后台任务和待接的会话；换到另一种 AI（勾选之后）首轮的续接。
3. 员工很多的节点，预览与执行的请求各要多久（逐个员工校验，管理台的请求超时放到了 5 分钟）。
4. 预览里「留在这台节点上的会话与后台任务」的数与实际是否相符。
5. 换了席位或运行时之后，真实排着等额度的消息是否立刻被处理。
6. 预检里「各会话预计怎么接上」与切换后的实际是否相符。
````

- [ ] **Step 3: 命令行文档**

在 `docs/admin-cli.md` 里，把

````markdown
```bash
coreman bots auto-switch-log                                  # 最新的在前，默认 50 条
coreman bots auto-switch-log --bot sales_bot --outcome observed --since 2026-01-01T00:00:00Z
```

每行是一次决定：时间、员工、原因、从哪个运行时与席位、会换到（或已换到）第几层的哪里、结果。见 `docs/features/runtime-auto-switch.md`。
````

改成：

````markdown
```bash
coreman bots auto-switch-log                                  # 最新的在前，默认 50 条
coreman bots auto-switch-log --bot sales_bot --outcome observed --since 2026-01-01T00:00:00Z
coreman bots auto-switch-log --trigger manual_evacuate --until 2026-01-02T00:00:00Z
coreman bots auto-switch-log --gates                        # 档位与相关开关此刻的状态
```

每行是一次决定：时间、员工、原因、从哪个运行时与席位、会换到（或已换到）第几层的哪里、结果。见 `docs/features/runtime-auto-switch.md`。
````

在 `docs/admin-cli.md` 里，把

```markdown
coreman runtimes set node-1 --team sales           # 分配给团队；--team "" 改回公共池
coreman runtimes set node-1 --workspace-root /data/ai   # 节点在线且没有 AI 员工在用时才能改，由节点确认后生效
coreman runtimes delete node-1 --yes               # 仍有 AI 员工使用（含迁移目标）时拒绝

coreman runtimes link-create --name laptop --visibility private
coreman runtimes link-create --proxy http://proxy.example.com:3128 --git-host git.example.com --ca-file ca.pem
```

改成：

```markdown
coreman runtimes set node-1 --team sales           # 分配给团队；--team "" 改回公共池
coreman runtimes set node-1 --workspace-root /data/ai   # 节点在线且没有 AI 员工在用时才能改，由节点确认后生效
coreman runtimes delete node-1 --yes               # 仍有 AI 员工使用（含迁移目标）时拒绝
coreman runtimes evacuate node-1 --dry-run         # 只看每位 AI 员工会换到哪个节点，什么都不改
coreman runtimes evacuate node-1 --yes             # 给每位员工排一个切换作业；--provider claude 只迁一种 AI

coreman runtimes link-create --name laptop --visibility private
coreman runtimes link-create --proxy http://proxy.example.com:3128 --git-host git.example.com --ca-file ca.pem
```

在 `docs/admin-cli.md` 里，把

```markdown

`link-create` 打印一行安装命令，在要注册的主机上执行即可；链接 24 小时内有效，只能用一次。

### 席位

一个节点上同一种 AI 可以登录多个账号（席位），由 AI 委员会或平台管理员管理。节点须在线并已升级到支持席位的版本。席位用标识或名称指代，默认席位写 `default`。
```

改成：

```markdown

`link-create` 打印一行安装命令，在要注册的主机上执行即可；链接 24 小时内有效，只能用一次。

`evacuate` 把节点上的 AI 员工全部换到别的节点（AI 委员会与平台管理员；节点须在线）：每位员工排一个切换作业，同一台节点的作业一个一个做，进度与结果用 `coreman bots auto-switch-log` 或 `coreman bots switch-job` 查看。默认只换到同一种 AI 的运行时，`--cross-backend` 才允许换到另一种 AI（模型会变）。个人助理不迁，只报个数。怎么挑目标、哪些员工迁不了、停掉节点之前要看什么，见 `docs/features/runtime-auto-switch.md`。

### 席位

一个节点上同一种 AI 可以登录多个账号（席位），由 AI 委员会或平台管理员管理。节点须在线并已升级到支持席位的版本。席位用标识或名称指代，默认席位写 `default`。
```

- [ ] **Step 4: 全部静态检查与管理台的全部用例**

Run: `uv run ruff check coreman tests && uv run ruff format --check coreman tests && uv run mypy coreman`
Expected: 全部通过。

Run: `cd web && npx vitest run && npx vue-tsc --noEmit && npx eslint src tests; cd ..`
Expected: 全部通过（管理台的全部用例约十几秒；个别已有用例会在输出里打印一段网络连接报错，不影响结果）。

Run: `uv run pytest tests/unit -q`
Expected: 全部 PASS。

不要跑整个 pytest 测试集（CI 会跑），不 push，不开 PR。

- [ ] **Step 5: Commit**

```bash
git add CHANGELOG.md docs/features/runtime-auto-switch.md docs/admin-cli.md
# 标题：docs: 运行时全自动切换第 6 期——管理台的记录页、迁出节点、预检补全
git commit -F <提交信息文件>
```

---

## Self-Review

**1. 规格与简报的覆盖**

- 简报第 1 条（记录页：列、层写成文字、筛选、展开方案、角色、菜单位置）→ 任务 1（接口的 `until` / `trigger`、命令行跟着加）、任务 6。
- 简报第 2 条（档位醒目显示并链接到修改处；另外三个开关与接续摘要的只读状态）→ 任务 1（`/gates`）、任务 6。接续摘要是否配置按接口进程自己读到的 `HANDOFF_SUMMARY_*` 判断（规则 17）。
- 简报第 3 条（迁出：接口、角色、`plan_switch` 限定别的节点上的实例、`origin: "evacuate"`、记录里的 `manual_evacuate`、每位员工的结果、不看档位、尊重切换的校验、个人助理跳过、预览参数、节点行上的按钮与确认对话框、命令行）→ 任务 2、3、4、7。「个人助理列出」落实为只报个数（规则 4）；另一种 AI 默认不去、要明确允许（规则 5）；同一台节点的作业一个一个做（规则 11）；从不只改绑定（规则 12）。
- 简报第 4 条（预检补全）→ 任务 8 只补 `tier` 与 `sessions`；只改绑定（第 3b 期）、MCP 重新授权与依赖目录（第 4b 期）已有，不重做；数据量不估（规则 19）。
- 简报第 5 条（每位员工的设置与席位「刷新额度」可达、一致）→ 核对过入口、接口、命令行都在，不改（规则 22）。
- 第 2b 期留下的小事（等额度的消息提前）→ 任务 5，四处调用（规则 16）。
- 测试：迁出的预览、执行、个人助理、被挡下的员工、角色（任务 2、3、4）；记录页的渲染、筛选、展开，迁出对话框的流程，预检的新内容（任务 6、7、8）；新文案三种语言（任务 6，由 `tests/i18n.spec.ts` 把关）。

**2. 逐条走过的端到端情形（都有用例）**

| 情形 | 结论 | 用例 |
|---|---|---|
| 员工手上有一轮在跑 | 照样排作业；作业开始后先预同步、再隔离、等这一轮结束（现有流程） | `test_an_employee_in_the_middle_of_a_turn_still_gets_a_job` |
| 员工正在迁移，或已有切换作业排着 | 跳过，原因「已有切换或工作目录操作在进行」 | `test_employees_that_cannot_move_are_reported_with_the_reason` |
| 员工有一条等额度的消息排着 | 排作业时不动它；作业换成之后提前到现在 | `test_messages_parked_for_quota_are_woken_once_the_employee_has_moved` |
| 两位管理员同时迁同一台节点 | 每位员工只有一个作业 | `test_two_admins_evacuating_at_once_queue_one_job_per_employee`、`test_second_evacuation_of_the_same_node_adds_nothing` |
| 三十位员工、两个目标 | 各十五位；作业一次排完 | `test_thirty_employees_are_spread_over_two_targets` |
| 同一台节点的几个作业同时被认领 | 号最小的先做，后面的放回队列，前面的结束了才轮到 | `test_jobs_of_one_node_run_one_at_a_time`、`test_jobs_of_one_node_go_one_at_a_time` |
| 排着等的作业被取消 / 等过 6 小时 | 按取消收尾 / 记成跳过，员工不动 | `test_job_asked_to_cancel_while_waiting_its_turn_ends_cancelled`、`test_job_that_waited_too_long_for_its_turn_stands_down` |
| 作业排着的时候员工被手动换走，或目标离线、异常、额度用完 | 作业不换，记成跳过 | `test_job_stands_down_when_the_employee_moved_or_the_target_became_unusable` |
| 全平台档位关着、原账号没用完 | 照样迁，先预同步 | `test_job_moves_the_employee_and_records_a_manual_evacuation` |
| 员工此刻的账号已经用完 | 照样迁，不预同步，一开始就隔离 | `test_employee_whose_account_ran_out_is_fenced_at_once` |
| 目标看得到同一份目录、镜像开着 | 迁出不只改绑定、不探测；管理台的作业照旧只改绑定 | `test_an_evacuation_never_only_rebinds` |
| 只能换到另一种 AI | 不允许时留在原处并说明；允许了才换，标有损，照样告警，不加「额度原因」那句 | `test_only_another_backend_left_is_used_and_marked_lossy`、`test_evacuation_to_another_backend_alerts_but_adds_no_quota_notice` |
| 作业失败 | 记在那个目标上；再迁一次先不选它 | `test_job_that_fails_is_recorded_against_its_target_only` |
| 作业中途异常 / 进程没了 | 解除隔离、换掉预同步的进度；不补对话记录、不发话 | `test_unexpected_error_in_an_evacuation_job_is_recorded_and_clears_the_presync`、`test_lost_evacuation_job_releases_the_fence_without_telling_anyone` |
| 已经只改绑定换走的员工还在这台节点上留着会话与后台任务 | 报告里给出两个数 | `test_report_counts_what_employees_that_already_left_still_keep_on_the_node` |

**3. 占位符扫描**：没有 TBD / TODO；每个改代码的步骤都给了完整代码或改动块；没有迁移编号要填。

**4. 名字与签名的一致性**：`evacuate.evacuate(factory, *, node_id, provider, actor_id, dry_run, cross_backend=False, ip, now)`（任务 2 定义，任务 4 的接口与测试公共件 `run` 调用）；`evacuate.ahead` / `expired` / `recheck(session, bot, payload, now, *, task_id) -> bool`（任务 2 定义，任务 3 的处理器调用）；`auto_switch_act.recheck_target` / `tried_targets` / `PLACED_ORIGINS`（任务 2）；`switch_relay(allow_rebind=)`（任务 3）；`tasks.wake_quota_waiters(session, *, bot_id=None, relay_id=None)`（任务 5 定义并在四处调用）；`switch_outlook.outlook(session, bot, target, directory, *, shared, source_online, rebind_only, summarizing, ttl_hours, now)`（任务 8 定义并在预检接口调用）；前端 `runtimeNodes.evacuate(id, { provider, cross_backend }, dryRun)`（任务 7）、`autoSwitch.list` / `gates`（任务 6）；文案 `autoSwitch.*`（任务 6 定义，任务 7、8 使用）。接口返回的 `items[].target` 的键与前端类型 `EvacuateItem['target']` 一致（`relay_id`、`runtime`、`provider`、`account`、`tier`、`lossy`、`capacity`）。
