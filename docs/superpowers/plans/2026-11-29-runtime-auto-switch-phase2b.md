# 运行时全自动切换 · 第 2b 期（动手）Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use subagent-driven-development (recommended) or executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 全平台档位设为 `on` 时，运行时账号的额度用完不再需要人操作：平台自己换席位或换实例，被打断的那条消息自动续上；哪儿都没有余量时排队等额度恢复。档位是默认的 `observe` 或 `off` 时，一切和第 2a 期完全相同。

**Architecture:** 一个入口 `ensure_capacity`（`coreman/core/bots/auto_switch_act.py`）回答「这一轮该怎么办」：当前席位的账号没用完就照常跑；用完了按第 2a 期的 `plan_switch` 依次试候选——换席位当场完成（领域函数 `seat_switch.activate`，同一台节点一次只换一个），换实例是排一个现有的 `relay_switch` 作业（载荷 `origin=auto`）；都不行就算出最早的恢复时间。排方案只读库、不取锁，所以每一步动手之前都按库里此刻的状态重新看一遍（拿到席位锁之后、锁住员工排作业时、作业开始执行时）。两个触发点调用它：开轮前（`ChatTaskHandler._prepare`，定时任务在执行前）和轮中撞限（收尾时），都经带时限、出错不外抛的 `ensure_within`：自动切换出错或太慢时，这一轮照第 2a 期的方式收尾。撞限的一轮只留一行状态，然后在同一个会话里另排一轮把原消息做完。每次尝试记一条 `auto_switch_events`；三种告警由调度器按这些记录评估。

**Tech Stack:** Python 3.12 + SQLAlchemy（异步）+ Alembic + FastAPI + pytest；PostgreSQL（事务级咨询锁）。

**Spec:** `docs/superpowers/specs/2026-11-28-runtime-auto-switch.md`（§6「触发与续跑」、§7.3 末条、§9 的回执与切换卡规则、§10 的记录与告警，§12 第 2 期）。本计划建立在第 2a 期之上：`docs/superpowers/plans/2026-11-29-runtime-auto-switch-phase2a.md`。

## Global Constraints

- 这是公开仓库。代码、注释、测试、文档、提交信息里不出现任何公司名、内部域名、内部机器名或机器人名、真实账号、IP 地址、本机绝对路径。示例一律用 `example.com`、`demo-bot`、`node-1`。
- 只做本计划列出的改动，不顺手改相邻代码、注释、格式。
- 注释和面向用户的文字用中文，写法跟周围代码一致；`CHANGELOG.md` 的 `[Unreleased]` 条目用英文，跟相邻条目一致。
- 分支由任务派发说明给出（从第 2a 期完成后的分支新开）。不切分支、不 push、不 rebase、不碰 `git stash`、不开 PR。
- 每次跑测试前，先导出任务派发说明里的三个环境变量（`TEST_DATABASE_URL`、`PYTEST_XDIST_WORKER`、`COREMAN_CONFIG_DIR`），三个都要（不设 `COREMAN_CONFIG_DIR` 时命令行测试会连到真实服务器）。然后 `uv run pytest <测试文件> -q`。不要加 `-n`，不要跑整个测试集（约 25 分钟，CI 会跑），只跑每个任务列出的文件。
- 静态检查：`uv run ruff check <改过的 Python 文件>`、`uv run ruff format --check <改过的 Python 文件>`（不通过就先 `uv run ruff format <文件>`）、`uv run mypy coreman`。
- **所有新行为只在全平台设置 `auto_switch_mode` 为 `on` 时发生。** 档位是 `observe`（默认）或 `off`、或这位员工的 `auto_switch` 是 `off` 时，使用者看到的与第 2a 期逐字相同：撞限的一轮照旧是英文告示加额度表，员工管理员照旧收到切换卡。每个任务的用例都显式设置档位。两处例外不看档位，并且都写进更新日志：任务 2 改了无人值守时排方案的策略（`observe` 档位下记录里的方案会跟着变）；任务 7 让定时任务撞限时在 `observe` 档位下也记一条。
- **自动切换不能弄丢回复。** 对话的开轮前与收尾、定时任务的执行前后，凡是调用自动切换（`ensure_capacity`、`plan_switch`、`record`、`take_switch_notice`、排续跑任务）的地方都要隔离：用自己的会话或保存点，包在 try/except 里只记日志；排在回复送达之前的还要有时限（`auto_switch_act.ensure_within`，上限 `TURN_BUDGET_SECONDS`）。出错或超时一律退回今天的行为——开轮前照旧开这一轮，撞限照旧给英文告示、额度表和切换卡，定时任务照常执行——绝不能变成没有回复。任务 3 到 7 各有用例钉住这一条。
- **无人值守时员工创建人按普通成员算。** 排方案（`plan_switch` 不带 `actor`）和自动切换的校验（`validate_switch(unattended=True)`）里，可见性与团队策略都不看创建人的管理者身份：只去所有人可见的公共池实例、员工或创建人所在团队的实例、创建人本人的私有实例；「仅管理员可见」和别的团队的实例永远不是自动切换的目标。限流切换卡片（带 `actor`）不变。
- **个人助理在沙箱里的一轮撞限，绝不触发切换**（流里的告示可能是沙箱里的进程伪造的）。助理只会因为账号已被别的来源记成用完而在开轮前跟着换席位。
- 迁移只增不减，开头保留 `op.execute("SET LOCAL lock_timeout = '5s'")`。建迁移前先执行 `ls migrations/versions | tail -3` 和 `git ls-tree --name-only origin/main migrations/versions/ | tail -3`：本计划按最新是 `0142` 写（新迁移是 `0143`）；编号已被占用时顺延到下一个空号，并同步改文件名、`revision`、`down_revision`。
- 新列：`chat_sessions.switch_notice`（文本，可空）。
- 文案键（`coreman/core/i18n/messages.py` 的 `zh` 与 `ja` 两张表都要有，中文原文如下）：
  - `auto_switch_continuing`：`额度用完了，正在换一个运行时接着做`
  - `auto_switch_model_changed`：`额度原因，已改用 {model} 接着处理`
  - `auto_switch_waiting_at`：`各运行时的额度都用完了，预计 {time} 恢复后自动继续，不用重发`
  - `auto_switch_waiting_in`：`各运行时的额度都用完了，预计 {duration} 后恢复并自动继续，不用重发`
  - `auto_switch_still_waiting`：`额度还没恢复，恢复后自动继续，不用重发`
  - `auto_switch_wait_expired`：`运行时额度等了 7 天仍未恢复，这条消息没有处理，需要的话请重新发送`
  - `alert_auto_switch_cross_backend`、`alert_auto_switch_no_capacity`、`alert_auto_switch_failed`（任务 8）
- 任务载荷里的键：`continue_after_limit`（这是原消息因额度中断后的第几次续跑）、`auto_switches`（这条消息在开轮前已经引发过几次切换）、`quota_wait_since`（从什么时候开始等额度，ISO 时间）。自动排的 `relay_switch` 作业载荷：`origin="auto"`、`user_id`（员工创建人）、`target_relay_server_id`、`workspace_mode="copy"`、`auto={trigger, origin, hit, candidate, candidates, at}`（`hit` 为真表示这次决定凭的是撞限本身、账号没被记成用完），没有 `chat_id`。
- 数值（都在 `coreman/core/bots/auto_switch_act.py`）：等换实例的作业时每 15 秒看一次（`RELAY_WAIT_SECONDS`）；一条消息最多引发 3 次切换（`MAX_SWITCHES`）；失败或被跳过的候选 30 分钟内不再试（`RETRY_AFTER`）；不知道恢复时间时 30 分钟后再试，同一次事件里逐次加倍、最长 6 小时（`WAIT_FALLBACK`、`WAIT_FALLBACK_MAX`）；最长等 7 天（`WAIT_MAX`）；上次预计恢复之后 15 分钟内又没余量算同一次事件（`SAME_INCIDENT`）；换席位的锁最多等 20 秒、每 2 秒看一次（`SEAT_WAIT_SECONDS`、`SEAT_POLL_SECONDS`）；一轮对话或一次定时执行最多等自动切换 60 秒（`TURN_BUDGET_SECONDS`）；席位被自动换过之后 10 分钟内，说不清是哪个席位撞的限先不算数（`FLAP_WINDOW`）；分散员工时看 10 分钟内的自动切换（`HERD_WINDOW`）。回复末尾那句「已改用〈模型〉」最多等 5 秒去取（`NOTICE_TIMEOUT_SECONDS`，在 `coreman/runtime/worker/chat/capacity.py`）。
- 审计：自动换席位记 `runtime.seat_activate`，自动换实例记 `bot.switch_relay`，两者的操作人都是 `actor_id=None`、`actor_login="auto-switch"`。
- 本期没有节点侧改动，没有新的能力标志：换席位用已有的 `seat_switch_v1`，读备用席位额度用第 1 期的 `seat_quota_probe_v1`，节点不声明时平台跳过对应的候选。
- 提交：把提交说明写进一个新的临时文件（任务派发说明会给位置），共三行——第一行是任务给出的主题，第二行空，第三行是你自己这次会话的指示里给出的 `Co-Authored-By:` 那一行（不要照抄别的提交或别的文档里的）——再执行 `git commit -F <那个文件>`。`git add` 只按路径加自己改过的文件，不用 `git add -A` / `git add .`。
- 计划里用 diff 给出的改动：`-` 开头的行删掉，`+` 开头的行加上，其余是用来定位的上下文（不动）；单独一行的 `...` 表示中间隔着没改的代码。每行的第一个字符是标记（`+`、`-` 或空格），不属于代码：去掉它之后剩下的才是代码原文，缩进照抄。整段新加的代码（新函数、新用例）也是这样以 `+` 行给出。没有行号，一律按上下文的原文定位。
- 已有用例只因为断言了本任务有意改掉的行为而失败时，改那一处断言并在汇报里列出；其它失败要查原因，不改断言。
- 管理台文案（任务 9）要同时改 `web/src/i18n/` 下的 `zh.ts`、`en.ts`、`ja.ts`。检查：`cd web && npx vitest run <相关 spec> && npx vue-tsc --noEmit && npx eslint <改过的文件>`，做完 `cd` 回来；没有 `node_modules` 时先执行一次 `npm ci`。
- 已经踩过的坑：飞书的引用回复（`payload["_reply"]` 加 `target["message_id"]`）发的是 `payload["text"]`，只给 `markdown` 时发出去是空的；`tasks.defer` 只对已认领的任务有效；任务认领的 SQL 只认领 `workspace_state == 'ready'` 的员工的任务（`relay_switch` 类型除外）；`tasks.claimed_by` 有外键指向已登记的进程，用例里手工把任务改成已认领时只改 `status`；测试夹具 `seed_bot` 给员工的默认模型别的 Claude 实例并不提供，同底座换过去模型会变成这种 AI 的默认模型。

## Planner rulings

规格和阶段说明都没定、由本计划决定的地方（标「控制方定」的三条是执行这份计划之前定下的，不再重新讨论）：

1. **防来回切换靠一条前提，不用计时器**：只有「当前席位的账号确实用完了」才换。刚换上的新账号只要没用完，不论过了多久都不会被换走，比阶段说明写的「10 分钟内不再换，除非新账号也用完」更严。「确实用完」有两种依据：账号被记成了用完；或者这一轮刚在员工**当前实例的当前席位**上撞了限（第 2 条）。
2. **撞限本身就是依据，但只认说得清是谁撞的**：撞限的就是当前席位、账号却没被记成用完（节点没报账号，第 1 期记不到账号上）时，仍按用完处理、照常找候选。三种情况撞限不算依据，只看账号有没有被记成用完：员工已经不在撞限的那个实例上；撞限的是已经换走的旧席位；旧驱动不报席位、而这台节点的席位 10 分钟内被自动换过——说不清是哪个席位撞的，这条消息第一次撞限先当作旧席位的，让它在新席位上再试一次，再撞才算。代价：不报账号的节点上，员工不会在开轮前提前换，每位都要自己撞一次；旧驱动在刚换完席位的 10 分钟里，新席位真用完时每条消息多白跑一轮。
3. **换席位的串行**用 PostgreSQL 事务级咨询锁：拿到的人用一条专用连接占着，直到做完；等的人每 2 秒试一次、等待期间不占连接，最多等 20 秒，等到之后重新看状态（多半已经被换好）；等不到就把这一轮放回队列，15 秒后再看。管理台手动切换用同一把锁，等 30 秒还拿不到返回 409。代价：换席位期间多占一条数据库连接。
4. **换实例是异步的**：排的是现有的 `relay_switch` 作业，触发它的那一轮放回队列、每 15 秒被认领一次看一眼（员工进入迁移隔离后任务本来就不会被认领）。这期间不给使用者发任何提示。
5. **「失败了换下一个」靠冷却实现**：候选失败或被跳过后记一条，30 分钟内排方案时去掉它。换实例的作业是异步失败的，等它的那一轮再被认领时自然会试下一个。代价：一个临时失败的目标 30 分钟内不会再被选。
6. **业务系统发起的任务（`api_client`）不触发切换**，保持它自己的等额度逻辑（`coreman/core/api_tasks/quota.py`，这一期不改）。别的轮次把员工换走之后，它再被认领时看到的就是新实例的额度。代价：只被业务系统驱动的员工只会等，不会自己换。
7. **轮中撞限后的自动续跑只对普通的一条消息做**（`queued_batch.is_plain`：类型是 `chat`，且不是协作、同事求助、任务会话、API 任务、授权或确认后的续接、旁听、调度、告警回合）。其它轮次、不出声的平台轮次，撞限时和第 1 期一样按失败收尾；它们的下一轮会在开轮前先换。个人助理在沙箱里的轮次撞限同样按失败收尾，而且绝不触发切换（见 Global Constraints）。代价：这类会话每次事件会有一轮失败。
8. **定时任务不重跑**：执行前账号已知用完就先换或等。执行到一半撞限仍按失败收尾（和第 0 期一样），但这次撞限会记进自动切换记录：`observe` 档位记一条 `observed`；`on` 档位当场按撞限换一次（换席位或排切换作业），给下一次执行和这台节点上别的轮次用。撞限记在开始执行时的那个席位的账号上（流里不带席位；执行期间席位可能被别人换走）。等额度期间到点的下一次按「上一次还在执行」跳过，所以恢复后只补跑一次。等同事答复或审批后的续跑不在执行前等。代价：撞限的那一次执行的结果要等下一次触发。
9. **续跑的回复是一条新消息**，不接在原回复后面（规格 §11 的 V6 没有实测）。企业微信上原消息的 `req_id` 已被撞限那一轮用掉，续跑的流从创建起就是主动推送（做法同凭证提交后的续接）。
10. **续跑不替代也不被新消息替代**：它带 `serialize_session`，排在同一会话已有的消息后面；同一个人后来发的纯文字消息在排队时会按现有逻辑把它合并进去。代价：偶尔会在回答了较新的消息之后再回答被打断的那条。
11. **「都没余量」的提示**每个会话每次事件说一次。开轮前（还没开流）是单发一条纯文字，时间写成「约 X 后」；轮中撞限时写在这一轮的回复位置，飞书上按看的人的时区显示时刻，其它平台同样写「约 X 后」。同一次事件里再撞限只说「额度还没恢复」。
12. **「额度原因，已改用〈模型〉接着处理」**（控制方定）存在新列 `chat_sessions.switch_notice` 上：自动换实例之后员工用的**模型**变了——换了底座，或者同底座的目标实例不提供原来的模型、落到了这种 AI 的默认模型——就给这位员工的每个会话各记一次，会话下一条成功的回复末尾说完即清空；会话换新（过期、又换底座）就作废。模型变没变在切换作业做完时按切换结果里的新旧模型算，不放进候选。
13. **三种告警由调度器按 `auto_switch_events` 评估**（30 分钟窗口），复用现有的告警边沿：一段时间内不论涉及几位员工、几条消息都只报一次，记录不再出现后自动恢复。「切换失败」只在候选全都没换成时报（那条收口的记录没有目标），单个候选失败不报。「用了跨底座」仍按候选的 `lossy` 报：同底座只是换了默认模型的不告警，要看记录里的 `detail.model`。
14. **余量不知道的候选**：换席位前用它自己读一次额度；换实例前用目标实例的当前席位读一次。读不到（节点没升级、Antigravity、OpenCode 不支持）或读出来已用完就跳过，记 `skipped`。Claude 读一次会消耗极少量用量（规格已确认），也可能要几十秒：超过这一轮的时限时见第 21 条。
15. **档位为 `on` 时对话轮次不再写第 2a 期的 `observed` 记录**：由自动切换记它实际做了什么。`observe` 档位不变。
16. 自动换实例时**审计里的操作人记成平台**（`auto-switch`），不记到创建人头上；校验仍以创建人为 `actor`（按第 23 条的规则）。
17. `SeatState`（席位清单的校验模型）从接口层搬到 `coreman/core/relay/seat_switch.py`，接口层照旧能用：领域层不能引用接口层的模块。
18. 等额度超过 7 天：这条消息按失败结束（错误码 `quota_wait_expired`），告诉会话一声。
19. **开轮前的检查对所有走对话流水线的轮次生效**（普通消息、协作与求助、任务会话、提交与续接轮、不出声的平台轮次）：换了席位就照常开轮；要等换实例或等额度时同样放回队列，只有普通的一条消息会收到「都没余量」的提示。带时限的轮次（协作、向同事求助）等久了按它们自己的过期规则结束——反正在用完的账号上跑也是失败。例外是旁听插话与调度回合（载荷 `origin` 为 `observe` / `dispatch`）：它们过后再说就不合时宜，换席位照做，但不放回队列，这一轮照旧开、撞限就按原来的方式收尾。
20. 档位读自带 60 秒缓存的设置存储：把「开」改回「只记录」后，worker 最多一分钟内生效；已经排着的自动切换作业开始执行时也会再看一眼档位（第 24 条）。
21. **自动切换给一轮的时间有上限**（60 秒；开轮前、轮中撞限、定时任务都一样）：超过就按「没开」收尾——开轮前照旧开这一轮，撞限给额度表与切换卡。超时不取消正在做的切换，让它在后台做完并记下来：取消会留下节点换了、平台没记也没审计的状态。代价：超时的那一轮使用者可能先看到额度表和切换卡，随后平台自己换好了；那条消息不会自动续上，要重发。开轮前最坏会让使用者多等 60 秒才看到这一轮开始。
22. **同一次事件里把员工分散开**（控制方定）：动手前把各候选实例上「排队或进行中的自动切换作业」与「10 分钟内自动换成的」个数算进排序——同一层、同一档余量里个数少的在前，其余顺序不变（`auto_switch.spread`）。没有为此加锁串行：两位员工同一瞬间各自排方案时仍可能选中同一台。代价：极端并发下偶尔两位挤到同一台；可用与紧张的先后仍优先于分散。
23. **无人值守时创建人按普通成员算**（控制方定，规则见 Global Constraints）。团队策略用的就是普通成员今天的规则：公共池，或员工所属团队、创建人所属团队的实例。这同时改变了第 2a 期 `observe` 档位记录里的方案。代价：管理者建的员工少了去处，会更早进入「都没余量」。
24. **自动排的切换作业开始执行时再复查一遍**（`auto_switch_act.recheck`）：档位还是 `on`、员工还允许换实例、还在排作业时的那个实例上、当前席位的账号仍然用完（当初凭的是撞限本身时：席位没变即可）、目标实例当前席位的账号此刻没用完。不满足就记一条 `skipped` 和原因，不换。目标的可见性、团队、登录状态、与助理节点的隔离由 `switch_relay` 里的 `validate_switch(unattended=True)` 再判一次（其中 `standard_bind_error` 默认带节点锁）。复查在作业开始时做一次；之后等员工手上这一轮结束的那段时间里情况再变，不再看第二次。代价：被跳过的目标 30 分钟内不会再被这位员工选中（第 5 条的冷却）；员工手上那一轮跑得很久时，偶尔会多换一次本可不换的实例。
25. **「两台节点共享同一份目录」只用来排先后**：`runtime_node_links` 按节点对记、以最近一次探测为准、不会过期，还可能出自别的员工的目录。自动切换不凭它省掉任何步骤：作业一律 `workspace_mode="copy"` 走 `prepare_switch`，由它现场探测，不共享就复制。代价：记录不准时只是层排得不理想（多搬或少搬一次文件的预期落空）。
26. **席位的登录状态来自心跳，最多旧一分钟**，不另行向节点确认：拿到席位锁之后重新排一次方案；节点说这个席位不能用（未登录等）时按失败记，接着试下一个。
27. **当前席位已用完、但还有备用席位的节点，不会成为别的员工换实例的目标**（它上面的员工自己撞限时会先换席位，之后它才重新成为目标）。第一版接受，写进功能文档。代价：少一个去处。
28. **换席位是整台节点一起换**：这台节点上自己设为「不换」的员工也会跟着换到新账号——「不换」只表示它不触发切换、也不换实例。写进功能文档和平台设置里的提示（三种语言）。

---

## File Structure

| 文件 | 任务 | 改什么 |
|---|---|---|
| `coreman/core/relay/seat_switch.py`（新） | 1 | 换席位的领域函数、席位清单写库、换席位的锁 |
| `coreman/api/routers/runtime_seats.py`、`coreman/api/routers/runtime_protocol.py` | 1 | 接口层变薄，`SeatState` 改为引用领域层 |
| `coreman/core/bots/relay_policy.py` | 2 | `member_can_use`：把一个人当普通成员看，这个实例能不能用 |
| `coreman/core/bots/auto_switch.py` | 2、3 | 候选带恢复时间、可从 JSON 读回；`plan_switch` 可列出已用完的、无人值守时按普通成员；`spread` |
| `migrations/versions/0143_chat_session_switch_notice.py`（新）、`coreman/core/db/models/bus.py`、`coreman/core/chat/sessions.py` | 2 | 会话上的「换过模型」标记 |
| `coreman/core/bots/auto_switch_act.py`（新） | 3、4 | `ensure_capacity`、`ensure_within`；切换作业的复查与结论 |
| `coreman/core/bots/switch_relay.py` | 3、4 | `validate_switch(unattended=)`；`switch_relay(automatic=)` |
| `coreman/runtime/worker/relay_switch.py`、`coreman/runtime/scheduler/reaper.py` | 4 | 平台自己排的切换作业 |
| `coreman/core/i18n/messages.py` | 5、8 | 对话里的文案；告警文案 |
| `coreman/runtime/worker/chat/capacity.py`（新） | 5、6 | 两个触发点 |
| `coreman/runtime/worker/chat/handler.py` | 5 | 开轮前调用 |
| `coreman/runtime/worker/chat/finalize.py`、`opening.py`、`base.py` | 6 | 轮中撞限、续跑的本轮说明与投递、换过模型的那一句 |
| `coreman/runtime/worker/cron_handler.py` | 7 | 定时任务执行前；撞限后的记录与切换 |
| `coreman/core/observability/alerts.py` | 8 | 三种告警 |
| `web/src/i18n/zh.ts`、`en.ts`、`ja.ts` | 9 | 平台设置里「自动换运行时」的提示 |
| `CHANGELOG.md`、`docs/features/runtime-auto-switch.md` | 9 | 文档 |

测试文件：`tests/api/test_runtime_seats.py`、`tests/integration/test_auto_switch_plan.py`、`tests/unit/test_runtime_capacity.py`、`tests/integration/test_chat_sessions.py`、`tests/integration/auto_switch_helpers.py`、`tests/integration/test_auto_switch_act.py`（新）、`tests/integration/test_scheduler_reaper.py`、`tests/integration/test_auto_switch_turns.py`（新）、`tests/integration/test_auto_switch_observe.py`、`tests/integration/test_cron_handler.py`、`tests/integration/test_alerts.py`。

---

### Task 1: 换席位移到领域层，同一台节点一次只换一个

换席位的逻辑现在写在接口函数 `activate_seat` 里，worker 用不了。把它搬到领域层的一个函数，接口只剩校验、审计和返回；同时加一把锁：同一台节点同一种 AI 的换席位一次只做一个，后来的人等前一个做完再看还用不用换（自动切换时一台节点上的员工会同时撞限）。

这一步不改变手动切换的任何行为，只多了「别人正在换时等一会儿，等不到返回 409」。

**Files:**
- Create: `coreman/core/relay/seat_switch.py`
- Modify: `coreman/api/routers/runtime_seats.py`
- Modify: `coreman/api/routers/runtime_protocol.py`
- Test: `tests/api/test_runtime_seats.py`

**Interfaces:**
- Consumes: 第 1 期的 `accounts.seat_ref`、`accounts.switch_seat_quota`；第 2a 期的 `accounts.active_seat(node, provider) -> str`。
- Produces（`coreman/core/relay/seat_switch.py`）：
  - `SeatState`（pydantic 模型，原样从 `runtime_protocol.py` 搬来）。
  - `AgentCall = Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]]`——向节点下发一次席位操作，由调用方提供。
  - `async def store_seats(session, node_id: uuid.UUID, provider: str, seats: Any) -> list[dict[str, Any]]`。
  - `async def activate(session, node_id: uuid.UUID, relay: RelayServer, provider: str, seat_id: str, call: AgentCall) -> str`——返回切换前的席位；不记审计、不提交；调用节点之前会先提交一次（不占着事务等节点）。
  - `guard(factory, node_id, provider, *, wait_seconds: float = 180.0, poll_seconds: float = 2.0)`——异步上下文管理器；等不到抛 `SeatSwitchBusy`。

- [ ] **Step 1: 写失败的测试**

`tests/api/test_runtime_seats.py` 末尾（`prepare`、`fake_node`、`base`、`SEAT` 是这个文件里已有的）：

```diff
     from coreman.api.routers.runtime_protocol import Capability
 
     assert Capability.model_validate({"seat_quota_probe_v1": True}).seat_quota_probe_v1 is True
     assert Capability.model_validate({}).seat_quota_probe_v1 is False
+
+
+async def test_seat_switch_guard_lets_one_holder_in_at_a_time(db_engine, db_session):
+    from coreman.core.db.session import make_session_factory
+    from coreman.core.relay import seat_switch
+
+    _, relay, _ = await seed_bot(db_session)
+    node_id = relay.runtime_node_id
+    factory = make_session_factory(db_engine)
+    async with seat_switch.guard(factory, node_id, "claude"):
+        # 同一台节点同一种 AI：第二个人等不到就放弃。
+        with pytest.raises(seat_switch.SeatSwitchBusy):
+            async with seat_switch.guard(
+                factory, node_id, "claude", wait_seconds=0.2, poll_seconds=0.05
+            ):
+                raise AssertionError("不该进来")
+        # 另一种 AI、另一台节点各用各的锁。
+        async with seat_switch.guard(factory, node_id, "codex", wait_seconds=0.2):
+            pass
+    # 前一个人做完就能进。
+    async with seat_switch.guard(factory, node_id, "claude", wait_seconds=0.2, poll_seconds=0.05):
+        pass
+
+
+async def test_manual_switch_is_refused_while_another_switch_is_in_flight(
+    client, db_session, db_engine, monkeypatch
+):
+    from coreman.core.db.session import make_session_factory
+    from coreman.core.relay import seat_switch
+
+    node, _ = await prepare(client, db_session)
+    calls = fake_node(monkeypatch)
+    original = seat_switch.guard
+
+    def impatient(factory, node_id, provider, **kwargs):
+        return original(factory, node_id, provider, wait_seconds=0.2, poll_seconds=0.05)
+
+    monkeypatch.setattr(seat_switch, "guard", impatient)
+    async with original(make_session_factory(db_engine), node.id, "claude"):
+        response = await client.post(f"{base(node)}/{SEAT}/activate")
+    assert response.status_code == 409 and "正在切换席位" in response.json()["message"]
+    assert calls == []
+    # 锁放开之后照常能换。
+    response = await client.post(f"{base(node)}/{SEAT}/activate")
+    assert response.status_code == 200, response.text
+    assert [name for name, _ in calls] == ["seat-activate"]
```

- [ ] **Step 2: 跑测试确认失败**

Run: `uv run pytest tests/api/test_runtime_seats.py -q`
Expected: 两个新用例 FAIL（`ImportError: cannot import name 'seat_switch'`），其余 PASS。

- [ ] **Step 3: 领域函数与锁**

新建 `coreman/core/relay/seat_switch.py`：

```python
"""换当前席位的领域逻辑：管理台手动切换与额度用完时的自动切换共用。

席位与登录状态以节点为准；这里只做三件事：让节点换席位、把节点带回的席位清单写进
capabilities、把实例上的额度换成新席位账号的。同一台节点同一种 AI 的换席位一次只做一个
（`guard`）：自动切换时第一个撞限的轮次动手，其余的等它做完再看还用不用换。
"""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any, Literal

from pydantic import BaseModel, Field, StrictBool, field_validator
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from coreman.core.db.models import RelayServer, RuntimeNode
from coreman.core.relay import accounts

# 向节点下发一次席位操作：（操作名，参数）→ 结果。调用方决定怎么连节点、怎么报错。
AgentCall = Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]]


class SeatState(BaseModel):
    """节点上一个席位（同一种 AI 的一个登录账号）的状态，只用于管理台展示与切换。"""

    id: str = Field(pattern=r"^(default|[a-f0-9]{12})$")
    label: str = Field(default="", max_length=60)
    account: str = Field(default="", max_length=255)
    login: Literal["ready", "required", "unknown"] = "unknown"
    active: StrictBool = False

    @field_validator("label", mode="before")
    @classmethod
    def printable(cls, value: object) -> str:
        return "".join(c for c in str(value or "") if c.isprintable()).strip()[:60]


class SeatSwitchBusy(Exception):
    """这台节点上这种 AI 正在换席位，等了一阵还没做完。"""


async def store_seats(
    session: AsyncSession, node_id: uuid.UUID, provider: str, seats: Any
) -> list[dict[str, Any]]:
    """节点在操作结果里带回的最新席位清单，先写进 capabilities，管理台不必等下一次心跳。"""
    states = [SeatState.model_validate(s).model_dump() for s in (seats or [])][:21]
    node = await session.get(RuntimeNode, node_id, with_for_update=True)
    if node is not None:
        caps = dict(node.capabilities or {})
        previous = accounts.active_seat(node, provider)
        entry = {**(caps.get(provider) or {}), "seats": states}
        active = next((s for s in states if s.get("active")), None)
        if active is not None:
            # 节点列表显示的账号取顶层这两项：跟着当前席位立刻换，不等下一次心跳。
            entry["account"], entry["login"] = active.get("account", ""), active.get("login")
            if active.get("id") != previous:
                # 套餐与验证状态是旧席位的：先去掉，下一次心跳带来新席位的。
                entry.pop("plan_type", None)
                entry.pop("account_verified", None)
        caps[provider] = entry
        node.capabilities = caps
    return states


async def activate(
    session: AsyncSession,
    node_id: uuid.UUID,
    relay: RelayServer,
    provider: str,
    seat_id: str,
    call: AgentCall,
) -> str:
    """让节点把当前席位换成 `seat_id`：新对话用新席位，节点上进行中的对话在原席位上跑完。

    节点确认后，席位清单与实例上的额度在同一个事务里换成新席位的。返回切换前的席位（与
    `seat_id` 相同表示本来就是它，什么都没变）。审计与提交由调用方做；节点报错由 `call` 抛出。
    """
    node = await session.get(RuntimeNode, node_id, populate_existing=True)
    previous = accounts.active_seat(node, provider)
    old_account = accounts.seat_ref(node, provider, None).account
    # 新席位的账号取切换前清单里它自己那一项（备用席位的账号是节点逐个查出来的）；未升级的节点
    # 在切换结果里给新当前席位的仍是旧账号，不能用。清单里没有时才用切换结果里的。
    new_account = accounts.seat_ref(node, provider, seat_id).account
    known = next(
        (
            s.get("account")
            for s in (((node.capabilities or {}) if node else {}).get(provider) or {}).get("seats")
            or []
            if isinstance(s, dict) and s.get("id") == seat_id
        ),
        None,
    )
    # 等节点期间不占着事务。
    await session.commit()
    result = await call("seat-activate", {"seat_id": seat_id})
    reported = result.get("seats")
    if known and previous != seat_id:
        # 同样的原因，存进 capabilities 的新当前席位也用切换前清单里的账号，下一次心跳会覆盖。
        reported = [
            {**s, "account": known} if isinstance(s, dict) and s.get("id") == seat_id else s
            for s in reported or []
        ]
    await store_seats(session, node_id, provider, reported)
    if previous != seat_id:
        if not new_account:
            fresh = await session.get(RuntimeNode, node_id)
            new_account = accounts.seat_ref(fresh, provider, None).account
        await accounts.switch_seat_quota(
            session,
            relay.id,
            provider,
            old_account=old_account,
            new_account=new_account,
            seat_id=seat_id,
        )
    return previous


@asynccontextmanager
async def guard(
    factory: async_sessionmaker[AsyncSession],
    node_id: uuid.UUID,
    provider: str,
    *,
    wait_seconds: float = 180.0,
    poll_seconds: float = 2.0,
) -> AsyncIterator[None]:
    """同一台节点同一种 AI 的换席位一次只做一个。

    用事务级咨询锁，拿到的人占着一条连接直到做完（进程没了连接断开，锁自己释放）；等的人每隔
    几秒试一次，等待期间不占连接。等到之后调用方要重新看一眼状态：多半已经被前一个人换好了。
    等过了 `wait_seconds` 抛 SeatSwitchBusy。
    """
    deadline = time.monotonic() + wait_seconds
    key = f"seat-switch:{node_id}:{provider}"
    while True:
        holder = factory()
        try:
            got = await holder.scalar(
                text("SELECT pg_try_advisory_xact_lock(hashtextextended(:key, 0))"), {"key": key}
            )
        except BaseException:
            await holder.close()
            raise
        if got:
            break
        await holder.close()
        if time.monotonic() >= deadline:
            raise SeatSwitchBusy
        await asyncio.sleep(poll_seconds)
    try:
        yield
    finally:
        # 关掉会话即回滚这个只持锁的事务，锁随之释放。
        await holder.close()
```

- [ ] **Step 4: `SeatState` 改为引用领域层**

`coreman/api/routers/runtime_protocol.py`：删掉类定义，改成从领域层引入（同一个文件里的 `Capability.seats` 照旧用它；删完之后 `Literal`、`StrictBool`、`field_validator` 在这个文件里仍有别处在用，不要动 import）。

```diff
     RuntimeNode,
 )
 from coreman.core.logging import get_logger
 from coreman.core.relay.models import BACKENDS, default_model, known_effort_flags
+from coreman.core.relay.seat_switch import SeatState
 from coreman.core.runtime_nodes.bundle import stale_bundle_reason
 from coreman.core.runtime_nodes.common import PROTOCOL_VERSION, absolute_root, token_digest
 from coreman.core.runtime_nodes.transport import (
     CHUNK_SIZE,
...
     # 旧节点不上报协议版本，按 1 处理。
     protocol: int = Field(default=1, ge=1, le=1000)
 
     _root = field_validator("workspace_root")(absolute_root)
-
-
-class SeatState(BaseModel):
-    """节点上一个席位（同一种 AI 的一个登录账号）的状态，只用于管理台展示与切换。"""
-
-    id: str = Field(pattern=r"^(default|[a-f0-9]{12})$")
-    label: str = Field(default="", max_length=60)
-    account: str = Field(default="", max_length=255)
-    login: Literal["ready", "required", "unknown"] = "unknown"
-    active: StrictBool = False
-
-    @field_validator("label", mode="before")
-    @classmethod
-    def printable(cls, value: object) -> str:
-        return "".join(c for c in str(value or "") if c.isprintable()).strip()[:60]
 
 
 class Capability(BaseModel):
     # 驱动能在原有能力之上附加挂载本人飞书工具（MCP）。旧节点上报的
```

- [ ] **Step 5: 接口层变薄**

`coreman/api/routers/runtime_seats.py`：`store_seats`、`active_seat` 改成转给领域层（别的接口函数还在用这两个名字，保留）；`activate_seat` 的函数体换成「校验 → 拿锁 → 领域函数 → 审计 → 提交」。接口里向节点下发操作仍走本文件的 `seat_call`（已有用例是给这个模块的 `call_agent` 打桩的）。

```diff
 from coreman.api.permissions import require_roles
 from coreman.api.security import verify_csrf
 from coreman.core.audit import record_audit
 from coreman.core.db.models import RelayServer, RuntimeNode, User
-from coreman.core.relay import accounts, seat_probe
+from coreman.core.relay import accounts, seat_probe, seat_switch
 from coreman.core.relay.agent_client import AgentError, call_agent
 from coreman.core.relay.models import Backend
 from coreman.core.runtime_nodes.transport import online
 
...
 async def store_seats(
     session: AsyncSession, node_id: uuid.UUID, provider: str, seats: Any
 ) -> list[dict[str, Any]]:
     """节点在操作结果里带回的最新席位清单，先写进 capabilities，管理台不必等下一次心跳。"""
-    from coreman.api.routers.runtime_protocol import SeatState
-
-    states = [SeatState.model_validate(s).model_dump() for s in (seats or [])][:21]
-    node = await session.get(RuntimeNode, node_id, with_for_update=True)
-    if node is not None:
-        caps = dict(node.capabilities or {})
-        previous = active_seat(node, provider)
-        entry = {**(caps.get(provider) or {}), "seats": states}
-        active = next((s for s in states if s.get("active")), None)
-        if active is not None:
-            # 节点列表显示的账号取顶层这两项：跟着当前席位立刻换，不等下一次心跳。
-            entry["account"], entry["login"] = active.get("account", ""), active.get("login")
-            if active.get("id") != previous:
-                # 套餐与验证状态是旧席位的：先去掉，下一次心跳带来新席位的。
-                entry.pop("plan_type", None)
-                entry.pop("account_verified", None)
-        caps[provider] = entry
-        node.capabilities = caps
-    return states
+    return await seat_switch.store_seats(session, node_id, provider, seats)
 
 
 async def audit(
     session: AsyncSession,
...
     )
 
 
 def active_seat(node: RuntimeNode, provider: str) -> str:
-    seats = ((node.capabilities or {}).get(provider) or {}).get("seats") or []
-    return next((s["id"] for s in seats if s.get("active")), "default")
+    return accounts.active_seat(node, provider)
 
 
 async def seats_out(
     session: AsyncSession, node_id: uuid.UUID, provider: str
...
     actor: User = Depends(MANAGERS),
     session: AsyncSession = Depends(get_session),
 ) -> dict[str, Any]:
     """切换当前席位：新对话用新席位，节点上进行中的对话在原席位上跑完。"""
-    node, relay = await target(session, node_id, provider)
-    previous = active_seat(node, provider)
-    old_account = accounts.seat_ref(node, provider, None).account
-    # 新席位的账号取切换前清单里它自己那一项（备用席位的账号是节点逐个查出来的）；未升级的节点
-    # 在切换结果里给新当前席位的仍是旧账号，不能用。清单里没有时才用切换结果里的。
-    new_account = accounts.seat_ref(node, provider, seat_id).account
-    known = next(
-        (
-            s.get("account")
-            for s in ((node.capabilities or {}).get(provider) or {}).get("seats") or []
-            if isinstance(s, dict) and s.get("id") == seat_id
-        ),
-        None,
-    )
-    result = await seat_call(relay, request, "seat-activate", {"seat_id": seat_path(seat_id)})
-    reported = result.get("seats")
-    if known and previous != seat_id:
-        # 同样的原因，存进 capabilities 的新当前席位也用切换前清单里的账号，下一次心跳会覆盖。
-        reported = [
-            {**s, "account": known} if isinstance(s, dict) and s.get("id") == seat_id else s
-            for s in reported or []
-        ]
-    await store_seats(session, node_id, provider, reported)
-    if previous != seat_id:
-        if not new_account:
-            fresh = await session.get(RuntimeNode, node_id)
-            new_account = accounts.seat_ref(fresh, provider, None).account
-        await accounts.switch_seat_quota(
-            session,
-            relay.id,
-            provider,
-            old_account=old_account,
-            new_account=new_account,
-            seat_id=seat_id,
-        )
-        await audit(
-            session, request, actor, "runtime.seat_activate", node_id, {"seat": [previous, seat_id]}
-        )
-    await session.commit()
+    _, relay = await target(session, node_id, provider)
+    seat = seat_path(seat_id)
+
+    async def call(operation: str, payload: dict[str, Any]) -> dict[str, Any]:
+        return await seat_call(relay, request, operation, payload)
+
+    try:
+        # 与自动切换共用一把锁：同一台节点同一种 AI 的换席位一次只做一个。
+        async with seat_switch.guard(
+            request.app.state.session_factory, node_id, provider, wait_seconds=30.0
+        ):
+            previous = await seat_switch.activate(session, node_id, relay, provider, seat, call)
+            if previous != seat_id:
+                await audit(
+                    session,
+                    request,
+                    actor,
+                    "runtime.seat_activate",
+                    node_id,
+                    {"seat": [previous, seat_id]},
+                )
+            await session.commit()
+    except seat_switch.SeatSwitchBusy as exc:
+        raise ApiError(409, 409, "这台运行时正在切换席位，请稍后再试") from exc
     return {"code": 0, "data": {"seats": await seats_out(session, node_id, provider)}}
 
 
 @router.post("/{node_id}/{provider}/seats/{seat_id}/quota-probe")
```

- [ ] **Step 6: 跑测试确认通过**

Run: `uv run pytest tests/api/test_runtime_seats.py tests/api/test_admin_cli_runtimes.py tests/api/test_runtime_accounts.py tests/api/test_runtime.py tests/unit/test_runtime_seats.py -q`
Expected: 全部 PASS（已有的席位用例一条都不用改：手动切换的行为没变）。

Run: `uv run ruff check coreman/core/relay/seat_switch.py coreman/api/routers/runtime_seats.py coreman/api/routers/runtime_protocol.py && uv run ruff format --check coreman/core/relay/seat_switch.py coreman/api/routers/runtime_seats.py coreman/api/routers/runtime_protocol.py tests/api/test_runtime_seats.py && uv run mypy coreman`
Expected: 无报错。

- [ ] **Step 7: Commit**

```bash
git add coreman/core/relay/seat_switch.py coreman/api/routers/runtime_seats.py coreman/api/routers/runtime_protocol.py tests/api/test_runtime_seats.py
```

提交主题：`refactor(runtime): 换席位移到领域层，同一台节点一次只换一个`

---

### Task 2: 候选带恢复时间，无人值守时创建人按普通成员算；会话上的「换过模型」标记

给后面任务用的三件基础件：

- 哪儿都没余量时要算「等到什么时候」，所以 `plan_switch` 要能把已用完的候选也列出来，带上预计恢复时间；自动排的切换作业要把选中的候选放进载荷，所以候选要能从 JSON 读回。
- 无人值守排方案时（`plan_switch` 不带 `actor`），员工创建人一律按普通成员过可见性与团队策略：创建人是管理者时，「仅管理员可见」和别的团队的实例也不进方案。限流切换卡片（带 `actor`）不变。**这一条不看档位**：`observe` 档位下记录里的方案会跟着变（这正是要的——记录应当是打开之后真会做的事）。
- 自动换实例之后员工用的模型变了，每个会话的下一条回复末尾要说一句换成了哪个模型。给 `chat_sessions` 加一列记这件事。

另外补上第 2a 期留下的三条余量边界用例（恢复时间正好到了、重置时间正好到了、只有 7 天窗口到 100%）：等额度的任务就是排到恢复时间那一刻再被认领的，这个边界必须算「有余量」。

**Files:**
- Modify: `coreman/core/bots/relay_policy.py`
- Modify: `coreman/core/bots/auto_switch.py`
- Create: `migrations/versions/0143_chat_session_switch_notice.py`
- Modify: `coreman/core/db/models/bus.py`（`ChatSession`）
- Modify: `coreman/core/chat/sessions.py`
- Test: `tests/integration/test_auto_switch_plan.py`、`tests/unit/test_runtime_capacity.py`、`tests/integration/test_chat_sessions.py`

**Interfaces:**
- Consumes: 第 2a 期的 `auto_switch.Candidate`、`plan_switch(session, bot, now, *, setting=None, actor=None)`、`plannable`；`capacity.Capacity.until`；`relay_policy.relay_visible`、`permissions.relay_allowed_for_bot`。
- Produces: `relay_policy.member_can_use(user: User, relay: RelayServer, *, bot_team_id: uuid.UUID | None, creator_team_id: uuid.UUID | None) -> bool`——把 `user` 当普通成员看这个实例能不能用（私有的只认本人；其余要求所有人可见，且属于公共池或这两个团队之一）。
- Produces: `Candidate.until: datetime | None = None`（已用完的候选预计恢复的时间）；`Candidate.as_json()` 多一项 `until`（ISO 字符串或 None）；`Candidate.from_json(data: dict[str, Any]) -> Candidate`。
- Produces: `plan_switch(session, bot, now, *, setting=None, actor=None, exhausted: bool = False)`——`exhausted=True` 时已用完的也列出（`capacity == "exhausted"`，排在各层最后）；不带 `actor` 时换实例的候选按 `member_can_use` 过。
- Produces: `ChatSession.switch_notice: str | None`；`SessionInfo.switch_notice: str | None = None`（`get_or_create` 续用旧会话时带出，会话换新时为 None 并清掉这一列）。
- Produces: `sessions.mark_switch_notice(session, bot_id: uuid.UUID, model: str) -> None`；`sessions.take_switch_notice(session, *, bot_id, session_key) -> str | None`（取走并清空）。

- [ ] **Step 1: 写失败的测试（候选与策略）**

`tests/integration/test_auto_switch_plan.py`（`home`、`_with_best_relay`、`S1`、`S2` 等是这个文件里已有的）。有两条第 2a 期的用例断言的正是这一步要改掉的行为，一并改：`test_unusable_runtimes_are_left_out` 末尾原先断言「创建人是管理者时仅管理员可见和别的团队的实例也能去」，改成无人值守时不去、带 `actor` 时照旧能去；`test_disabled_or_missing_creator_limits_the_plan_to_seats` 原先用一台仅管理员可见的实例当「创建人在用时去得了」的例子，换成公共池里的一台。文件末尾加两条新用例。

```diff
             setattr(node, key, value)
     await db_session.commit()
     plan = await plan_switch(db_session, bot, datetime.now(UTC))
     assert [c.relay_id for c in plan] == [good.id]
-    # 策略按创建人的身份过：创建人是管理者时，仅管理员可见和别的团队的实例也能去。
+    # 无人值守时创建人按普通成员算：创建人是管理者，仅管理员可见和别的团队的实例也不去。
     creator = await db_session.get(User, bot.created_by)
     assert creator is not None
     creator.role = "platform_admin"
     await db_session.commit()
     plan = await plan_switch(db_session, bot, datetime.now(UTC))
+    assert {c.node_name for c in plan} == {"good"}
+    # 有人在场（限流切换卡片）时按这个人的身份算：管理者照旧去得了这两类。
+    plan = await plan_switch(db_session, bot, datetime.now(UTC), setting="on", actor=creator)
     assert {c.node_name for c in plan} == {"good", "admins-only", "other-team"}
 
 
 async def test_runtime_on_the_same_exhausted_account_is_left_out(db_session: AsyncSession) -> None:
...
         bot,
         claude=backend(seat("default", "a@example.com", active=True), seat(S1, "b@example.com")),
     )
     await account_quota(db_session, "claude", "b@example.com")
-    # 仅管理员可见的实例：只有创建人是在用的管理者时才去得了。
-    await other_relay(db_session, "admins-only", visibility="admins", used=(1, 1))
+    # 公共池里的另一台：创建人账号在用时去得了。
+    await other_relay(db_session, "spare", used=(1, 1))
     creator = await db_session.get(User, bot.created_by)
     assert creator is not None
-    creator.role = "platform_admin"
     await db_session.commit()
     now = datetime.now(UTC)
     assert [c.tier for c in await plan_switch(db_session, bot, now)] == [1, 3]
     creator.status = "disabled"
...
 async def bot_node_id(bot: Bot, session: AsyncSession) -> uuid.UUID:
     relay = await session.get(RelayServer, bot.relay_server_id)
     assert relay is not None and relay.runtime_node_id is not None
     return relay.runtime_node_id
+
+
+async def test_exhausted_accounts_can_be_listed_with_their_recovery_time(
+    db_session: AsyncSession,
+) -> None:
+    from coreman.core.bots.auto_switch import Candidate
+
+    bot, _, _ = await seed_bot(db_session)
+    soon = datetime.now(UTC) + timedelta(minutes=40)
+    await home(
+        db_session,
+        bot,
+        claude=backend(
+            seat("default", "a@example.com", active=True),
+            seat(S1, "b@example.com"),
+            seat(S2, "c@example.com"),
+        ),
+    )
+    await account_quota(db_session, "claude", "b@example.com", used=None, exhausted_until=soon)
+    await account_quota(db_session, "claude", "c@example.com", used=(10, 10))
+    full = await other_relay(db_session, "full", used=(100, 20))
+    await db_session.commit()
+    now = datetime.now(UTC)
+    # 平时用完的不进候选。
+    assert [c.seat_id for c in await plan_switch(db_session, bot, now)] == [S2]
+    # 算「都没余量时等到什么时候」要看它们：排在各层最后，带预计恢复时间。
+    plan = await plan_switch(db_session, bot, now, exhausted=True)
+    assert [(c.tier, c.seat_id or c.node_name, c.capacity) for c in plan] == [
+        (1, S2, "ok"),
+        (1, S1, "exhausted"),
+        (3, "full", "exhausted"),
+    ]
+    assert plan[0].until is None and plan[1].until == soon
+    assert plan[2].relay_id == full.id and plan[2].until is not None and plan[2].until > now
+    # 切换作业的载荷里带着选中的候选：转成 JSON 再读回来是同一个。
+    for candidate in plan:
+        assert Candidate.from_json(candidate.as_json()) == candidate
+
+
+async def test_unattended_plan_treats_a_manager_creator_as_a_plain_member(
+    db_session: AsyncSession,
+) -> None:
+    bot, _ = await _with_best_relay(db_session)
+    own, other, creators = (
+        Team(slug="own", name_zh="员工的团队"),
+        Team(slug="other", name_zh="别的团队"),
+        Team(slug="creators", name_zh="创建人的团队"),
+    )
+    db_session.add_all([own, other, creators])
+    stranger = User(login_name="stranger", display_name="别人", email="s@example.test")
+    db_session.add(stranger)
+    await db_session.flush()
+    creator = await db_session.get(User, bot.created_by)
+    assert creator is not None
+    # 创建人是管理者：手动切换时哪儿都能去。
+    creator.role, creator.team_id, bot.team_id = "platform_admin", creators.id, own.id
+    await other_relay(db_session, "own-team", team_id=own.id)
+    await other_relay(db_session, "creator-team", team_id=creators.id)
+    await other_relay(db_session, "other-team", team_id=other.id)
+    await other_relay(db_session, "admins-only", visibility="admins")
+    await other_relay(db_session, "mine", visibility="private", owner_id=creator.id)
+    await other_relay(db_session, "theirs", visibility="private", owner_id=stranger.id)
+    await db_session.commit()
+    now = datetime.now(UTC)
+    # 无人值守：只去公共池、员工或创建人所在团队的、创建人本人私有的。
+    plan = await plan_switch(db_session, bot, now)
+    assert {c.node_name for c in plan} == {"best", "own-team", "creator-team", "mine"}
+    # 把已用完的也列出来（算恢复时间用）时范围一样。
+    listed = await plan_switch(db_session, bot, now, exhausted=True)
+    assert {c.node_name for c in listed} == {"best", "own-team", "creator-team", "mine"}
+    # 有人在场（卡片）时按这个人的身份：管理者多出仅管理员可见的和别的团队的。
+    plan = await plan_switch(db_session, bot, now, setting="on", actor=creator)
+    assert {c.node_name for c in plan} == {
+        "best",
+        "own-team",
+        "creator-team",
+        "mine",
+        "other-team",
+        "admins-only",
+    }
```

`tests/unit/test_runtime_capacity.py` 的 `test_capacity_states` 参数表里加三条边界（这三条现在就是 PASS：它们钉住已有的行为，后面的任务依赖它）：

```diff
         (state(40, SOON, 30, LATER), SOON, Capacity("exhausted", SOON, 40.0)),
         (state(100, LATER, 30, LATER), SOON, Capacity("exhausted", LATER, 100.0)),
         # 撞限记下的恢复时间已过：不再算用完。
         (state(40, SOON, 30, LATER), PAST, Capacity("ok", None, 40.0)),
+        # 边界：恢复时间正好到了就不再算用完（等到这个时间再认领的任务必须能跑）。
+        (state(40, SOON, 30, LATER), NOW, Capacity("ok", None, 40.0)),
+        # 边界：重置时间正好到了的窗口按 0% 算。
+        (state(100, NOW, 30, LATER), None, Capacity("ok", None, 30.0)),
+        # 只有 7 天窗口到 100%：用完，到它重置为止。
+        (state(40, SOON, 100, LATER), None, Capacity("exhausted", LATER, 100.0)),
         # 重置时间已过的窗口是上一个周期的读数，按 0% 算。
         (state(100, PAST, 30, LATER), None, Capacity("ok", None, 30.0)),
         (state(96, PAST, 97, PAST), None, Capacity("ok", None, 0.0)),
         # 到了 100% 但不知道什么时候重置：算紧张，同一层没有别的可选时才用它。
```

- [ ] **Step 2: 写失败的测试（会话标记）**

`tests/integration/test_chat_sessions.py` 末尾（`_bot` 是这个文件里已有的）：

```diff
     row.last_active_at = now - timedelta(hours=100)
     await db_session.flush()
     fresh = await turn("claude")
     assert fresh.is_new and fresh.lineage == () and fresh.inherited_from is None
+
+
+async def test_switch_notice_is_taken_once_and_dropped_with_the_session(
+    db_session: AsyncSession,
+) -> None:
+    bot = await _bot(db_session)
+
+    async def turn(key: str, backend: str = "codex") -> sessions.SessionInfo:
+        info = await sessions.get_or_create(
+            db_session,
+            bot_id=bot.id,
+            session_key=key,
+            backend=backend,
+            ttl_hours=72,
+            speaker_user_id=None,
+        )
+        await db_session.commit()
+        return info
+
+    assert (await turn("zs")).switch_notice is None
+    await turn("group-1")
+    await turn("stale")
+    # 自动切换换了这位员工的模型：它的每个会话都记下换成了哪个模型。
+    await sessions.mark_switch_notice(db_session, bot.id, "codex/demo")
+    await db_session.commit()
+    assert (await turn("zs")).switch_notice == "codex/demo"
+    # 每个会话各取一次，取走即清空。
+    assert await sessions.take_switch_notice(db_session, bot_id=bot.id, session_key="zs") == (
+        "codex/demo"
+    )
+    await db_session.commit()
+    assert await sessions.take_switch_notice(db_session, bot_id=bot.id, session_key="zs") is None
+    assert (await turn("zs")).switch_notice is None
+    assert (await turn("group-1")).switch_notice == "codex/demo"
+    # 会话换新了（过期、又换了底座）就没有「接着处理」可言：不再提醒。
+    row = await db_session.get(ChatSession, (bot.id, "stale"))
+    assert row is not None
+    row.last_active_at = datetime.now(UTC) - timedelta(hours=73)
+    await db_session.commit()
+    assert (await turn("stale")).switch_notice is None
+    assert (await turn("group-1", backend="claude")).switch_notice is None
+    assert await sessions.take_switch_notice(db_session, bot_id=bot.id, session_key="stale") is None
```

- [ ] **Step 3: 跑测试确认失败**

Run: `uv run pytest tests/integration/test_auto_switch_plan.py tests/unit/test_runtime_capacity.py tests/integration/test_chat_sessions.py::test_switch_notice_is_taken_once_and_dropped_with_the_session -q`
Expected: 四条 FAIL，其余 PASS——`test_exhausted_accounts_can_be_listed_with_their_recovery_time`（`plan_switch() got an unexpected keyword argument 'exhausted'`）；`test_unattended_plan_treats_a_manager_creator_as_a_plain_member` 与改过的 `test_unusable_runtimes_are_left_out`（方案里多出 `admins-only`、`other-team`）；`test_switch_notice_is_taken_once_and_dropped_with_the_session`（`'SessionInfo' object has no attribute 'switch_notice'`）。`test_disabled_or_missing_creator_limits_the_plan_to_seats` 和三条余量边界此时就是 PASS。

- [ ] **Step 4: 候选带恢复时间；无人值守的策略**

`coreman/core/bots/relay_policy.py`：加一个 import 和一个函数（放在 `relay_visible` 之后）。

```diff
 """
 
 from __future__ import annotations
 
+import uuid
+
 from sqlalchemy import ColumnElement, and_, or_
 from sqlalchemy.ext.asyncio import AsyncSession
 
 from coreman.core.db.models import RelayServer, RuntimeNode, User
...
         return relay.owner_id == user.id
     return relay.visibility == "all" or user.role in MANAGER_ROLES
 
 
+def member_can_use(
+    user: User,
+    relay: RelayServer,
+    *,
+    bot_team_id: uuid.UUID | None,
+    creator_team_id: uuid.UUID | None,
+) -> bool:
+    """把 `user` 当普通成员看，这个实例能不能用：可见性与团队策略都不看管理者身份。
+
+    无人值守的自动切换用它（没有人在场确认）：只去所有人可见的公共池实例、员工或创建人所在
+    团队的实例，以及 `user` 本人的私有实例；「仅管理员可见」和别的团队的实例一律不去。
+    """
+    if relay.visibility == "private":
+        visible = relay.owner_id == user.id
+    else:
+        visible = relay.visibility == "all"
+    teams = {t for t in (bot_team_id, creator_team_id) if t is not None}
+    return visible and (relay.team_id is None or relay.team_id in teams)
+
+
 def relay_visible_clause(user: User) -> ColumnElement[bool]:
     """relay_visible 的 SQL 版，用于列表查询。"""
     clause = or_(
         RelayServer.visibility == "all",
```

`coreman/core/bots/auto_switch.py`：

```diff
 
 from coreman.core.assistants import runtime as assistant_runtime
 from coreman.core.assistants.records import inactive_assistant, is_assistant
 from coreman.core.bots.permissions import relay_allowed_for_bot
-from coreman.core.bots.relay_policy import backend_unavailable_reason, relay_visible
+from coreman.core.bots.relay_policy import (
+    backend_unavailable_reason,
+    member_can_use,
+    relay_visible,
+)
 from coreman.core.chat.rate_limit import _UNHEALTHY, allowed_providers
 from coreman.core.db.models import AutoSwitchEvent, Bot, RelayServer, RuntimeNode, User
 from coreman.core.relay import accounts, node_links
 from coreman.core.relay.capacity import of_account
...
 
 MODE_KEY = "auto_switch_mode"
 MODES = ("off", "observe", "on")
 Setting = Literal["on", "seat_only", "off"]
-# 同一层里的先后：可用 → 不知道（动手前先读一次额度）→ 紧张。
-_RANK = {"ok": 0, "unknown": 1, "tight": 2}
+# 同一层里的先后：可用 → 不知道（动手前先读一次额度）→ 紧张；用完的只在算恢复时间时才列出。
+_RANK = {"ok": 0, "unknown": 1, "tight": 2, "exhausted": 3}
 # 只记录时：同一位员工在同一个账号上撞限，这么久之内只记一条。
 OBSERVE_EVERY = timedelta(minutes=10)
 # 记录里保留方案的前几项。
 PLAN_KEPT = 20
...
 
     层（`tier`）：1 本机同一种 AI 的另一个席位；2 同底座、同一份工作目录的另一台；3 同底座、
     另一份存储；4 另一种底座、同一份工作目录（含本机的另一种 AI）；5 另一种底座、另一份存储。
     `kind` 为 `seat` 时 `relay_id` 是员工当前的实例、`seat_id` 是要换上的席位；为 `relay` 时
-    `relay_id` 是目标实例。`account` 是给人看的账号。`capacity` 只会是 ok / tight / unknown：
-    用完的不进候选；unknown 的 `needs_probe` 为真，动手前要先读一次额度。
+    `relay_id` 是目标实例。`account` 是给人看的账号。`capacity` 通常只会是 ok / tight / unknown：
+    用完的不进候选（`plan_switch(exhausted=True)` 时才列出，`until` 是它预计恢复的时间）；
+    unknown 的 `needs_probe` 为真，动手前要先读一次额度。
     """
 
     tier: int
     kind: Literal["seat", "relay"]
...
     used: float | None
     lossy: bool
     needs_probe: bool
     bound: int = 0
+    until: datetime | None = None
 
     def as_json(self) -> dict[str, Any]:
         data = asdict(self)
         data["node_id"], data["relay_id"] = str(self.node_id), str(self.relay_id)
+        data["until"] = self.until.isoformat() if self.until else None
         return data
 
+    @classmethod
+    def from_json(cls, data: dict[str, Any]) -> Candidate:
+        """`as_json` 的逆运算：切换作业的载荷里带着选中的候选。"""
+        until = data.get("until")
+        return cls(
+            **{
+                **data,
+                "node_id": uuid.UUID(str(data["node_id"])),
+                "relay_id": uuid.UUID(str(data["relay_id"])),
+                "until": datetime.fromisoformat(until) if until else None,
+            }
+        )
+
 
 def _order(c: Candidate) -> tuple[Any, ...]:
     # 没有数的（OpenCode）排在同档有数的后面；并列时取绑定员工少的，再按名字，结果稳定。
     return (
...
     now: datetime,
     *,
     setting: Setting | None = None,
     actor: User | None = None,
+    exhausted: bool = False,
 ) -> list[Candidate]:
     """这位员工现在可以换去哪，按优先级排好。只读，不取任何锁。
 
     员工设为不自动换、没绑运行时时为空；员工已停用、个人助理不在可用状态、工作目录不是 ready
     （正在换机、初始化或忙）时也为空，已经在进行的切换不会被排到前面去。创建人账号停用或已删除
     时只剩第 1 层（可见性与团队策略按创建人的身份算，停用的人不再能授权别的实例）。
     不会换回员工当前正在用的账号：同一种 AI 上账号相同的席位和实例都不进候选，不论账号
-    有没有记过用完。`seat_only`（含个人助理）只有第 1 层。换到别的实例的
-    候选按员工创建人的身份过可见性与团队策略，和手动切换时的校验一致。`setting` 给了就不看
+    有没有记过用完。`seat_only`（含个人助理）只有第 1 层。`setting` 给了就不看
     员工自己的设置（限流切换卡片是人来点的，不受自动切换的范围限制）。
-    `actor` 给了就按这个人的身份过可见性与团队策略（限流切换卡片是给触发它的人的，点的时候也
-    按点的人校验），创建人停用或已删除时也不再只剩席位；不给（无人值守）就按创建人的身份。
+    换到别的实例的候选要过可见性与团队策略：`actor` 给了就按这个人的身份过，和手动切换时的
+    校验一致（限流切换卡片是给触发它的人的，点的时候也按点的人校验），创建人停用或已删除时
+    也不再只剩席位。不给（无人值守）就按员工创建人的身份过，而且创建人一律按普通成员算
+    （`member_can_use`）：没有人在场确认，管理者身份带来的「仅管理员可见」和别的团队的实例
+    都不去。`exhausted=True` 时账号已用完的也列出来（排在各层最后，带预计恢复时间），用来算
+    「都没余量时等到什么时候」。
     """
     if not plannable(bot):
         return []
     setting = setting or setting_of(bot)
...
                 continue
             seat_id = str(seat.get("id") or "")
             ref = accounts.seat_ref(here, provider, seat_id)
             room = of_account(rows.get((provider, ref.account)), provider, now)
-            if room.state == "exhausted" or (current_account and ref.account == current_account):
+            if current_account and ref.account == current_account:
+                continue
+            if room.state == "exhausted" and not exhausted:
                 continue
             out.append(
                 Candidate(
                     tier=1,
...
                     capacity=room.state,
                     used=room.used,
                     lossy=False,
                     needs_probe=room.state == "unknown",
+                    until=room.until,
                 )
             )
     creator = await session.get(User, bot.created_by)
     if actor is None and (creator is None or creator.status != "active"):
...
             node is None
             or not _usable(node)
             or backend_unavailable_reason(relay, node) is not None
             or relay.health_status in _UNHEALTHY
-            or not relay_visible(who, relay)
-            or not relay_allowed_for_bot(
+        ):
+            continue
+        if actor is None:
+            # 无人值守：创建人按普通成员算，管理者身份不带来额外的去处。
+            permitted = member_can_use(
                 who, relay, bot_team_id=bot.team_id, creator_team_id=creator_team_id
             )
-        ):
+        else:
+            permitted = relay_visible(who, relay) and relay_allowed_for_bot(
+                who, relay, bot_team_id=bot.team_id, creator_team_id=creator_team_id
+            )
+        if not permitted:
             continue
         if (
             bot.model not in effective_models(relay, catalog)
             and default_model(relay.model_provider, catalog) is None
...
         ref = accounts.seat_ref(node, relay.model_provider, None)
         room = of_account(
             rows.get((relay.model_provider, ref.account)), relay.model_provider, now, relay=relay
         )
-        if room.state == "exhausted":
+        if room.state == "exhausted" and not exhausted:
             continue
         if current_account and relay.model_provider == provider and ref.account == current_account:
             continue
         # 助理只能去助理池或所有者本人的私有运行时；普通员工不能进助理的节点。
...
                 used=room.used,
                 lossy=not same_backend,
                 needs_probe=room.state == "unknown",
                 bound=bound.get(relay.id, 0),
+                until=room.until,
             )
         )
     return sorted(out, key=_order)
 
```

- [ ] **Step 5: 迁移与模型**

先按 Global Constraints 确认编号。新建 `migrations/versions/0143_chat_session_switch_notice.py`：

```python
"""`chat_sessions.switch_notice`: the model an automatic runtime switch moved this session's
employee to (set only when the model changed), shown once at the end of the session's next
successful reply and then cleared.

Additive only: the previous version never reads the column.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0143"
down_revision = "0142"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.add_column("chat_sessions", sa.Column("switch_notice", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("chat_sessions", "switch_notice")
```

`coreman/core/db/models/bus.py` 的 `ChatSession`：

```diff
     # 个人助理的主会话每天换新：这个 relay 会话是所有者时区里哪一天开始的。别的会话不写。
     local_day: Mapped[date | None] = mapped_column(Date)
     # 引用回复已带进这个 relay 会话的 API 任务：{"relay_session_id", "ids"}；会话换新即作废。
     api_tasks_loaded: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
+    # 额度用完时的自动切换换了模型（换了底座，或目标实例不提供原来的模型）：这个会话下一条
+    # 成功的回复末尾告诉使用者换成了哪个模型（值是模型名），说过一次即清空；会话换新也作废。
+    switch_notice: Mapped[str | None] = mapped_column(Text)
 
 
 class UserReached(Base):
     """主动推送（cron/webhook）的前置条件：这个用户跟这个 bot 说过话。"""
```

- [ ] **Step 6: 会话函数**

`coreman/core/chat/sessions.py`：`SessionInfo` 加一个字段；`get_or_create` 把它带出来并在会话换新时清掉；两个新函数加在 `settle_fork` 之前。

```diff
     # 飞书话题选了继承群主会话后的首轮：从这个 relay 会话分叉。
     forked_from: uuid.UUID | None = None
     # 这个会话键从上次换新以来用过的 relay 会话（旧 → 新）：续接文本按它取全。
     lineage: tuple[uuid.UUID, ...] = ()
+    # 自动切换换了模型、还没告诉过使用者：这一轮成功时在回复末尾说一句（值是模型名）。
+    switch_notice: str | None = None
 
 
 # 沿革最多记这么多项：再往前的对话早已超出续接文本的长度上限。
 LINEAGE_MAX = 10
...
     inherited = row.inherited_from if (fresh and row is not None) else None
     forked = row.forked_from if (fresh and row is not None) else None
     # 换了新会话（过期、换底座）就不再有沿革。
     lineage = list(row.lineage or []) if (fresh and row is not None) else []
+    # 换了新会话也就没有「接着处理」可言：不再提醒换过模型。
+    notice = row.switch_notice if (fresh and row is not None) else None
     stmt = insert(ChatSession).values(
         bot_id=bot_id,
         session_key=session_key,
         relay_session_id=sid,
...
                 "inherited_from": inherited,
                 # 分叉同理：首轮成功收尾（settle_fork）才清。
                 "forked_from": forked,
                 "lineage": lineage,
+                "switch_notice": notice,
             },
         )
     )
     return SessionInfo(
...
         previous,
         inherited,
         forked,
         tuple(uuid.UUID(item["id"]) for item in lineage),
+        notice,
     )
 
 
 async def renew(
...
         .values(inherited_from=None)
     )
 
 
+async def mark_switch_notice(session: AsyncSession, bot_id: uuid.UUID, model: str) -> None:
+    """自动切换换了这位员工的模型：它的每个会话下一条成功的回复末尾各说一次换成了哪个模型。"""
+    await session.execute(
+        update(ChatSession).where(ChatSession.bot_id == bot_id).values(switch_notice=model)
+    )
+
+
+async def take_switch_notice(
+    session: AsyncSession, *, bot_id: uuid.UUID, session_key: str
+) -> str | None:
+    """取走这个会话待说的「换成了哪个模型」并清空；没有待说的返回 None。并发的两轮只有一轮取到。"""
+    row = await session.scalar(
+        select(ChatSession)
+        .where(
+            ChatSession.bot_id == bot_id,
+            ChatSession.session_key == session_key,
+            ChatSession.switch_notice.is_not(None),
+        )
+        .with_for_update()
+        .execution_options(populate_existing=True)
+    )
+    if row is None:
+        return None
+    model, row.switch_notice = row.switch_notice, None
+    await session.flush()
+    return model
+
+
 async def settle_fork(
     session: AsyncSession, *, bot_id: uuid.UUID, session_key: str, relay_session_id: uuid.UUID
 ) -> None:
     """话题分叉后的首轮成功了：新会话已有群主会话的上下文，之后照常续聊。"""
```

- [ ] **Step 7: 跑测试确认通过**

Run: `uv run pytest tests/integration/test_auto_switch_plan.py tests/unit/test_runtime_capacity.py tests/integration/test_auto_switch_events.py tests/integration/test_auto_switch_observe.py tests/integration/test_rate_limit_switch.py tests/integration/test_chat_sessions.py tests/integration/test_migrations.py tests/api/test_auto_switch_events.py -q`
Expected: 全部 PASS（限流切换卡片带 `actor`，推荐目标不受影响）。

Run: `uv run ruff check coreman/core/bots/auto_switch.py coreman/core/bots/relay_policy.py coreman/core/chat/sessions.py coreman/core/db/models/bus.py migrations/versions/0143_chat_session_switch_notice.py && uv run ruff format --check coreman/core/bots/auto_switch.py coreman/core/bots/relay_policy.py coreman/core/chat/sessions.py coreman/core/db/models/bus.py migrations/versions/0143_chat_session_switch_notice.py tests/integration/test_auto_switch_plan.py tests/unit/test_runtime_capacity.py tests/integration/test_chat_sessions.py && uv run mypy coreman`
Expected: 无报错。

- [ ] **Step 8: Commit**

```bash
git add coreman/core/bots/auto_switch.py coreman/core/bots/relay_policy.py migrations/versions/0143_chat_session_switch_notice.py coreman/core/db/models/bus.py coreman/core/chat/sessions.py tests/integration/test_auto_switch_plan.py tests/unit/test_runtime_capacity.py tests/integration/test_chat_sessions.py
```

提交主题：`feat(runtime): 候选带预计恢复时间，无人值守时创建人按普通成员算，会话可记下自动换过模型`

---

### Task 3: `ensure_capacity`：换席位、排切换作业、等额度

自动切换动手的那一半。入口 `ensure_capacity` 看这位员工当前席位的账号是不是用完了，返回这一轮该怎么办（`Act`）：

| `Act.kind` | 含义 | 调用方该做什么 |
|---|---|---|
| `off` | 全平台不是 `on`，或这位员工设为不换；经 `ensure_within` 调用时，自动切换出错或超时也是它 | 照旧处理 |
| `healthy` | 当前席位的账号有余量（没用完，或别人刚换好） | 这一轮照常跑 |
| `seat` | 刚换了席位，实例没变 | 这一轮照常跑 |
| `relay` | 换实例的作业在排队或进行中（`started` 表示是这次新排的） | 放回队列等它 |
| `wait` | 哪儿都没有余量；`resume_at` 是预计恢复时间，`first` 表示这个会话在这次事件里第一次等 | 放回队列等到那时 |

`plan_switch` 只读库、不取锁，排出来的方案到动手时可能已经过时。所以这里每一步动手前都按库里此刻的状态再看一遍：

- **该不该换**（防来回切换）：账号记成了用完才换；或这一轮刚在当前实例的当前席位上撞了限。员工已不在撞限的实例上、撞限的是已换走的旧席位、旧驱动没报席位而席位刚被自动换过——这三种撞限不算数（Planner rulings 第 2 条）。等到席位锁之后再判一次。
- **换席位**：拿到席位锁之后重新排方案（席位的登录状态、各账号的余量都取此刻的），并确认员工还在这个实例上、还能切换。余量不知道的先读一次额度。节点说席位不能用时记失败，试下一个。
- **排切换作业**：锁住员工之后确认它还在原来的实例上、还能切换、创建人账号还在用，再过 `validate_switch(unattended=True)`（创建人按普通成员算；普通员工不进助理节点的校验在里面，带节点锁）。
- **不挤到同一台**：一个账号用完时它上面的员工会同时来挑，而绑定数要等切换做完才变。动手前把各实例上「排队或进行中的自动切换作业」和「10 分钟内自动换成的」个数算进排序（`auto_switch.spread`）。

调用方不直接调 `ensure_capacity`，而是调 `ensure_within(seconds, ...)`：出任何错、或超过时限还没有结论，都返回 `Act("off")`。超时不取消：换到一半的在后台做完并记下来。

这一步只加模块和它的用例，还没有任何调用方（任务 5、6、7 接上）。自动排的切换作业由任务 4 让处理器认得。

**Files:**
- Create: `coreman/core/bots/auto_switch_act.py`
- Modify: `coreman/core/bots/auto_switch.py`（加 `spread`）
- Modify: `coreman/core/bots/switch_relay.py`（`validate_switch` 加 `unattended`）
- Modify: `tests/integration/auto_switch_helpers.py`
- Test: `tests/integration/test_auto_switch_act.py`（新）

**Interfaces:**
- Consumes: 任务 1 的 `seat_switch.activate`、`seat_switch.guard`、`SeatSwitchBusy`；任务 2 的 `plan_switch(..., exhausted=True)`、`Candidate.until`、`Candidate.as_json`、`relay_policy.member_can_use`；第 2a 期的 `auto_switch.mode`、`setting_of`、`plannable`、`origin_of`、`record`、`Origin`、`Candidate`；第 1 期的 `seat_probe.probe_seat_quota(session, relay, seat_id, cipher) -> bool`（返回是否读到并存下了用量；会提交；节点或这种 AI 不支持时抛 `SeatProbeUnsupported`）；`capacity.of_account`；`switch_relay.validate_switch`、`SwitchError`。
- Produces（`coreman/core/bots/auto_switch.py`）：`spread(plan: Sequence[Candidate], incoming: Mapping[uuid.UUID, int]) -> list[Candidate]`。
- Produces（`coreman/core/bots/switch_relay.py`）：`validate_switch(..., unattended: bool = False)`——为真时另外要求员工在用、`actor`（员工创建人）账号在用，并按 `member_can_use` 再过一遍目标。
- Produces（`coreman/core/bots/auto_switch_act.py`）：
  - 常量见 Global Constraints；`AUDIT_LOGIN = "auto-switch"`。
  - `Act(kind: Literal["off", "healthy", "seat", "relay", "wait"], resume_at: datetime | None = None, first: bool = False, started: bool = False)`（冻结的 dataclass）。
  - `async def ensure_capacity(factory: async_sessionmaker[AsyncSession], store: SettingsStore, cipher: Cipher | None, *, bot_id: uuid.UUID, trigger: str, now: datetime, session_key: str | None = None, switches: int = 0, hit: bool = False, hit_seat: str | None = None, hit_relay_id: uuid.UUID | None = None) -> Act`。
  - `async def ensure_within(seconds: float, factory, store, cipher, **kwargs) -> Act`——同上，但不抛异常、不超过 `seconds` 秒。
  - 模块属性 `call_agent`（从 `coreman.core.relay.agent_client` 引入；用例给它打桩）。
- Produces（测试公共件）：`set_mode(session, value)`、`SeatAgent`（假的节点席位操作）。

- [ ] **Step 1: 测试公共件**

`tests/integration/auto_switch_helpers.py`：

```diff
 from typing import Any
 
 from sqlalchemy.ext.asyncio import AsyncSession
 
-from coreman.core.db.models import RelayServer, RuntimeAccount, RuntimeNode
+from coreman.core.db.models import RelayServer, RuntimeAccount, RuntimeNode, Setting
 from tests.fakes.runtime_node import add_node
 
 NOW = datetime.now(UTC)
 RESET_5H = NOW + timedelta(hours=3)
...
         row.probed_at = datetime.now(UTC)
     session.add(row)
     await session.flush()
     return row
+
+
+async def set_mode(session: AsyncSession, value: str) -> None:
+    """全平台自动切换的档位（off / observe / on）。"""
+    session.add(Setting(key="auto_switch_mode", value=value))
+    await session.commit()
+
+
+class SeatAgent:
+    """假的节点席位操作：记下收到的操作，`seat-activate` 之后返回换好的席位清单。
+
+    `fail` 给了就让换席位报这个错；`quota` 是 `seat-quota-probe` 返回的额度（None 表示读不到）。
+    """
+
+    def __init__(self, seats: list[dict[str, Any]], *, fail: Exception | None = None) -> None:
+        self.seats = [dict(s) for s in seats]
+        self.fail = fail
+        self.quota: dict[str, Any] | None = None
+        self.calls: list[tuple[str, dict[str, Any]]] = []
+
+    async def __call__(
+        self, relay: RelayServer, cipher: object, operation: str, payload: dict | None = None
+    ) -> dict[str, Any]:
+        self.calls.append((operation, dict(payload or {})))
+        if operation == "seat-quota-probe":
+            return {"success": True, "rate_limits": self.quota}
+        if self.fail is not None:
+            raise self.fail
+        if operation == "seat-activate":
+            for item in self.seats:
+                item["active"] = item["id"] == (payload or {})["seat_id"]
+        return {"success": True, "seats": self.seats}
+
+    def operations(self) -> list[str]:
+        return [name for name, _ in self.calls]
```

- [ ] **Step 2: 写失败的测试**

新建 `tests/integration/test_auto_switch_act.py`：

```python
"""ensure_capacity：当前席位的账号用完时换运行时，并告诉调用方这一轮怎么办。"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bots import auto_switch, auto_switch_act, switch_relay
from coreman.core.bots.auto_switch_act import Act, ensure_capacity
from coreman.core.crypto import Cipher
from coreman.core.db.models import (
    AuditLog,
    AutoSwitchEvent,
    Bot,
    RuntimeNode,
    Task,
    Team,
    User,
)
from coreman.core.db.session import make_session_factory
from coreman.core.relay import accounts, seat_probe, seat_switch
from coreman.core.relay.agent_client import AgentError
from coreman.core.settings_store import SettingsStore
from tests.integration.auto_switch_helpers import (
    SeatAgent,
    account_quota,
    backend,
    bring_online,
    other_relay,
    seat,
    set_mode,
)
from tests.integration.worker_helpers import MASTER, seed_bot

S1, S2 = "aaaaaaaaaaaa", "bbbbbbbbbbbb"
SOON = timedelta(hours=2)


@pytest.fixture(autouse=True)
def _skip_memory_transfer(monkeypatch: pytest.MonkeyPatch) -> None:
    """这里只看切换的决定与记录；搬文件、搬记忆另有用例覆盖，不连节点。"""

    async def not_configured(*_args: object, **_kwargs: object) -> tuple[str, bool, set]:
        return "not_configured", False, set()

    monkeypatch.setattr(switch_relay, "prepare_switch", not_configured)


async def scene(  # type: ignore[no-untyped-def]
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, *seats: dict, mode: str = "on"
):
    """员工在 node-1 / claude 上，当前席位的账号 a@example.com 已知用完（两小时后恢复）。"""
    bot, relay, _ = await seed_bot(session)
    node = await session.get(RuntimeNode, relay.runtime_node_id)
    assert node is not None
    listed = [seat("default", "a@example.com", active=True), *seats]
    await bring_online(session, node, {"claude": backend(*listed), "codex": backend()})
    await account_quota(
        session, "claude", "a@example.com", used=(40, 40), exhausted_until=datetime.now(UTC) + SOON
    )
    await set_mode(session, mode)
    agent = SeatAgent(listed)
    monkeypatch.setattr(auto_switch_act, "call_agent", agent)
    monkeypatch.setattr(seat_probe, "call_agent", agent)
    return bot, relay, node, agent


async def act(db_engine: AsyncEngine, bot: Bot, **kw: object) -> Act:
    factory = make_session_factory(db_engine)
    values: dict = {"trigger": "pre_turn", "now": datetime.now(UTC), "session_key": "zs", **kw}
    return await ensure_capacity(
        factory, SettingsStore(factory), Cipher(MASTER), bot_id=bot.id, **values
    )


async def events(session: AsyncSession) -> list[AutoSwitchEvent]:
    rows = await session.execute(
        select(AutoSwitchEvent)
        .order_by(AutoSwitchEvent.id)
        .execution_options(populate_existing=True)
    )
    return list(rows.scalars())


async def switch_tasks(session: AsyncSession) -> list[Task]:
    rows = await session.execute(select(Task).where(Task.kind == "relay_switch").order_by(Task.id))
    return list(rows.scalars())


@pytest.mark.parametrize("mode", ["off", "observe"])
async def test_nothing_happens_unless_the_platform_mode_is_on(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    bot, _, _, agent = await scene(db_session, monkeypatch, seat(S1, "b@example.com"), mode=mode)
    await account_quota(db_session, "claude", "b@example.com")
    await db_session.commit()
    assert await act(db_engine, bot) == Act("off")
    assert agent.calls == [] and await events(db_session) == []


async def test_bot_that_opted_out_and_healthy_account_are_left_alone(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, _, _, agent = await scene(db_session, monkeypatch, seat(S1, "b@example.com"))
    await account_quota(db_session, "claude", "b@example.com")
    bot.auto_switch = "off"
    await db_session.commit()
    assert await act(db_engine, bot) == Act("off")
    bot.auto_switch = "on"
    row = await db_session.get(accounts.RuntimeAccount, ("claude", "a@example.com"))
    assert row is not None
    row.exhausted_until = None
    await db_session.commit()
    # 当前账号没用完：不换。防来回切换靠的就是这一条。
    assert await act(db_engine, bot) == Act("healthy")
    assert agent.calls == [] and await events(db_session) == []


async def test_switches_to_another_seat_and_records_it(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, relay, node, agent = await scene(db_session, monkeypatch, seat(S1, "b@example.com"))
    await account_quota(db_session, "claude", "b@example.com", used=(20, 30))
    await db_session.commit()
    assert await act(db_engine, bot) == Act("seat")
    assert agent.calls == [("seat-activate", {"seat_id": S1})]
    await db_session.refresh(node)
    assert accounts.active_seat(node, "claude") == S1
    assert node.capabilities["claude"]["account"] == "b@example.com"
    # 实例上的额度换成了新席位账号的。
    await db_session.refresh(relay)
    assert float(relay.rate_limit_7d_used_pct) == 30.0
    (row,) = await events(db_session)
    assert (row.trigger, row.mode, row.outcome, row.lossy) == ("pre_turn", "on", "switched", False)
    assert (row.from_seat_id, row.from_account) == ("default", "a@example.com")
    assert (row.tier, row.kind, row.target_seat_id, row.target_account) == (
        1,
        "seat",
        S1,
        "b@example.com",
    )
    assert row.duration_ms is not None and row.error is None
    # 审计与手动切换同一个动作，操作人是平台。
    audit = (
        await db_session.execute(select(AuditLog).where(AuditLog.action == "runtime.seat_activate"))
    ).scalar_one()
    assert (audit.actor_id, audit.actor_login, audit.target_id) == (
        None,
        "auto-switch",
        str(node.id),
    )
    assert audit.diff == {"seat": ["default", S1], "bot": [None, str(bot.id)]}
    # 换好之后当前账号有余量：再来一次什么都不做。
    assert await act(db_engine, bot) == Act("healthy")
    assert len(agent.calls) == 1


async def test_seat_without_a_reading_is_probed_before_it_is_chosen(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, _, node, agent = await scene(
        db_session, monkeypatch, seat(S1, "b@example.com"), seat(S2, "c@example.com")
    )
    node.capabilities = {
        **node.capabilities,
        "claude": {**node.capabilities["claude"], "seat_quota_probe_v1": True},
    }
    await db_session.commit()
    # 第一个席位读不到额度：跳过；第二个读到了：用它。
    readings = iter([{"read_status": "no_data"}, {"seven_day": {"used_percentage": 12.5}}])
    original = agent.__call__

    async def probing(relay, cipher, operation, payload=None):  # type: ignore[no-untyped-def]
        if operation == "seat-quota-probe":
            agent.quota = next(readings)
        return await original(relay, cipher, operation, payload)

    monkeypatch.setattr(auto_switch_act, "call_agent", probing)
    monkeypatch.setattr(seat_probe, "call_agent", probing)
    assert await act(db_engine, bot) == Act("seat")
    assert agent.calls == [
        ("seat-quota-probe", {"seat_id": S1}),
        ("seat-quota-probe", {"seat_id": S2}),
        ("seat-activate", {"seat_id": S2}),
    ]
    skipped, switched = await events(db_session)
    assert (skipped.outcome, skipped.target_seat_id) == ("skipped", S1)
    assert "读不到额度" in (skipped.error or "")
    assert (switched.outcome, switched.target_seat_id) == ("switched", S2)


async def test_failed_seat_falls_through_to_another_runtime(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, relay, node, agent = await scene(db_session, monkeypatch, seat(S1, "b@example.com"))
    await account_quota(db_session, "claude", "b@example.com")
    spare = await other_relay(db_session, "node-2")
    await db_session.commit()
    agent.fail = AgentError("席位操作未完成", detail="该席位未登录，请先登录")
    assert await act(db_engine, bot) == Act("relay", started=True)
    # 换席位失败：当前席位没变，记一条原因；接着排了换实例的作业。
    await db_session.refresh(node)
    assert accounts.active_seat(node, "claude") == "default"
    (failed,) = await events(db_session)
    assert (failed.outcome, failed.kind, failed.target_seat_id) == ("failed", "seat", S1)
    assert failed.error == "席位操作未完成"
    (task,) = await switch_tasks(db_session)
    assert (task.status, task.lane, task.priority, task.user_id) == (
        "queued",
        "normal",
        5,
        bot.created_by,
    )
    assert task.payload["origin"] == "auto"
    assert task.payload["user_id"] == str(bot.created_by)
    assert task.payload["target_relay_server_id"] == str(spare.id)
    assert task.payload["workspace_mode"] == "copy" and "chat_id" not in task.payload
    assert task.payload["auto"]["trigger"] == "pre_turn"
    assert task.payload["auto"]["origin"] == {
        "relay_id": str(relay.id),
        "seat_id": "default",
        "account": "a@example.com",
    }
    assert task.payload["auto"]["candidate"]["relay_id"] == str(spare.id)
    # 作业还在排队：别的轮次等它，不再排第二个，也不再去碰刚失败的席位。
    assert await act(db_engine, bot) == Act("relay")
    assert len(await switch_tasks(db_session)) == 1
    assert agent.operations() == ["seat-activate"]


async def test_nowhere_to_go_waits_until_the_earliest_recovery(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, _, _, agent = await scene(db_session, monkeypatch, seat(S1, "b@example.com"))
    now = datetime.now(UTC)
    # 另一个席位的账号更早恢复：等到它。
    earlier = now + timedelta(minutes=40)
    await account_quota(db_session, "claude", "b@example.com", used=None, exhausted_until=earlier)
    await db_session.commit()
    first = await act(db_engine, bot, now=now)
    assert first == Act("wait", resume_at=earlier, first=True)
    assert agent.calls == []
    (row,) = await events(db_session)
    assert (row.outcome, row.kind, row.resume_at, row.error) == ("waiting", None, earlier, None)
    assert row.detail["session_key"] == "zs" and row.detail["waits"] == 1
    # 同一个会话在同一次事件里再等：不算第一次，只更新那条记录。
    again = await act(db_engine, bot, now=now + timedelta(minutes=5))
    assert again == Act("wait", resume_at=earlier, first=False)
    (row,) = await events(db_session)
    assert row.detail["waits"] == 2
    # 另一个会话各算各的。
    other = await act(db_engine, bot, now=now + timedelta(minutes=5), session_key="group-1")
    assert other.first is True and len(await events(db_session)) == 2
    # 上次预计恢复之后很久又没余量（另一个席位又撞了限）：是新的一次事件。
    spare = await db_session.get(accounts.RuntimeAccount, ("claude", "b@example.com"))
    assert spare is not None
    spare.exhausted_until = now + timedelta(hours=3)
    await db_session.commit()
    later = await act(db_engine, bot, now=earlier + timedelta(minutes=30))
    assert later.first is True and len(await events(db_session)) == 3


async def test_unknown_recovery_time_backs_off(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, _, node, _ = await scene(db_session, monkeypatch)
    # 节点没报账号：撞了限也记不到账号上，不知道什么时候恢复。
    await bring_online(db_session, node, {"claude": {"installed": True, "login": "ready"}})
    await db_session.commit()
    now = datetime.now(UTC)
    first = await act(db_engine, bot, trigger="limit_hit", hit=True, now=now)
    assert first == Act("wait", resume_at=now + timedelta(minutes=30), first=True)
    second_at = now + timedelta(minutes=31)
    second = await act(db_engine, bot, trigger="limit_hit", hit=True, now=second_at)
    assert second == Act("wait", resume_at=second_at + timedelta(hours=1), first=False)
    # 没撞限的轮次（开轮前）看不出这个账号用完了：照常跑。
    assert await act(db_engine, bot, now=now) == Act("healthy")


async def test_all_candidates_failing_is_recorded_as_a_failure(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, _, _, agent = await scene(db_session, monkeypatch, seat(S1, "b@example.com"))
    await account_quota(db_session, "claude", "b@example.com")
    await db_session.commit()
    agent.fail = AgentError("席位操作未完成")
    result = await act(db_engine, bot)
    assert result.kind == "wait" and result.first is True
    attempt, final = await events(db_session)
    assert (attempt.outcome, attempt.kind) == ("failed", "seat")
    # 收口的那条没有目标：候选都没换成。告警按它报「自动切换失败」。
    assert (final.outcome, final.kind, final.error) == ("failed", None, "所有候选都没有换成")
    assert final.resume_at == result.resume_at


async def test_a_message_stops_switching_after_three_times(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, _, _, agent = await scene(db_session, monkeypatch, seat(S1, "b@example.com"))
    await account_quota(db_session, "claude", "b@example.com")
    await db_session.commit()
    result = await act(db_engine, bot, switches=3)
    assert result.kind == "wait" and agent.calls == []
    (row,) = await events(db_session)
    assert row.outcome == "waiting"


async def test_limit_hit_on_a_seat_that_was_already_switched_away_changes_nothing(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 别人刚把席位换到了 S1；这一轮是换之前在 default 上开的，现在才撞限。
    bot, _, node, agent = await scene(db_session, monkeypatch, seat(S1, "b@example.com"))
    await account_quota(db_session, "claude", "b@example.com")
    await bring_online(
        db_session,
        node,
        {
            "claude": backend(
                seat("default", "a@example.com"), seat(S1, "b@example.com", active=True)
            )
        },
    )
    await db_session.commit()
    result = await act(db_engine, bot, trigger="limit_hit", hit=True, hit_seat="default")
    assert result == Act("healthy")
    assert agent.calls == [] and await events(db_session) == []


async def test_second_bot_waits_for_the_seat_switch_in_flight(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, _, node, agent = await scene(db_session, monkeypatch, seat(S1, "b@example.com"))
    await account_quota(db_session, "claude", "b@example.com")
    await db_session.commit()
    monkeypatch.setattr(auto_switch_act, "SEAT_POLL_SECONDS", 0.05)
    factory = make_session_factory(db_engine)
    async with seat_switch.guard(factory, node.id, "claude"):
        # 别的员工的轮次正在换这台节点的席位：这一位等它。
        waiting = asyncio.create_task(act(db_engine, bot))
        await asyncio.sleep(0.2)
        assert not waiting.done()
        # 那一位换好了：当前席位变成 S1。
        await bring_online(
            db_session,
            node,
            {
                "claude": backend(
                    seat("default", "a@example.com"), seat(S1, "b@example.com", active=True)
                )
            },
        )
        await db_session.commit()
    assert await asyncio.wait_for(waiting, 5) == Act("healthy")
    # 等到之后发现已经换好：自己不再换一次。
    assert agent.calls == []


async def test_giving_up_on_a_stuck_seat_switch_puts_the_turn_back(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, _, node, agent = await scene(db_session, monkeypatch, seat(S1, "b@example.com"))
    await account_quota(db_session, "claude", "b@example.com")
    await db_session.commit()
    monkeypatch.setattr(auto_switch_act, "SEAT_POLL_SECONDS", 0.05)
    monkeypatch.setattr(auto_switch_act, "SEAT_WAIT_SECONDS", 0.2)
    async with seat_switch.guard(make_session_factory(db_engine), node.id, "claude"):
        assert await act(db_engine, bot) == Act("relay")
    assert agent.calls == []


async def colleague(session: AsyncSession, bot: Bot, key: str) -> Bot:
    """和 `bot` 绑在同一个实例上的另一位员工。"""
    other = Bot(
        bot_key=key,
        platform="wecom",
        name=key,
        created_by=bot.created_by,
        relay_server_id=bot.relay_server_id,
        model=bot.model,
        working_dir=f"/data/skills/{key}",
        credentials_enc=bot.credentials_enc,
    )
    session.add(other)
    await session.flush()
    return other


async def test_employees_on_one_exhausted_account_are_spread_over_the_candidates(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, _, _, _ = await scene(db_session, monkeypatch)
    second = await colleague(db_session, bot, "second_bot")
    third = await colleague(db_session, bot, "third_bot")
    near = await other_relay(db_session, "node-2", used=(10, 5))
    far = await other_relay(db_session, "node-3", used=(30, 30))
    await db_session.commit()
    # 第一位挑用量最低的那台。
    assert await act(db_engine, bot) == Act("relay", started=True)
    # 第二位此刻看到的绑定数还没变（作业还在排队）：不跟着挤过去，去另一台。
    assert await act(db_engine, second) == Act("relay", started=True)
    # 两台各有一位要来：第三位回到用量低的那台。
    assert await act(db_engine, third) == Act("relay", started=True)
    chosen = [t.payload["target_relay_server_id"] for t in await switch_tasks(db_session)]
    assert chosen == [str(near.id), str(far.id), str(near.id)]


async def test_manager_created_employee_does_not_spill_onto_restricted_runtimes(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coreman.core.bots.switch_relay import SwitchError, validate_switch

    bot, _, _, _ = await scene(db_session, monkeypatch)
    team = Team(slug="other", name_zh="别的团队")
    db_session.add(team)
    await db_session.flush()
    admins = await other_relay(db_session, "admins-only", visibility="admins")
    await other_relay(db_session, "other-team", team_id=team.id)
    creator = await db_session.get(User, bot.created_by)
    assert creator is not None
    creator.role = "platform_admin"
    await db_session.commit()
    # 创建人是管理者，手动切换时这两台都能去；无人值守时都不去，只能等。
    result = await act(db_engine, bot)
    assert result.kind == "wait" and await switch_tasks(db_session) == []
    (row,) = await events(db_session)
    assert (row.outcome, row.kind) == ("waiting", None)
    # 排方案之后目标才被改成仅管理员可见：动手前的校验同样按普通成员挡下。
    await validate_switch(
        db_session, bot=bot, target=admins, model=None, actor=creator, member_ids=set()
    )
    with pytest.raises(SwitchError) as refused:
        await validate_switch(
            db_session,
            bot=bot,
            target=admins,
            model=None,
            actor=creator,
            member_ids=set(),
            unattended=True,
        )
    assert refused.value.message == "自动切换不去仅管理员可见或别的团队的运行时"


async def test_relay_candidate_is_rechecked_when_the_job_is_queued(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, _, _, _ = await scene(db_session, monkeypatch)
    await other_relay(db_session, "node-2")
    await db_session.commit()
    stale = await auto_switch.plan_switch(db_session, bot, datetime.now(UTC))
    assert [c.kind for c in stale] == ["relay"]

    async def outdated(*_args: object, exhausted: bool = False, **_kw: object) -> list:
        # 排方案和动手之间隔着等锁、读额度：这里让方案停在创建人账号被停用之前。
        return [] if exhausted else list(stale)

    monkeypatch.setattr(auto_switch, "plan_switch", outdated)
    creator = await db_session.get(User, bot.created_by)
    assert creator is not None
    creator.status = "disabled"
    await db_session.commit()
    result = await act(db_engine, bot)
    assert result.kind == "wait" and await switch_tasks(db_session) == []
    skipped, final = await events(db_session)
    assert (skipped.outcome, skipped.kind) == ("skipped", "relay")
    assert skipped.error == "员工的创建人账号已停用或不存在"
    assert (final.outcome, final.kind) == ("failed", None)


async def test_runtime_without_a_reading_is_probed_through_its_active_seat(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, _, _, agent = await scene(db_session, monkeypatch)
    # 没有任何额度数据的两台：一台节点没升级读不了，一台读得到。
    old = await other_relay(db_session, "node-2", used=None)
    new = await other_relay(
        db_session,
        "node-3",
        used=None,
        capabilities={"claude": backend(seat_quota_probe_v1=True)},
    )
    await db_session.commit()
    agent.quota = {"seven_day": {"used_percentage": 12.5}}
    assert await act(db_engine, bot) == Act("relay", started=True)
    assert agent.calls == [("seat-quota-probe", {"seat_id": "default"})]
    (skipped,) = await events(db_session)
    assert (skipped.outcome, skipped.target_relay_id) == ("skipped", old.id)
    assert "读不到额度" in (skipped.error or "")
    (task,) = await switch_tasks(db_session)
    assert task.payload["target_relay_server_id"] == str(new.id)
    # 这次决定凭的是账号已记成用完，不是撞限本身。
    assert task.payload["auto"]["hit"] is False


async def test_unattributed_limit_hit_right_after_a_seat_switch_gets_one_more_try(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, _, node, agent = await scene(
        db_session, monkeypatch, seat(S1, "b@example.com"), seat(S2, "c@example.com")
    )
    await account_quota(db_session, "claude", "b@example.com", used=(10, 10))
    await account_quota(db_session, "claude", "c@example.com", used=(20, 20))
    await db_session.commit()
    assert await act(db_engine, bot) == Act("seat")
    await db_session.refresh(node)
    assert accounts.active_seat(node, "claude") == S1
    # 换之前在旧席位上开的一轮现在才撞限，驱动没报是哪个席位：先当作旧席位的，不再换一次。
    assert await act(db_engine, bot, trigger="limit_hit", hit=True) == Act("healthy")
    assert agent.operations() == ["seat-activate"]
    # 报了席位、撞限的正是现在这个席位：新账号确实用完了，接着换。
    assert await act(db_engine, bot, trigger="limit_hit", hit=True, hit_seat=S1) == Act("seat")
    await db_session.refresh(node)
    assert accounts.active_seat(node, "claude") == S2
    # 没报席位，但这条消息已经续跑过一次（上面那种存疑只给一次）：照常当作当前席位用完。
    assert await act(db_engine, bot, trigger="limit_hit", hit=True, switches=1) == Act("seat")
    assert agent.operations() == ["seat-activate"] * 3


async def test_limit_hit_on_a_runtime_the_employee_already_left_is_not_evidence(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, relay, _, agent = await scene(db_session, monkeypatch, seat(S1, "b@example.com"))
    await account_quota(db_session, "claude", "b@example.com")
    row = await db_session.get(accounts.RuntimeAccount, ("claude", "a@example.com"))
    assert row is not None
    row.exhausted_until = None
    await db_session.commit()
    moved = await act(db_engine, bot, trigger="limit_hit", hit=True, hit_relay_id=uuid.uuid4())
    assert moved == Act("healthy") and agent.calls == []
    here = await act(
        db_engine, bot, trigger="limit_hit", hit=True, hit_relay_id=relay.id, hit_seat="default"
    )
    assert here == Act("seat")


async def test_account_is_usable_again_at_the_moment_it_recovers(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, _, _, _ = await scene(db_session, monkeypatch)
    row = await db_session.get(accounts.RuntimeAccount, ("claude", "a@example.com"))
    assert row is not None and row.exhausted_until is not None
    until = row.exhausted_until
    await db_session.commit()
    # 等额度的任务排到恢复时间再被认领：那一刻必须已经算有余量，否则会一直等下去。
    before = await act(db_engine, bot, now=until - timedelta(minutes=5))
    assert before.kind == "wait" and before.resume_at == until
    assert await act(db_engine, bot, now=until) == Act("healthy")


async def test_ensure_within_never_raises_and_never_waits_past_its_budget(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, _, _, _ = await scene(db_session, monkeypatch)
    await db_session.commit()
    factory = make_session_factory(db_engine)
    args = (factory, SettingsStore(factory), Cipher(MASTER))
    kw = {"bot_id": bot.id, "trigger": "pre_turn", "now": datetime.now(UTC)}

    async def boom(*_a: object, **_k: object) -> Act:
        raise RuntimeError("boom")

    monkeypatch.setattr(auto_switch_act, "ensure_capacity", boom)
    assert await auto_switch_act.ensure_within(5, *args, **kw) == Act("off")
    finished: list[int] = []

    async def slow(*_a: object, **_k: object) -> Act:
        await asyncio.sleep(0.3)
        finished.append(1)
        return Act("seat")

    monkeypatch.setattr(auto_switch_act, "ensure_capacity", slow)
    started = asyncio.get_running_loop().time()
    assert await auto_switch_act.ensure_within(0.05, *args, **kw) == Act("off")
    assert asyncio.get_running_loop().time() - started < 0.25
    # 超时不取消：换到一半的在后台做完。
    await asyncio.sleep(0.4)
    assert finished == [1]
```

- [ ] **Step 3: 跑测试确认失败**

Run: `uv run pytest tests/integration/test_auto_switch_act.py -q`
Expected: 收集时报 `ImportError: cannot import name 'auto_switch_act'`。

- [ ] **Step 4: 实现**

`coreman/core/bots/auto_switch.py`：`collections.abc` 多引入一个 `Mapping`，`spread` 加在 `_order` 之后、`_usable` 之前。

```diff
 
 from __future__ import annotations
 
 import uuid
-from collections.abc import Sequence
+from collections.abc import Mapping, Sequence
 from dataclasses import asdict, dataclass
 from datetime import datetime, timedelta
 from typing import Any, Literal
 
...
         c.seat_id or "",
     )
 
 
+def spread(plan: Sequence[Candidate], incoming: Mapping[uuid.UUID, int]) -> list[Candidate]:
+    """动手前重排：同一层、同一档余量里，别的员工刚被换去或正要换去的实例往后排。
+
+    `incoming` 是各实例上这样的员工数。一个账号用完时它上面的员工会同时来挑，绑定数要等切换
+    做完才变：不这样排，所有人都会挑中同一台。其余顺序不变（排序是稳定的）；换席位的候选
+    整台节点一起换，不参与。
+    """
+    return sorted(
+        plan,
+        key=lambda c: (
+            c.tier,
+            _RANK[c.capacity],
+            incoming.get(c.relay_id, 0) if c.kind == "relay" else 0,
+        ),
+    )
+
+
 def _usable(node: RuntimeNode | None) -> bool:
     return bool(node is not None and node.is_active and not node.draining and online(node))
 
 
```

`coreman/core/bots/switch_relay.py` 的 `validate_switch`：

```diff
 from coreman.core.audit import diff_dict, record_audit
 from coreman.core.bots.events import notify_bot_changed
 from coreman.core.bots.permissions import can_switch_relay, relay_allowed_for_bot
 from coreman.core.bots.relay_policy import (
+    member_can_use,
     relay_available,
     relay_visible,
     validate_backend_ready,
     validate_model_for_relay,
...
     actor: User,
     member_ids: set[uuid.UUID],
     workspace_mode: WorkspaceMode = "copy",
     target_directory: str | None = None,
+    unattended: bool = False,
 ) -> str:
     """只做判定、不改任何东西：权限、目标可用、团队、后端就绪、模型；返回换过去用的模型。
 
     后台切换作业在入队前先用它把能当场拒绝的都拒绝掉，作业执行时 switch_relay 还会再判一次。
+    `unattended=True` 是额度用完时平台自己换（`actor` 是员工创建人）：没有人在场确认，所以
+    另外要求员工在用、创建人账号在用，并且把创建人当普通成员过可见性与团队策略。
     """
+    if unattended and (not bot.enabled or actor.status != "active"):
+        raise SwitchError(403, "员工已停用或创建人账号不可用，不自动切换")
     if not can_switch_relay(actor, bot, member_ids) or not visible_to(bot, actor):
         # 助理只有所有者能改绑：上线前由管理者排进队列的作业执行时也在这里挡下。
         raise SwitchError(403, "没有权限执行该操作")
     if inactive_assistant(bot):
...
     if not same_relay and not relay_allowed_for_bot(
         actor, target, bot_team_id=bot.team_id, creator_team_id=creator.team_id if creator else None
     ):
         raise SwitchError(422, "目标运行时不属于本团队或公共池")
+    if (
+        unattended
+        and not same_relay
+        and not member_can_use(
+            actor,
+            target,
+            bot_team_id=bot.team_id,
+            creator_team_id=creator.team_id if creator else None,
+        )
+    ):
+        raise SwitchError(422, "自动切换不去仅管理员可见或别的团队的运行时")
     catalog = await load_catalog(session)
     if not same_relay:
         try:
             await validate_backend_ready(session, target)
```

新建 `coreman/core/bots/auto_switch_act.py`：

```python
"""额度用完时自动换运行时：动手的那一半。全平台档位（`auto_switch_mode`）为 on 时才会走到。

入口是 `ensure_capacity`：看这位员工当前席位的账号是不是用完了，用完就按 `plan_switch` 排好的
候选依次试——换席位当场完成；换到别的实例是排一个后台切换作业（与管理台的切换同一个）；
都不行就算出额度最早什么时候恢复，让调用方把这一轮放回队列等。每试一个候选记一条
`auto_switch_events`。调用方（开轮前、轮中撞限、定时任务）只看返回的 `Act` 决定这一轮怎么办，
并且一律经 `ensure_within` 调用：出错或超时都按「没开」处理，这一轮照旧收尾。

防来回切换靠一条前提：只有「当前席位的账号确实用完了」才换。刚换上的新账号只要没用完，
不论过了多久都不会被换走。动手之前的每一步都重新看一眼库里此刻的状态，不拿排方案时的旧数。
"""

from __future__ import annotations

import asyncio
import time
import uuid
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Literal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from coreman.core.audit import record_audit
from coreman.core.bots import auto_switch
from coreman.core.bots.auto_switch import Candidate, Origin
from coreman.core.bots.switch_relay import SwitchError, validate_switch
from coreman.core.bus import tasks
from coreman.core.crypto import Cipher
from coreman.core.db.models import (
    AutoSwitchEvent,
    Bot,
    BotMember,
    RelayServer,
    RuntimeAccount,
    RuntimeNode,
    Task,
    User,
)
from coreman.core.errors import ApiError
from coreman.core.logging import get_logger
from coreman.core.relay import accounts, seat_probe, seat_switch
from coreman.core.relay.agent_client import AgentError, call_agent
from coreman.core.relay.capacity import Capacity, of_account
from coreman.core.settings_store import SettingsStore

log = get_logger(__name__)

# 换实例的作业在排队或进行中：等它的那一轮隔这么久再看一眼（员工进入迁移后任务本来就不会被认领）。
RELAY_WAIT_SECONDS = 15.0
# 哪儿都没余量、又不知道什么时候恢复：过这么久再试；同一次事件里逐次加倍，最长 6 小时。
WAIT_FALLBACK = timedelta(minutes=30)
WAIT_FALLBACK_MAX = timedelta(hours=6)
# 最长等这么久，与业务系统任务等额度一致。
WAIT_MAX = timedelta(days=7)
# 一条消息最多引发这么多次切换，之后只等不换。
MAX_SWITCHES = 3
# 刚失败过（或读不到额度被跳过）的候选，这么久之内不再试。
RETRY_AFTER = timedelta(minutes=30)
# 上一次等待预计恢复之后这么久之内又没余量：算同一次事件，不再重复告诉会话。
SAME_INCIDENT = timedelta(minutes=15)
# 自动换席位记审计时的操作人。
AUDIT_LOGIN = "auto-switch"
# 同一台节点上别人正在换席位时：最多等这么久，每隔这么久看一次；等不到就把这一轮放回队列。
SEAT_WAIT_SECONDS = 20.0
SEAT_POLL_SECONDS = 2.0
# 一轮对话（或一次定时执行）最多等自动切换这么久；超过就照旧收尾，换到一半的在后台做完。
TURN_BUDGET_SECONDS = 60.0
# 席位刚被自动换过、这么久之内又来一次说不清是哪个席位撞的限：先不当作新席位用完的依据。
FLAP_WINDOW = timedelta(minutes=10)
# 同一次事件里别的员工刚被换去、或正要换去的实例往后排：看这么久之内的。
HERD_WINDOW = timedelta(minutes=10)


@dataclass(frozen=True)
class Act:
    """这一轮该怎么办。

    - `off`：自动切换没开（全平台不是 on，或这位员工设为不换），或自动切换自己出了错：照旧处理。
    - `healthy`：当前席位的账号还有余量（没用完，或别人刚换好）：这一轮照常跑。
    - `seat`：刚换了席位，实例没变：这一轮照常跑。
    - `relay`：换实例的作业在排队或进行中：这一轮放回队列等它（`started` 表示是这次新排的）。
    - `wait`：哪儿都没有余量：放回队列等到 `resume_at`；`first` 表示这个会话在这次事件里
      第一次等，可以告诉使用者一声。
    """

    kind: Literal["off", "healthy", "seat", "relay", "wait"]
    resume_at: datetime | None = None
    first: bool = False
    started: bool = False


class _Skip(Exception):
    """这个候选现在不能用（读不到额度、读出来已用完、动手前复查没过）：跳过，不算切换失败。"""


async def _current(
    session: AsyncSession, relay_id: uuid.UUID, now: datetime
) -> tuple[RelayServer | None, Origin | None, Capacity]:
    """员工所在实例此刻的当前席位、它的账号，以及这个账号的余量。"""
    relay = await session.get(RelayServer, relay_id, populate_existing=True)
    if relay is None or relay.runtime_node_id is None:
        return None, None, Capacity("unknown")
    origin = await auto_switch.origin_of(session, relay, None)
    node = await session.get(RuntimeNode, relay.runtime_node_id)
    key = accounts.seat_ref(node, relay.model_provider, None).account
    row = (
        await session.get(RuntimeAccount, (relay.model_provider, key), populate_existing=True)
        if key
        else None
    )
    return relay, origin, of_account(row, relay.model_provider, now, relay=relay)


async def _switch_in_flight(session: AsyncSession, bot: Bot) -> bool:
    """这位员工已经有一个切换作业（或别的工作目录操作）在排队或进行中。"""
    if bot.workspace_state in {"migrating", "initializing", "busy"}:
        return True
    found = await session.scalar(
        select(Task.id)
        .where(Task.bot_id == bot.id, Task.kind == "relay_switch", Task.status.in_(tasks.OPEN))
        .limit(1)
    )
    return found is not None


async def _seat_just_switched(session: AsyncSession, relay_id: uuid.UUID, now: datetime) -> bool:
    """这个实例所在节点的席位在 `FLAP_WINDOW` 之内被自动换过。"""
    found = await session.scalar(
        select(AutoSwitchEvent.id)
        .where(
            AutoSwitchEvent.outcome == "switched",
            AutoSwitchEvent.kind == "seat",
            AutoSwitchEvent.target_relay_id == relay_id,
            AutoSwitchEvent.created_at > now - FLAP_WINDOW,
        )
        .limit(1)
    )
    return found is not None


async def _incoming(session: AsyncSession, now: datetime) -> Counter[uuid.UUID]:
    """各实例上「平台正要换来」和「刚换来」的员工数：排队或进行中的自动切换作业，加上
    `HERD_WINDOW` 之内换成的。绑定数要等作业做完才变，一个账号用完时它上面的员工会同时来挑。"""
    counts: Counter[uuid.UUID] = Counter()
    target = Task.payload["target_relay_server_id"].astext
    queued = await session.execute(
        select(target, func.count())
        .where(
            Task.kind == "relay_switch",
            Task.status.in_(tasks.OPEN),
            Task.payload["origin"].astext == "auto",
        )
        .group_by(target)
    )
    for value, count in queued:
        try:
            counts[uuid.UUID(str(value))] += count
        except ValueError:
            continue
    landed = await session.execute(
        select(AutoSwitchEvent.target_relay_id, func.count())
        .where(
            AutoSwitchEvent.outcome == "switched",
            AutoSwitchEvent.kind == "relay",
            AutoSwitchEvent.target_relay_id.is_not(None),
            AutoSwitchEvent.created_at > now - HERD_WINDOW,
        )
        .group_by(AutoSwitchEvent.target_relay_id)
    )
    for relay_id, count in landed:
        counts[relay_id] += count
    return counts


def _target(kind: str | None, relay_id: uuid.UUID | None, seat_id: str | None) -> tuple[Any, ...]:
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
        if _target(c.kind, c.relay_id, c.seat_id) not in tried
    ]
    return auto_switch.spread(plan, await _incoming(session, now))


async def _probe(
    session: AsyncSession,
    relay: RelayServer,
    seat_id: str,
    cipher: Cipher | None,
    now: datetime,
    *,
    active: bool,
) -> None:
    """余量不知道的候选：先用它的席位读一次额度；读不到或读出来已用完就跳过。

    `active` 表示读的是 `relay` 的当前席位（换实例的目标）：节点没报账号时读数只记在实例上。
    """
    try:
        observed = await seat_probe.probe_seat_quota(session, relay, seat_id, cipher)
    except (seat_probe.SeatProbeUnsupported, AgentError, TimeoutError) as exc:
        raise _Skip(f"读不到额度：{exc}") from exc
    await session.commit()
    if not observed:
        raise _Skip("读不到额度")
    node = await session.get(RuntimeNode, relay.runtime_node_id, populate_existing=True)
    key = accounts.seat_ref(node, relay.model_provider, seat_id).account
    row = (
        await session.get(RuntimeAccount, (relay.model_provider, key), populate_existing=True)
        if key
        else None
    )
    fresh = await session.get(RelayServer, relay.id, populate_existing=True) if active else None
    room = of_account(row, relay.model_provider, now, relay=fresh)
    if room.state in ("unknown", "exhausted"):
        raise _Skip("读不到额度" if room.state == "unknown" else "读出来额度已用完")


async def _attempt_failed(
    factory: async_sessionmaker[AsyncSession],
    *,
    bot_id: uuid.UUID,
    trigger: str,
    origin: Origin | None,
    candidate: Candidate,
    plan: list[Candidate],
    error: str,
    skipped: bool,
    started: float,
    now: datetime,
) -> None:
    async with factory() as session:
        await auto_switch.record(
            session,
            bot_id=bot_id,
            trigger=trigger,
            mode="on",
            origin=origin,
            outcome="skipped" if skipped else "failed",
            now=now,
            chosen=candidate,
            plan=plan,
            duration_ms=int((time.monotonic() - started) * 1000),
            error=error,
        )
        await session.commit()
    log.info(
        "auto_switch_candidate_failed",
        bot_id=str(bot_id),
        kind=candidate.kind,
        tier=candidate.tier,
        skipped=skipped,
    )


async def _try_seat(
    factory: async_sessionmaker[AsyncSession],
    cipher: Cipher | None,
    *,
    bot_id: uuid.UUID,
    trigger: str,
    origin: Origin,
    candidate: Candidate,
    plan: list[Candidate],
    now: datetime,
) -> bool:
    """换到这个席位；成功返回 True。失败时绑定和当前席位都没变，记一条原因。调用方持有席位锁，
    `candidate` 出自拿到锁之后重新排的方案（席位的登录状态来自心跳，最多旧一分钟：节点说这个
    席位不能用时按失败记，接着试下一个）。"""
    started = time.monotonic()
    assert candidate.seat_id is not None
    try:
        async with factory() as session:
            bot = await session.get(Bot, bot_id, populate_existing=True)
            if (
                bot is None
                or not auto_switch.plannable(bot)
                or bot.relay_server_id != candidate.relay_id
            ):
                raise _Skip("员工已不在这台运行时上，或现在不能切换")
            relay = await session.get(RelayServer, candidate.relay_id)
            if relay is None or relay.runtime_node_id is None:
                raise _Skip("实例已不存在")
            if candidate.needs_probe:
                await _probe(session, relay, candidate.seat_id, cipher, now, active=False)

            async def call(operation: str, payload: dict[str, Any]) -> dict[str, Any]:
                return await call_agent(relay, cipher, operation, payload)

            previous = await seat_switch.activate(
                session,
                relay.runtime_node_id,
                relay,
                relay.model_provider,
                candidate.seat_id,
                call,
            )
            await record_audit(
                session,
                action="runtime.seat_activate",
                actor_id=None,
                actor_login=AUDIT_LOGIN,
                target_type="runtime_node",
                target_id=str(relay.runtime_node_id),
                diff={"seat": [previous, candidate.seat_id], "bot": [None, str(bot_id)]},
            )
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
            )
            await session.commit()
    except (_Skip, AgentError, ApiError, TimeoutError) as exc:
        await _attempt_failed(
            factory,
            bot_id=bot_id,
            trigger=trigger,
            origin=origin,
            candidate=candidate,
            plan=plan,
            error=str(exc) or type(exc).__name__,
            skipped=isinstance(exc, _Skip),
            started=started,
            now=now,
        )
        return False
    log.info("auto_switch_seat", bot_id=str(bot_id), seat=candidate.seat_id)
    return True


async def _try_relay(
    factory: async_sessionmaker[AsyncSession],
    cipher: Cipher | None,
    *,
    bot_id: uuid.UUID,
    trigger: str,
    origin: Origin,
    candidate: Candidate,
    plan: list[Candidate],
    hit: bool,
    now: datetime,
) -> Literal["queued", "in_flight", "failed"]:
    """排一个换到这个实例的后台切换作业（与管理台的切换同一个处理器，载荷 origin=auto）。

    锁住员工之后重新看一遍：还在原来的实例上、还能切换、创建人账号还在用；再按员工创建人的身份
    过切换的全部校验（无人值守：创建人按普通成员算）。已有切换在进行时不再排。`hit` 记进载荷：
    这次决定凭的是撞限本身（账号没被记成用完），作业开始时据此复查。作业的结论由处理器记进
    `auto_switch_events`。
    """
    started = time.monotonic()
    try:
        async with factory() as session:
            target = await session.get(RelayServer, candidate.relay_id)
            if target is None:
                raise _Skip("目标实例已不存在")
            if candidate.needs_probe:
                node = await session.get(RuntimeNode, target.runtime_node_id)
                seat = accounts.active_seat(node, target.model_provider)
                await _probe(session, target, seat, cipher, now, active=True)
            # 与管理台发起切换同一把锁、同一组判断：同一位员工同一时刻只有一个切换作业。
            bot = await session.get(Bot, bot_id, with_for_update=True, populate_existing=True)
            if bot is None:
                raise _Skip("员工已不存在")
            if await _switch_in_flight(session, bot):
                return "in_flight"
            if not auto_switch.plannable(bot) or bot.relay_server_id != origin.relay_id:
                raise _Skip("员工已不在原来的运行时上，或现在不能切换")
            creator = await session.get(User, bot.created_by)
            if creator is None or creator.status != "active":
                raise _Skip("员工的创建人账号已停用或不存在")
            member_ids = set(
                await session.scalars(select(BotMember.user_id).where(BotMember.bot_id == bot.id))
            )
            await validate_switch(
                session,
                bot=bot,
                target=target,
                model=None,
                actor=creator,
                member_ids=member_ids,
                unattended=True,
            )
            await tasks.enqueue(
                session,
                tasks.NewTask(
                    bot_id=bot.id,
                    kind="relay_switch",
                    # 切换要等员工手上这一轮结束，可能很久，不占快车道的槽位。
                    lane="normal",
                    priority=5,
                    user_id=creator.id,
                    payload={
                        "origin": "auto",
                        "user_id": str(creator.id),
                        "target_relay_server_id": str(target.id),
                        "workspace_mode": "copy",
                        "auto": {
                            "trigger": trigger,
                            "origin": {
                                "relay_id": str(origin.relay_id),
                                "seat_id": origin.seat_id,
                                "account": origin.account,
                            },
                            "hit": hit,
                            "candidate": candidate.as_json(),
                            "candidates": len(plan),
                            "at": now.isoformat(),
                        },
                    },
                ),
            )
            await session.commit()
    except (_Skip, SwitchError, AgentError, ApiError, TimeoutError) as exc:
        message = exc.message if isinstance(exc, SwitchError) else str(exc)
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
    log.info("auto_switch_relay_queued", bot_id=str(bot_id), target=str(candidate.relay_id))
    return "queued"


async def _wait(
    factory: async_sessionmaker[AsyncSession],
    *,
    bot_id: uuid.UUID,
    trigger: str,
    origin: Origin,
    room: Capacity,
    session_key: str | None,
    all_failed: bool,
    now: datetime,
) -> Act:
    """哪儿都没有余量（或候选全都失败）：算出最早什么时候恢复，记下这次等待。

    恢复时间取当前账号与各候选账号里最早的那个；都不知道就过一阵再试（从半小时起逐次加倍，
    最长 `WAIT_FALLBACK_MAX`）。同一个会话在同一次事件里只算第一次（`first`），之后的等待只
    更新那条记录。
    """
    async with factory() as session:
        previous = await session.scalar(
            select(AutoSwitchEvent)
            .where(
                AutoSwitchEvent.bot_id == bot_id,
                AutoSwitchEvent.resume_at.is_not(None),
                AutoSwitchEvent.detail["session_key"].astext == (session_key or ""),
            )
            .order_by(AutoSwitchEvent.id.desc())
            .limit(1)
            .with_for_update()
        )
        first = (
            previous is None
            or previous.resume_at is None
            or previous.resume_at + SAME_INCIDENT < now
        )
        waits = 0 if first or previous is None else int(previous.detail.get("waits") or 1)
        bot = await session.get(Bot, bot_id)
        untils = [room.until] if room.until is not None else []
        if bot is not None:
            untils += [
                c.until
                for c in await auto_switch.plan_switch(session, bot, now, exhausted=True)
                if c.capacity == "exhausted" and c.until is not None
            ]
        fallback = now + min(WAIT_FALLBACK * 2 ** min(waits, 8), WAIT_FALLBACK_MAX)
        resume_at = max(min(untils, default=fallback), now + timedelta(minutes=1))
        if previous is not None and not first:
            previous.resume_at = resume_at
            previous.detail = {**previous.detail, "waits": waits + 1}
        else:
            await auto_switch.record(
                session,
                bot_id=bot_id,
                trigger=trigger,
                mode="on",
                origin=origin,
                # 有候选但全都没换成：按失败记（告警也分开报）；本来就没有候选：等额度恢复。
                outcome="failed" if all_failed else "waiting",
                now=now,
                resume_at=resume_at,
                error="所有候选都没有换成" if all_failed else None,
                detail={"session_key": session_key or "", "waits": 1},
            )
        await session.commit()
    log.info("auto_switch_waiting", bot_id=str(bot_id), until=resume_at.isoformat(), first=first)
    return Act("wait", resume_at=resume_at, first=first)


async def ensure_capacity(
    factory: async_sessionmaker[AsyncSession],
    store: SettingsStore,
    cipher: Cipher | None,
    *,
    bot_id: uuid.UUID,
    trigger: str,
    now: datetime,
    session_key: str | None = None,
    switches: int = 0,
    hit: bool = False,
    hit_seat: str | None = None,
    hit_relay_id: uuid.UUID | None = None,
) -> Act:
    """这位员工当前席位的账号用完了就换运行时；返回这一轮该怎么办（见 `Act`）。

    `switches` 是这条消息已经引发过几次切换，到 `MAX_SWITCHES` 就只等不换。`hit=True` 表示这一轮
    刚撞了限，`hit_relay_id`、`hit_seat` 是跑它的实例和席位。撞限的就是当前席位时，即使账号没被
    记成用完（节点没报账号）也按用完处理——撞限本身就是依据。撞限不算依据的三种情况（这时
    只看账号是不是记成了用完）：

    - 员工已经不在撞限的那个实例上；
    - 撞限的是已经换走的旧席位；
    - 旧驱动不报席位（`hit_seat` 为空），而这台节点的席位刚被自动换过：说不清是哪个席位撞的，
      这条消息第一次撞限时先当作旧席位的，让它在新席位上再试一次。
    """
    if await auto_switch.mode(store) != "on":
        return Act("off")

    def spent(room: Capacity, origin: Origin, start_seat: str, doubtful: bool) -> bool:
        if room.state == "exhausted":
            return True
        if not hit or (hit_relay_id is not None and hit_relay_id != origin.relay_id):
            return False
        if hit_seat is not None:
            return hit_seat == origin.seat_id
        return origin.seat_id == start_seat and not doubtful

    async with factory() as session:
        bot = await session.get(Bot, bot_id)
        if bot is None or bot.relay_server_id is None or auto_switch.setting_of(bot) == "off":
            return Act("off")
        relay, origin, room = await _current(session, bot.relay_server_id, now)
        if relay is None or origin is None or relay.runtime_node_id is None:
            return Act("off")
        start_seat = origin.seat_id
        doubtful = (
            hit
            and hit_seat is None
            and switches == 0
            and await _seat_just_switched(session, relay.id, now)
        )
        if not spent(room, origin, start_seat, doubtful):
            return Act("healthy")
        if await _switch_in_flight(session, bot):
            return Act("relay")
        plan = await _fresh_plan(session, bot, now) if switches < MAX_SWITCHES else []
        node_id, provider, relay_id = relay.runtime_node_id, relay.model_provider, relay.id
    attempted = 0
    if any(c.kind == "seat" for c in plan):
        try:
            async with seat_switch.guard(
                factory,
                node_id,
                provider,
                wait_seconds=SEAT_WAIT_SECONDS,
                poll_seconds=SEAT_POLL_SECONDS,
            ):
                # 等锁的工夫别人可能已经换好了：重新看一眼，再按此刻的方案动手。
                async with factory() as session:
                    _, latest, room = await _current(session, relay_id, now)
                    if latest is None:
                        return Act("off")
                    if not spent(room, latest, start_seat, doubtful):
                        return Act("healthy")
                    origin = latest
                    bot = await session.get(Bot, bot_id)
                    plan = await _fresh_plan(session, bot, now) if bot is not None else []
                for candidate in [c for c in plan if c.kind == "seat"]:
                    attempted += 1
                    if await _try_seat(
                        factory,
                        cipher,
                        bot_id=bot_id,
                        trigger=trigger,
                        origin=origin,
                        candidate=candidate,
                        plan=plan,
                        now=now,
                    ):
                        return Act("seat")
        except seat_switch.SeatSwitchBusy:
            # 别人的换席位迟迟没做完：这一轮先放回去，稍后再看。
            return Act("relay")
    for candidate in [c for c in plan if c.kind == "relay"]:
        attempted += 1
        result = await _try_relay(
            factory,
            cipher,
            bot_id=bot_id,
            trigger=trigger,
            origin=origin,
            candidate=candidate,
            plan=plan,
            hit=room.state != "exhausted",
            now=now,
        )
        if result != "failed":
            return Act("relay", started=result == "queued")
    return await _wait(
        factory,
        bot_id=bot_id,
        trigger=trigger,
        origin=origin,
        room=room,
        session_key=session_key,
        all_failed=attempted > 0,
        now=now,
    )


# 进行中的调用：留着引用，超时或调用方被取消之后它还要在后台做完。
_RUNNING: set[asyncio.Future[Act]] = set()


def _done(task: asyncio.Future[Act]) -> None:
    _RUNNING.discard(task)
    if not task.cancelled():
        # 取走异常：没人等它的时候事件循环不必再报一次。
        task.exception()


def _late(task: asyncio.Future[Act]) -> None:
    if not task.cancelled() and task.exception() is not None:
        log.warning("auto_switch_late_failure", exc_info=task.exception())


async def ensure_within(
    seconds: float,
    factory: async_sessionmaker[AsyncSession],
    store: SettingsStore,
    cipher: Cipher | None,
    **kwargs: Any,
) -> Act:
    """`ensure_capacity` 给对话与定时任务用的入口：出错、或超过 `seconds` 秒还没有结论，都返回
    `Act("off")`，调用方照旧收尾（额度表与切换卡、或直接开这一轮），不会因为自动切换丢掉回复。

    超时不取消：换到一半的席位让它在后台做完并记下来（取消会留下节点换了、平台没记的状态）。
    """
    task = asyncio.ensure_future(ensure_capacity(factory, store, cipher, **kwargs))
    _RUNNING.add(task)
    task.add_done_callback(_done)
    try:
        return await asyncio.wait_for(asyncio.shield(task), timeout=seconds)
    except TimeoutError:
        task.add_done_callback(_late)
        log.warning("auto_switch_timed_out", bot_id=str(kwargs.get("bot_id")), seconds=seconds)
    except Exception:  # noqa: BLE001 自动切换出任何错都不能影响这一轮
        log.warning("auto_switch_failed", bot_id=str(kwargs.get("bot_id")), exc_info=True)
    return Act("off")
```

- [ ] **Step 5: 跑测试确认通过**

Run: `uv run pytest tests/integration/test_auto_switch_act.py tests/integration/test_auto_switch_plan.py tests/integration/test_auto_switch_events.py tests/integration/test_rate_limit_switch.py tests/api/test_bots_extra.py -q`
Expected: 全部 PASS（`validate_switch` 的新参数默认关着，卡片与管理台的切换不受影响）。

这些用例各自钉住的事，改实现时对照：`test_employees_on_one_exhausted_account_are_spread_over_the_candidates`（分散）；`test_manager_created_employee_does_not_spill_onto_restricted_runtimes`（无人值守的策略，排方案与动手前的校验两处）；`test_relay_candidate_is_rechecked_when_the_job_is_queued`（锁住员工后的复查）；`test_unattributed_limit_hit_right_after_a_seat_switch_gets_one_more_try`、`test_limit_hit_on_a_seat_that_was_already_switched_away_changes_nothing`、`test_limit_hit_on_a_runtime_the_employee_already_left_is_not_evidence`（防来回切换）；`test_account_is_usable_again_at_the_moment_it_recovers`（恢复时间的边界）；`test_ensure_within_never_raises_and_never_waits_past_its_budget`（出错与超时都退回「没开」，超时不取消）。

Run: `uv run ruff check coreman/core/bots/auto_switch_act.py coreman/core/bots/auto_switch.py coreman/core/bots/switch_relay.py tests/integration/test_auto_switch_act.py tests/integration/auto_switch_helpers.py && uv run ruff format --check coreman/core/bots/auto_switch_act.py coreman/core/bots/auto_switch.py coreman/core/bots/switch_relay.py tests/integration/test_auto_switch_act.py tests/integration/auto_switch_helpers.py && uv run mypy coreman`
Expected: 无报错。

- [ ] **Step 6: Commit**

```bash
git add coreman/core/bots/auto_switch_act.py coreman/core/bots/auto_switch.py coreman/core/bots/switch_relay.py tests/integration/auto_switch_helpers.py tests/integration/test_auto_switch_act.py
```

提交主题：`feat(runtime): ensure_capacity 在账号用完时换席位、排切换作业或算出等到何时`

---

### Task 4: 切换作业认得平台自己排的那一种

`ensure_capacity` 排的 `relay_switch` 作业（载荷 `origin="auto"`）由现有的处理器执行。让处理器对它：

- **动手前再复查一遍**（`auto_switch_act.recheck`）：作业可能排了很久、还要等员工手上这一轮结束。档位已经不是 `on`、员工不再允许换实例、员工已不在排作业时的那个实例上、当前席位的账号已经有余量（额度恢复了，或有人换过席位）、目标账号此刻已用完——任一成立就不换，记一条 `skipped` 和原因。当初凭的是撞限本身（载荷 `auto.hit`）而席位没变时，不要求账号被记成用完。
- 按无人值守的规则过校验（`switch_relay(automatic=True)` 把 `unattended=True` 传给 `validate_switch`），审计的操作人记成平台。
- 不往聊天里发回执（载荷里本来就没有 `chat_id`）；把结论记进 `auto_switch_events`。
- 换完之后员工用的**模型**变了的——换了底座，或同底座的目标不提供原来的模型、落到了默认模型——给每个会话记下「下一条回复末尾说一句换成了哪个模型」。按切换结果里的新旧模型判断，不看候选的 `lossy`。
- 记结论出错只记日志：已经做完的切换不能因此回滚。

收尸（worker 没了）时它和管理台发起的作业一样不算对话轮次。

**Files:**
- Modify: `coreman/core/bots/auto_switch_act.py`（文件里加 `Superseded`、`recheck`、`relay_done`）
- Modify: `coreman/core/bots/switch_relay.py`
- Modify: `coreman/runtime/worker/relay_switch.py`
- Modify: `coreman/runtime/scheduler/reaper.py`
- Test: `tests/integration/test_auto_switch_act.py`、`tests/integration/test_scheduler_reaper.py`

**Interfaces:**
- Consumes: 任务 3 排的作业载荷（`origin="auto"`、`auto={trigger, origin: {relay_id, seat_id, account}, hit, candidate, candidates, at}`）、`validate_switch(..., unattended=)`、`auto_switch_act._current`；任务 2 的 `Candidate.from_json`、`sessions.mark_switch_notice`；第 2a 期的 `auto_switch.record`、`mode`、`setting_of`；已有的 `SwitchResult.old_model`、`new_model`。
- Produces（`coreman/core/bots/auto_switch_act.py`）：
  - `class Superseded(SwitchError)`——不用换了（HTTP 码 409，`message` 是原因）。
  - `async def recheck(session, store: SettingsStore, bot: Bot, payload: dict[str, Any], now: datetime) -> None`——不该再换时抛 `Superseded`。
  - `async def relay_done(session, bot: Bot, payload: dict[str, Any], *, old_model: str | None, new_model: str | None, error: str | None, now: datetime, skipped: bool = False) -> None`（不提交；在保存点里做，出错只记日志）。记录的 `detail.model` 是 `[旧模型, 新模型]`。
- Produces: `switch_relay(..., automatic: bool = False)`——为真时按无人值守的规则校验，审计 `bot.switch_relay` 的操作人是 `actor_id=None`、`actor_login="auto-switch"`。

- [ ] **Step 1: 写失败的测试（作业的结论）**

`tests/integration/test_auto_switch_act.py`：import 区补几个名字；`prepare_switch` 的假实现改成记下每次收到的参数（夹具改名为 `prepared`）；加两个小助手 `run_switch`、`served_model`；新用例加在 `test_nowhere_to_go_waits_until_the_earliest_recovery` 之前。

种子员工的模型别的 Claude 实例并不提供，换过去会落到默认模型——这正是「同底座但模型变了」的情形（`test_same_backend_switch_that_changes_the_model_is_announced_too`）。要测「模型没变」时，先用 `served_model` 把员工的模型设成目录里 Claude 的默认模型。

```diff
 from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
 
 from coreman.core.bots import auto_switch, auto_switch_act, switch_relay
 from coreman.core.bots.auto_switch_act import Act, ensure_capacity
+from coreman.core.chat import sessions
 from coreman.core.crypto import Cipher
 from coreman.core.db.models import (
     AuditLog,
     AutoSwitchEvent,
     Bot,
+    ChatSession,
+    OutboxItem,
     RuntimeNode,
     Task,
     Team,
     User,
...
 from coreman.core.db.session import make_session_factory
 from coreman.core.relay import accounts, seat_probe, seat_switch
 from coreman.core.relay.agent_client import AgentError
 from coreman.core.settings_store import SettingsStore
+from coreman.runtime.worker.relay_switch import RelaySwitchHandler
 from tests.integration.auto_switch_helpers import (
     SeatAgent,
     account_quota,
     backend,
...
     other_relay,
     seat,
     set_mode,
 )
-from tests.integration.worker_helpers import MASTER, seed_bot
+from tests.integration.worker_helpers import MASTER, build_ctx, seed_bot
 
 S1, S2 = "aaaaaaaaaaaa", "bbbbbbbbbbbb"
 SOON = timedelta(hours=2)
 
 
 @pytest.fixture(autouse=True)
-def _skip_memory_transfer(monkeypatch: pytest.MonkeyPatch) -> None:
-    """这里只看切换的决定与记录；搬文件、搬记忆另有用例覆盖，不连节点。"""
+def prepared(monkeypatch: pytest.MonkeyPatch) -> list[dict]:
+    """这里只看切换的决定与记录；搬文件、搬记忆另有用例覆盖，不连节点。返回每次「准备目标目录」
+    收到的参数。"""
+    calls: list[dict] = []
 
-    async def not_configured(*_args: object, **_kwargs: object) -> tuple[str, bool, set]:
+    async def not_configured(*_args: object, **kwargs: object) -> tuple[str, bool, set]:
+        calls.append(kwargs)
         return "not_configured", False, set()
 
     monkeypatch.setattr(switch_relay, "prepare_switch", not_configured)
+    return calls
 
 
 async def scene(  # type: ignore[no-untyped-def]
     session: AsyncSession, monkeypatch: pytest.MonkeyPatch, *seats: dict, mode: str = "on"
...
     rows = await session.execute(select(Task).where(Task.kind == "relay_switch").order_by(Task.id))
     return list(rows.scalars())
 
 
+async def run_switch(db_engine: AsyncEngine, session: AsyncSession) -> Task:
+    """认领并执行排着的那个切换作业，返回执行后的任务。"""
+    (task,) = await switch_tasks(session)
+    task.status = "claimed"
+    await session.commit()
+    await RelaySwitchHandler().run(build_ctx(db_engine, task))
+    done = await session.get(Task, task.id, populate_existing=True)
+    assert done is not None
+    return done
+
+
+async def served_model(session: AsyncSession) -> str:
+    """目录里 Claude 的默认模型：别的 Claude 实例也提供它，换过去模型不变。"""
+    from coreman.core.relay.models import default_model, load_catalog
+
+    model = default_model("claude", await load_catalog(session))
+    assert model is not None
+    return model
+
+
 @pytest.mark.parametrize("mode", ["off", "observe"])
 async def test_nothing_happens_unless_the_platform_mode_is_on(
     db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, mode: str
 ) -> None:
...
     assert len(await switch_tasks(db_session)) == 1
     assert agent.operations() == ["seat-activate"]
 
 
+async def test_automatic_relay_switch_runs_as_the_creator_without_a_receipt(
+    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
+) -> None:
+    bot, relay, _, _ = await scene(db_session, monkeypatch)
+    spare = await other_relay(db_session, "node-2")
+    bot.model = await served_model(db_session)
+    await db_session.commit()
+    await sessions.get_or_create(
+        db_session,
+        bot_id=bot.id,
+        session_key="zs",
+        backend="claude",
+        ttl_hours=72,
+        speaker_user_id=None,
+    )
+    await db_session.commit()
+    assert await act(db_engine, bot, trigger="limit_hit") == Act("relay", started=True)
+    done = await run_switch(db_engine, db_session)
+    await db_session.refresh(bot)
+    assert bot.relay_server_id == spare.id
+    # 模型没变：不发回执，也不提醒换过模型。
+    assert (await db_session.execute(select(OutboxItem))).scalars().all() == []
+    row = await db_session.get(ChatSession, (bot.id, "zs"), populate_existing=True)
+    assert row is not None and row.switch_notice is None
+    (event,) = await events(db_session)
+    assert (event.trigger, event.outcome, event.kind, event.tier, event.lossy) == (
+        "limit_hit",
+        "switched",
+        "relay",
+        3,
+        False,
+    )
+    assert (event.from_relay_id, event.target_relay_id) == (relay.id, spare.id)
+    assert event.duration_ms is not None and event.duration_ms >= 0
+    audit = (
+        await db_session.execute(select(AuditLog).where(AuditLog.action == "bot.switch_relay"))
+    ).scalar_one()
+    assert (audit.actor_id, audit.actor_login) == (None, "auto-switch")
+    assert done.status == "succeeded"
+
+
+async def test_same_backend_switch_that_changes_the_model_is_announced_too(
+    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
+) -> None:
+    bot, _, _, _ = await scene(db_session, monkeypatch)
+    spare = await other_relay(db_session, "node-2")
+    await sessions.get_or_create(
+        db_session,
+        bot_id=bot.id,
+        session_key="zs",
+        backend="claude",
+        ttl_hours=72,
+        speaker_user_id=None,
+    )
+    await db_session.commit()
+    # 员工用的模型目标实例不提供：换过去落到这种 AI 的默认模型，底座没变。
+    before, default = bot.model, await served_model(db_session)
+    assert before != default
+    assert await act(db_engine, bot) == Act("relay", started=True)
+    await run_switch(db_engine, db_session)
+    await db_session.refresh(bot)
+    assert (bot.relay_server_id, bot.model) == (spare.id, default)
+    (event,) = await events(db_session)
+    assert (event.outcome, event.lossy) == ("switched", False)
+    assert event.detail["model"] == [before, default]
+    row = await db_session.get(ChatSession, (bot.id, "zs"), populate_existing=True)
+    assert row is not None and row.switch_notice == default
+
+
+async def test_cross_backend_switch_marks_every_session_for_one_notice(
+    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
+) -> None:
+    bot, _, node, _ = await scene(db_session, monkeypatch)
+    codex = await other_relay(db_session, "node-1", "codex", node=node)
+    await sessions.get_or_create(
+        db_session,
+        bot_id=bot.id,
+        session_key="zs",
+        backend="claude",
+        ttl_hours=72,
+        speaker_user_id=None,
+    )
+    await db_session.commit()
+    assert await act(db_engine, bot) == Act("relay", started=True)
+    await run_switch(db_engine, db_session)
+    await db_session.refresh(bot)
+    assert bot.relay_server_id == codex.id and bot.model.startswith("codex/")
+    (event,) = await events(db_session)
+    assert (event.outcome, event.tier, event.lossy) == ("switched", 4, True)
+    row = await db_session.get(ChatSession, (bot.id, "zs"), populate_existing=True)
+    assert row is not None and row.switch_notice == bot.model
+    assert (await db_session.execute(select(OutboxItem))).scalars().all() == []
+    # 取走一次就清空。
+    taken = await sessions.take_switch_notice(db_session, bot_id=bot.id, session_key="zs")
+    assert taken == bot.model
+    assert await sessions.take_switch_notice(db_session, bot_id=bot.id, session_key="zs") is None
+
+
+async def test_relay_switch_refused_by_the_rules_is_recorded_and_not_retried(
+    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
+) -> None:
+    bot, relay, _, _ = await scene(db_session, monkeypatch)
+    spare = await other_relay(db_session, "node-2")
+    await db_session.commit()
+    assert await act(db_engine, bot) == Act("relay", started=True)
+    (task,) = await switch_tasks(db_session)
+    # 作业开始前目标被停用了。
+    spare.is_active = False
+    task.status = "claimed"
+    await db_session.commit()
+    await RelaySwitchHandler().run(build_ctx(db_engine, task))
+    await db_session.refresh(bot)
+    assert bot.relay_server_id == relay.id
+    (event,) = await events(db_session)
+    assert (event.outcome, event.kind, event.target_relay_id) == ("failed", "relay", spare.id)
+    assert event.error == "目标运行时未注册或不可用"
+    assert (await db_session.execute(select(OutboxItem))).scalars().all() == []
+    # 目标恢复了也先不再试它（半小时内）：没有别的候选，只能等。
+    spare.is_active = True
+    await db_session.commit()
+    result = await act(db_engine, bot)
+    assert result.kind == "wait" and len(await switch_tasks(db_session)) == 1
+
+
+STALE = {
+    "recovered": "当前账号已有余量，不用换了",
+    "mode": "自动换运行时已关闭",
+    "opted_out": "自动换运行时已关闭",
+    "moved": "员工已不在原来的运行时上",
+    "target_full": "目标账号的额度已用完",
+}
+
+
+@pytest.mark.parametrize("change", list(STALE))
+async def test_queued_switch_is_dropped_when_things_changed_before_it_ran(
+    db_engine: AsyncEngine,
+    db_session: AsyncSession,
+    monkeypatch: pytest.MonkeyPatch,
+    prepared: list[dict],
+    change: str,
+) -> None:
+    from decimal import Decimal
+
+    from coreman.core.db.models import Setting
+
+    bot, relay, _, _ = await scene(db_session, monkeypatch)
+    spare = await other_relay(db_session, "node-2")
+    elsewhere = await other_relay(db_session, "node-3", used=(90, 90))
+    await db_session.commit()
+    assert await act(db_engine, bot) == Act("relay", started=True)
+    (task,) = await switch_tasks(db_session)
+    assert task.payload["target_relay_server_id"] == str(spare.id)
+    # 作业排队、等上一轮结束的工夫，情况变了。
+    if change == "recovered":
+        row = await db_session.get(accounts.RuntimeAccount, ("claude", "a@example.com"))
+        assert row is not None
+        row.exhausted_until = None
+    elif change == "mode":
+        setting = await db_session.get(Setting, "auto_switch_mode")
+        assert setting is not None
+        setting.value = "observe"
+    elif change == "opted_out":
+        bot.auto_switch = "seat_only"
+    elif change == "moved":
+        bot.relay_server_id = elsewhere.id
+    else:
+        spare.rate_limit_5h_used_pct = Decimal("100")
+    await db_session.commit()
+    done = await run_switch(db_engine, db_session)
+    # 不换了：绑定不动，没有进入迁移，记一条跳过和原因；作业本身正常结束。
+    assert done.status == "succeeded" and done.result["ok"] is False
+    assert prepared == []
+    await db_session.refresh(bot)
+    assert bot.relay_server_id == (elsewhere.id if change == "moved" else relay.id)
+    assert bot.workspace_state == "ready"
+    (event,) = await events(db_session)
+    assert (event.outcome, event.kind, event.target_relay_id) == ("skipped", "relay", spare.id)
+    assert event.error == STALE[change]
+    assert (await db_session.execute(select(OutboxItem))).scalars().all() == []
+
+
+async def test_switch_decided_on_a_limit_hit_alone_goes_ahead_while_the_seat_is_the_same(
+    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
+) -> None:
+    bot, _, node, _ = await scene(db_session, monkeypatch)
+    spare = await other_relay(db_session, "node-2")
+    # 账号没被记成用完（节点没报账号时就是这样）：这次决定凭的是撞限本身。
+    row = await db_session.get(accounts.RuntimeAccount, ("claude", "a@example.com"))
+    assert row is not None
+    row.exhausted_until = None
+    await db_session.commit()
+    hit = {"trigger": "limit_hit", "hit": True, "hit_seat": "default"}
+    assert await act(db_engine, bot, **hit) == Act("relay", started=True)
+    (task,) = await switch_tasks(db_session)
+    assert task.payload["auto"]["hit"] is True
+    # 席位没变：作业开始时照常换。
+    await run_switch(db_engine, db_session)
+    await db_session.refresh(bot)
+    assert bot.relay_server_id == spare.id
+    (event,) = await events(db_session)
+    assert event.outcome == "switched"
+
+
+async def test_switch_decided_on_a_limit_hit_is_dropped_after_someone_changed_the_seat(
+    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
+) -> None:
+    bot, relay, node, _ = await scene(db_session, monkeypatch)
+    await other_relay(db_session, "node-2")
+    row = await db_session.get(accounts.RuntimeAccount, ("claude", "a@example.com"))
+    assert row is not None
+    row.exhausted_until = None
+    await db_session.commit()
+    hit = {"trigger": "limit_hit", "hit": True, "hit_seat": "default"}
+    assert await act(db_engine, bot, **hit) == Act("relay", started=True)
+    # 作业开始前管理员给这台节点加了一个席位并换了过去：新账号有余量，不用再换实例。
+    await bring_online(
+        db_session,
+        node,
+        {
+            "claude": backend(
+                seat("default", "a@example.com"), seat(S1, "b@example.com", active=True)
+            )
+        },
+    )
+    await account_quota(db_session, "claude", "b@example.com")
+    await db_session.commit()
+    await run_switch(db_engine, db_session)
+    await db_session.refresh(bot)
+    assert bot.relay_server_id == relay.id
+    (event,) = await events(db_session)
+    assert (event.outcome, event.error) == ("skipped", "当前账号已有余量，不用换了")
+
+
+async def test_automatic_switch_probes_the_directory_even_when_nodes_are_known_to_share_it(
+    db_engine: AsyncEngine,
+    db_session: AsyncSession,
+    monkeypatch: pytest.MonkeyPatch,
+    prepared: list[dict],
+) -> None:
+    from coreman.core.relay import node_links
+
+    bot, _, node, _ = await scene(db_session, monkeypatch)
+    spare = await other_relay(db_session, "node-2")
+    # 以前某次换运行时探测过：两台节点是共享盘上的同一份目录（按节点对记，可能来自别的员工）。
+    await node_links.record(db_session, node.id, spare.runtime_node_id, True, datetime.now(UTC))
+    await db_session.commit()
+    assert await act(db_engine, bot) == Act("relay", started=True)
+    (task,) = await switch_tasks(db_session)
+    assert task.payload["auto"]["candidate"]["tier"] == 2
+    await run_switch(db_engine, db_session)
+    # 「共享」只用来排先后：换的时候照样走完整的准备流程，由它现场探测、需要时复制。
+    (call,) = prepared
+    assert call["mode"] == "copy"
+
+
+async def test_failing_to_record_the_result_does_not_undo_the_switch(
+    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
+) -> None:
+    bot, _, _, _ = await scene(db_session, monkeypatch)
+    spare = await other_relay(db_session, "node-2")
+    await db_session.commit()
+    assert await act(db_engine, bot) == Act("relay", started=True)
+
+    async def boom(*_args: object, **_kwargs: object) -> None:
+        raise RuntimeError("boom")
+
+    monkeypatch.setattr(auto_switch, "record", boom)
+    done = await run_switch(db_engine, db_session)
+    assert done.status == "succeeded" and done.result["ok"] is True
+    await db_session.refresh(bot)
+    assert bot.relay_server_id == spare.id and bot.workspace_state == "ready"
+    assert await events(db_session) == []
+
+
 async def test_nowhere_to_go_waits_until_the_earliest_recovery(
     db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
 ) -> None:
     bot, _, _, agent = await scene(db_session, monkeypatch, seat(S1, "b@example.com"))
```

- [ ] **Step 2: 写失败的测试（收尸）**

`tests/integration/test_scheduler_reaper.py`，加在 `test_reaper_cleans_only_the_submitted_state_of_the_lost_task` 之前：

```python
async def test_lost_automatic_switch_job_releases_the_fence_without_telling_anyone(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot = await _bot(db_session)
    inst = await instances.register(
        db_session, instance_id="w1", service="worker", version="dev", capacity=1
    )
    # 平台自己排的切换作业：没有会话，也没有人在等它的回执。
    t = await tasks.enqueue(
        db_session,
        NewTask(bot_id=bot.id, kind="relay_switch", payload={"origin": "auto", "auto": {}}),
    )
    assert t
    await db_session.commit()
    assert await tasks.claim(db_session, lane="normal", instance_id=inst.id)
    bot.workspace_state = "migrating"
    row = await tasks.get(db_session, t.id)
    assert row
    now = datetime.now(UTC)
    row.heartbeat_at = now - timedelta(seconds=61)
    await db_session.commit()
    assert (
        await reaper.reap_lost_tasks(
            db_session, now, chat_logs_factory=make_session_factory(db_engine)
        )
        == 1
    )
    await db_session.commit()
    row = await tasks.get(db_session, t.id)
    assert row and row.status == "failed" and row.error_code == "worker_lost"
    # 绑定没变，解除迁移隔离；不补对话记录，也不往任何会话里发「进程没了」。
    await db_session.refresh(bot)
    assert bot.workspace_state == "ready"
    assert (await db_session.execute(select(ChatLog))).scalars().all() == []
    assert (await db_session.execute(select(OutboxItem))).scalars().all() == []
```

- [ ] **Step 3: 跑测试确认失败**

Run: `uv run pytest tests/integration/test_auto_switch_act.py tests/integration/test_scheduler_reaper.py::test_lost_automatic_switch_job_releases_the_fence_without_telling_anyone -q`
Expected: 十二条 FAIL——四条作业结论的用例（`runs_as_the_creator_without_a_receipt`、`same_backend_switch_that_changes_the_model`、`cross_backend_switch_marks_every_session`、`refused_by_the_rules`）和 `test_switch_decided_on_a_limit_hit_alone_goes_ahead_while_the_seat_is_the_same` 里没有 `auto_switch_events` 记录（`ValueError: not enough values to unpack`）；`test_queued_switch_is_dropped_when_things_changed_before_it_ran` 的五种情况和 `test_switch_decided_on_a_limit_hit_is_dropped_after_someone_changed_the_seat` 里作业照样换了过去；收尸那条多出一条对话记录。`test_automatic_switch_probes_the_directory_even_when_nodes_are_known_to_share_it` 和 `test_failing_to_record_the_result_does_not_undo_the_switch` 此时就是 PASS：前者钉的是「不凭记录省掉目录探测」，后者在实现之后才有意义（记结论出错时切换不能回滚），实现之后都必须保持通过。

- [ ] **Step 4: 作业的复查与结论**

`coreman/core/bots/auto_switch_act.py`：import 加一行，`Superseded`、`recheck`、`relay_done` 加在 `_try_relay` 之后、`_wait` 之前。

```diff
 from coreman.core.bots import auto_switch
 from coreman.core.bots.auto_switch import Candidate, Origin
 from coreman.core.bots.switch_relay import SwitchError, validate_switch
 from coreman.core.bus import tasks
+from coreman.core.chat import sessions
 from coreman.core.crypto import Cipher
 from coreman.core.db.models import (
     AutoSwitchEvent,
     Bot,
...
     log.info("auto_switch_relay_queued", bot_id=str(bot_id), target=str(candidate.relay_id))
     return "queued"
 
 
+class Superseded(SwitchError):
+    """自动排的切换作业开始执行时情况已经变了，不用换了：记成跳过，不算失败。"""
+
+    def __init__(self, reason: str) -> None:
+        super().__init__(409, reason)
+
+
+async def recheck(
+    session: AsyncSession,
+    store: SettingsStore,
+    bot: Bot,
+    payload: dict[str, Any],
+    now: datetime,
+) -> None:
+    """自动排的切换作业开始执行时再看一眼：排队和等上一个作业的工夫情况可能变了。不该再换时抛
+    `Superseded`（原因给人看）。目标的可见性、团队、登录状态、助理池由 `switch_relay` 带锁再判。
+
+    - 全平台档位已经不是 on，或这位员工不再允许换实例；
+    - 员工已经不在排作业时的那个实例上（有人手动换过）；
+    - 当前席位的账号已经有余量（额度恢复了，或席位被换过）——除非当初凭的是撞限本身、
+      席位也没变；
+    - 目标实例当前席位的账号此刻已经用完。
+    """
+    info: dict[str, Any] = payload.get("auto") or {}
+    source: dict[str, Any] = info.get("origin") or {}
+    if await auto_switch.mode(store) != "on" or auto_switch.setting_of(bot) != "on":
+        raise Superseded("自动换运行时已关闭")
+    if bot.relay_server_id is None or str(bot.relay_server_id) != str(source.get("relay_id")):
+        raise Superseded("员工已不在原来的运行时上")
+    _, current, room = await _current(session, bot.relay_server_id, now)
+    if current is None:
+        raise Superseded("员工已不在原来的运行时上")
+    if room.state != "exhausted" and not (
+        info.get("hit") and current.seat_id == source.get("seat_id")
+    ):
+        raise Superseded("当前账号已有余量，不用换了")
+    try:
+        target_id = uuid.UUID(str(payload.get("target_relay_server_id")))
+    except ValueError:
+        return
+    target, _, there = await _current(session, target_id, now)
+    if target is not None and there.state == "exhausted":
+        raise Superseded("目标账号的额度已用完")
+
+
+async def relay_done(
+    session: AsyncSession,
+    bot: Bot,
+    payload: dict[str, Any],
+    *,
+    old_model: str | None,
+    new_model: str | None,
+    error: str | None,
+    now: datetime,
+    skipped: bool = False,
+) -> None:
+    """自动排的切换作业有了结论：记一条 `switched`、`failed` 或 `skipped`。换完之后员工用的模型
+    变了（换了底座，或目标实例不提供原来的模型）的，给它的每个会话记下「下一条回复末尾说一句
+    换成了哪个模型」。提交由调用方（切换作业的处理器）做；这里出错只记日志，不影响切换本身。"""
+    info: dict[str, Any] = payload.get("auto") or {}
+    try:
+        candidate = Candidate.from_json(info["candidate"])
+        source = info["origin"]
+        origin = Origin(uuid.UUID(str(source["relay_id"])), source["seat_id"], source["account"])
+        queued_at = datetime.fromisoformat(info["at"])
+    except (KeyError, TypeError, ValueError):
+        log.warning("auto_switch_payload_unreadable", bot_id=str(bot.id))
+        return
+    outcome = "switched" if error is None else ("skipped" if skipped else "failed")
+    try:
+        async with session.begin_nested():
+            await auto_switch.record(
+                session,
+                bot_id=bot.id,
+                trigger=str(info.get("trigger") or "limit_hit"),
+                mode="on",
+                origin=origin,
+                outcome=outcome,
+                now=now,
+                chosen=candidate,
+                duration_ms=int((now - queued_at).total_seconds() * 1000),
+                error=error,
+                detail={
+                    "candidates_at_decision": info.get("candidates"),
+                    "model": [old_model, new_model],
+                },
+            )
+            if error is None and new_model and new_model != old_model:
+                await sessions.mark_switch_notice(session, bot.id, new_model)
+    except Exception:  # noqa: BLE001 记录出错不能让已经做完的切换回滚
+        log.warning("auto_switch_result_not_recorded", bot_id=str(bot.id), exc_info=True)
+
+
 async def _wait(
     factory: async_sessionmaker[AsyncSession],
     *,
     bot_id: uuid.UUID,
```

- [ ] **Step 5: 无人值守的校验与审计的操作人**

`coreman/core/bots/switch_relay.py` 的 `switch_relay`：

```diff
     target_directory: str | None = None,
     allow_stored_memory: bool = False,
     drain: bool = False,
     cancelled: asyncio.Event | None = None,
+    automatic: bool = False,
 ) -> SwitchResult:
     """把机器人换到 `target` 上（可同时指定模型），成功返回换前换后的快照。
 
     `drain=True` 用于后台切换作业：不要求员工空闲，隔离后等已在跑的这一轮结束再迁移。
+    `automatic=True` 是额度用完时平台自己换的：校验按无人值守的规则过（`actor` 是员工创建人，
+    见 `validate_switch` 的 `unattended`），审计里的操作人记成平台（auto-switch），不记到创建人
+    头上。
     """
     new_model = await validate_switch(
         session,
         bot=bot,
...
         actor=actor,
         member_ids=member_ids,
         workspace_mode=workspace_mode,
         target_directory=target_directory,
+        unattended=automatic,
     )
     if target is None:  # validate_switch 已拒绝，这里只为收窄类型
         raise SwitchError(422, "目标运行时未注册或不可用")
     same_relay = target.id == bot.relay_server_id
...
         await reinstall_after_switch(session, cipher, bot=bot, rows=moved_skills, actor=actor)
     await record_audit(
         session,
         action="bot.switch_relay",
-        actor_id=actor.id,
-        actor_login=actor.login_name,
+        actor_id=None if automatic else actor.id,
+        actor_login="auto-switch" if automatic else actor.login_name,
         target_type="bot",
         target_id=str(bot.id),
         # effort_level 一起进去：自动降档也是这次操作改的，diff_dict 只列变化的键。
         diff=diff_dict(
```

- [ ] **Step 6: 处理器**

`coreman/runtime/worker/relay_switch.py`（`Superseded` 是 `SwitchError` 的子类：复查不过时走的就是已有的「被规则挡下」那条路，任务照旧以 succeeded 结束、绑定不变）：

```diff
 """relay_switch 任务处理器：切换运行时的后台作业。
 
-两个来源：限流切换卡片（card_actions._ratelimit 只负责在 5 秒内把卡收掉，结论回到聊天），以及
-管理台的切换（载荷 origin=admin，管理台轮询任务状态，结论记在任务 result 里）。两者都不要求
+三个来源：限流切换卡片（card_actions._ratelimit 只负责在 5 秒内把卡收掉，结论回到聊天）、
+管理台的切换（载荷 origin=admin，管理台轮询任务状态，结论记在任务 result 里），以及额度用完时
+平台自己排的切换（载荷 origin=auto，不往聊天里发回执，结论记进自动切换记录）。都不要求
 员工空闲：先隔离，等手上这一轮结束再迁移。作业中途没了由 reaper 解除隔离（绑定不变）。
 
 任务终态一律 succeeded：切换被规则挡下（权限没了、目标实例被下线）是业务结论，不是可重试
 的故障——重试一百次结论也一样，只会把同一句失败回执刷进聊天。结论以回执的形式告诉用户。
...
 
 from __future__ import annotations
 
 import uuid
+from datetime import UTC, datetime
 from typing import Any
 
 from sqlalchemy import select
 from sqlalchemy.ext.asyncio import AsyncSession
 
+from coreman.core.bots import auto_switch_act
 from coreman.core.bots.switch_relay import SwitchError, switch_relay
 from coreman.core.bots.workspace_transfer import release_fence
 from coreman.core.bus import outbox, tasks
 from coreman.core.chat import interactions
...
                 .scalars()
                 .all()
             )
             admin = p.get("origin") == "admin"
+            auto = p.get("origin") == "auto"
             outcome: dict[str, Any]
             try:
                 if user is None:
                     # 认不出人就当没权限：切换是写操作，宁可让用户去管理台。
                     raise SwitchError(403, msg("relay_switch_forbidden", ctx.locale))
+                if auto:
+                    # 平台自己排的：排队这段时间情况可能变了，动手前再看一眼还用不用换。
+                    await auto_switch_act.recheck(
+                        session, ctx.settings_store, bot, p, datetime.now(UTC)
+                    )
                 # 不要求员工空闲：隔离后等已在跑的这一轮结束（用户定：默认等它跑完）。
                 result = await switch_relay(
                     session,
                     bot=bot,
...
                     target_directory=p.get("target_directory") if admin else None,
                     allow_stored_memory=bool(p.get("allow_stored_memory")) and admin,
                     drain=True,
                     cancelled=ctx.cancel_event,
+                    automatic=auto,
                 )
             except SwitchError as exc:
                 outcome = {
                     "ok": False,
...
                     target=target_name,
                     detail=detail,
                 )
                 ctx.log.info("relay_switch_failed", status=exc.status)
-            except Exception:
+                if auto:
+                    await auto_switch_act.relay_done(
+                        session,
+                        bot,
+                        p,
+                        old_model=bot.model,
+                        new_model=None,
+                        error=exc.message,
+                        now=datetime.now(UTC),
+                        skipped=isinstance(exc, auto_switch_act.Superseded),
+                    )
+            except Exception as exc:
                 # 中途未预期的异常：绑定没改，解除迁移隔离，员工继续在原运行时上工作。
                 await session.rollback()
                 await release_fence(session, bot.id, "切换中断，原绑定已保留，请重试")
+                if auto:
+                    await auto_switch_act.relay_done(
+                        session,
+                        bot,
+                        p,
+                        old_model=None,
+                        new_model=None,
+                        error=f"切换中断：{type(exc).__name__}",
+                        now=datetime.now(UTC),
+                    )
                 await session.commit()
                 raise
             else:
                 outcome = {
...
                 )
                 ctx.log.info(
                     "relay_switch_done", new_relay=str(result.new_relay_id), model=result.new_model
                 )
+                if auto:
+                    # 不发回执：模型没变时使用者无感；模型变了的，各会话下一条回复末尾说一句。
+                    await auto_switch_act.relay_done(
+                        session,
+                        bot,
+                        p,
+                        old_model=result.old_model,
+                        new_model=result.new_model,
+                        error=None,
+                        now=datetime.now(UTC),
+                    )
             if chat_id:
                 await outbox.add(
                     session,
                     bot_id=bot.id,
```

- [ ] **Step 7: 收尸**

`coreman/runtime/scheduler/reaper.py` 的 `reap_lost_tasks`：

```diff
             "cron_run",
             "escalation_media",
             "skill_install",
             "systems_batch_run",
-        } and not (task.kind == "relay_switch" and (task.payload or {}).get("origin") == "admin")
+        } and not (
+            task.kind == "relay_switch"
+            # 平台自己排的切换同样不是对话轮次：不补对话记录，也不往聊天里发「进程没了」。
+            and (task.payload or {}).get("origin") in ("admin", "auto")
+        )
         entry = _lost_entry(task, stream, bot, now) if turn else None
         task_id = task.id
         await tasks.finish(
             session,
```

- [ ] **Step 8: 跑测试确认通过**

Run: `uv run pytest tests/integration/test_auto_switch_act.py tests/integration/test_scheduler_reaper.py tests/integration/test_rate_limit_switch.py tests/api/test_bots_extra.py -q`
Expected: 全部 PASS（卡片和管理台发起的切换不受影响）。

Run: `uv run ruff check coreman/core/bots/auto_switch_act.py coreman/core/bots/switch_relay.py coreman/runtime/worker/relay_switch.py coreman/runtime/scheduler/reaper.py tests/integration/test_auto_switch_act.py tests/integration/test_scheduler_reaper.py && uv run ruff format --check coreman/core/bots/auto_switch_act.py coreman/core/bots/switch_relay.py coreman/runtime/worker/relay_switch.py coreman/runtime/scheduler/reaper.py tests/integration/test_auto_switch_act.py tests/integration/test_scheduler_reaper.py && uv run mypy coreman`
Expected: 无报错。

- [ ] **Step 9: Commit**

```bash
git add coreman/core/bots/auto_switch_act.py coreman/core/bots/switch_relay.py coreman/runtime/worker/relay_switch.py coreman/runtime/scheduler/reaper.py tests/integration/test_auto_switch_act.py tests/integration/test_scheduler_reaper.py
```

提交主题：`feat(worker): 平台自己排的切换作业动手前复查，不发回执，结论记进自动切换记录`

---

### Task 5: 开轮前：账号已知用完就先换再开这一轮

任务被认领、准备开轮时，如果员工当前席位的账号已知用完，不在它上面开这一轮：换席位当场完成，这一轮照常开，使用者看不到失败；要换实例时把这一轮放回队列等换好；哪儿都没余量时放回队列等到预计恢复的时间，并告诉会话一次。这条路覆盖一台节点撞限之后的其余员工和其余会话。

`ChatTaskHandler` 的所有子类（不出声的平台轮次、提交轮、续接轮）都走 `_prepare`，所以都会在开轮前换或等；只有普通的一条消息会收到「都没余量」的提示。业务系统发起的任务（载荷带 `api_client`）不在这里处理。

全平台档位不是 `on` 时，这个检查只多读一次带缓存的设置项就返回，不查库。

这个检查排在这一轮开始之前，所以它不能让这条消息没了下文：

- 调的是 `ensure_within`（上限 `TURN_BUDGET_SECONDS`）：自动切换出错或太慢都当作「没开」，照旧开这一轮。
- 要放回队列时，放回去这一步（`tasks.defer` 与载荷更新在同一个事务里）出了错：任务还在手上，照旧开这一轮。
- 放回去之后才出的错（「都没余量」的说明没发出去等）只记日志：任务已经不归这一轮了，不能再在这一轮里跑一遍。

**Files:**
- Modify: `coreman/core/i18n/messages.py`（`zh`、`ja` 两张表）
- Create: `coreman/runtime/worker/chat/capacity.py`
- Modify: `coreman/runtime/worker/chat/handler.py`
- Test: `tests/integration/test_auto_switch_turns.py`（新）

**Interfaces:**
- Consumes: 任务 3 的 `auto_switch_act.ensure_within`、`Act`、`TURN_BUDGET_SECONDS`、`RELAY_WAIT_SECONDS`、`WAIT_MAX`；任务 3 的测试公共件 `set_mode`、`SeatAgent`；任务 4 的处理器（用例里跑一次自动排的切换作业）；已有的 `tasks.defer(session, task_id, *, seconds) -> bool`、`queued_batch.is_plain(task) -> bool`、`rate_limit.countdown(resets_at, now, locale) -> str`、`liveness.clock(at, now) -> str`。
- Produces（`coreman/runtime/worker/chat/capacity.py`）：常量 `CONTINUE_KEY = "continue_after_limit"`、`SWITCHES_KEY = "auto_switches"`、`WAIT_SINCE_KEY = "quota_wait_since"`、`CONTINUE_NOTE`、`WAIT_EXPIRED_CODE = "quota_wait_expired"`、`IMMEDIATE_ORIGINS = ("observe", "dispatch")`；`waiting_text(ctx, platform: str, act: Act, now: datetime) -> str`；`class CapacityStage(ChatStageBase)`，方法 `_capacity_before_turn(ctx, intake) -> bool`（返回 True 表示这一轮先不开、任务已处置）、`_defer_for_capacity`、`_say_waiting`、`_wait_expired`。
- Produces: 六个对话文案键（见 Global Constraints）。

- [ ] **Step 1: 写失败的测试**

新建 `tests/integration/test_auto_switch_turns.py`：

```python
"""自动切换在对话里的两个触发点：开轮前先换，轮中撞限后换完自动续上。"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bots import auto_switch_act, switch_relay
from coreman.core.bus import tasks
from coreman.core.db.models import (
    AutoSwitchEvent,
    OutboxItem,
    RuntimeAccount,
    RuntimeNode,
    Task,
)
from coreman.core.i18n.messages import msg
from coreman.core.relay import accounts, seat_probe
from coreman.runtime.worker.relay_switch import RelaySwitchHandler
from tests.fakes.fake_relay import FakeRelay
from tests.integration.auto_switch_helpers import (
    SeatAgent,
    account_quota,
    backend,
    bring_online,
    other_relay,
    seat,
    set_mode,
)
from tests.integration.test_chat_handler import chat_task, run, stream_of
from tests.integration.worker_helpers import build_ctx, seed_bot

S1 = "aaaaaaaaaaaa"
TABLE = "**📊 服务器额度总览**"


@pytest.fixture(autouse=True)
def _skip_memory_transfer(monkeypatch: pytest.MonkeyPatch) -> None:
    """这里只看触发与续跑；搬文件、搬记忆另有用例覆盖，不连节点。"""

    async def not_configured(*_args: object, **_kwargs: object) -> tuple[str, bool, set]:
        return "not_configured", False, set()

    monkeypatch.setattr(switch_relay, "prepare_switch", not_configured)


async def scene(  # type: ignore[no-untyped-def]
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    *seats: dict,
    mode: str = "on",
    exhausted: bool = True,
):
    """员工在 node-1 / claude 上，当前席位的账号是 a@example.com；`exhausted` 时它已知用完。"""
    bot, relay, _ = await seed_bot(session)
    node = await session.get(RuntimeNode, relay.runtime_node_id)
    assert node is not None
    listed = [seat("default", "a@example.com", active=True), *seats]
    await bring_online(session, node, {"claude": backend(*listed), "codex": backend()})
    await account_quota(
        session,
        "claude",
        "a@example.com",
        used=(40, 40),
        exhausted_until=datetime.now(UTC) + timedelta(hours=2) if exhausted else None,
    )
    await set_mode(session, mode)
    agent = SeatAgent(listed)
    monkeypatch.setattr(auto_switch_act, "call_agent", agent)
    monkeypatch.setattr(seat_probe, "call_agent", agent)
    return bot, relay, node, agent


async def reclaim(session: AsyncSession, task_id: int) -> Task:
    """把放回队列的任务当作已经到点、又被认领了一次。"""
    await session.execute(
        update(Task)
        .where(Task.id == task_id, Task.status == "queued")
        .values(
            status="claimed",
            claimed_by="worker-test",
            run_after=datetime.now(UTC),
            attempts=Task.attempts + 1,
        )
    )
    await session.commit()
    row = await session.get(Task, task_id, populate_existing=True)
    assert row is not None and row.status == "claimed"
    return row


async def task_row(session: AsyncSession, task_id: int) -> Task:
    row = await session.get(Task, task_id, populate_existing=True)
    assert row is not None
    return row


async def outcomes(session: AsyncSession) -> list[str]:
    rows = await session.execute(select(AutoSwitchEvent.outcome).order_by(AutoSwitchEvent.id))
    return list(rows.scalars())


async def sent(session: AsyncSession) -> list[str]:
    rows = await session.execute(select(OutboxItem).order_by(OutboxItem.id))
    return [str(i.payload.get("markdown") or i.payload.get("text")) for i in rows.scalars()]


# ---- 开轮前 ----


async def test_exhausted_account_switches_seat_before_the_turn_runs(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, _, node, agent = await scene(db_session, monkeypatch, seat(S1, "b@example.com"))
    await account_quota(db_session, "claude", "b@example.com")
    await db_session.commit()
    fake = FakeRelay("normal")
    t = await chat_task(db_session, bot, "你好")
    await run(db_engine, t, fake)
    # 先换了席位，这一轮照常跑完：使用者看不到任何失败。
    assert agent.calls == [("seat-activate", {"seat_id": S1})]
    assert len(fake.requests) == 1
    done = await task_row(db_session, t.id)
    assert done.status == "succeeded" and done.payload["auto_switches"] == 1
    s = await stream_of(db_session, t.id)
    assert s.final_text.endswith(msg("done_suffix")) and "额度" not in s.final_text
    assert await outcomes(db_session) == ["switched"]
    await db_session.refresh(node)
    assert accounts.active_seat(node, "claude") == S1


async def test_turn_waits_behind_the_relay_switch_then_runs_on_the_new_runtime(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, relay, _, _ = await scene(db_session, monkeypatch)
    spare = await other_relay(db_session, "node-2")
    await db_session.commit()
    fake = FakeRelay("normal")
    t = await chat_task(db_session, bot, "你好")
    before = datetime.now(UTC)
    await run(db_engine, t, fake)
    # 这一轮没有开：放回队列等换实例的作业，不在已经用完的实例上跑。
    assert fake.requests == []
    waiting = await task_row(db_session, t.id)
    assert waiting.status == "queued" and waiting.run_after > before + timedelta(seconds=10)
    assert waiting.payload["auto_switches"] == 1 and waiting.payload["queued_migrating"] is True
    assert await sent(db_session) == []
    switch = await db_session.scalar(select(Task).where(Task.kind == "relay_switch"))
    assert switch is not None and switch.payload["origin"] == "auto"
    # 作业还没开始时这条又被认领了：接着等，不再排第二个作业。
    await run(db_engine, await reclaim(db_session, t.id), fake)
    assert fake.requests == [] and (await task_row(db_session, t.id)).status == "queued"
    assert (await task_row(db_session, t.id)).payload["auto_switches"] == 1
    count = await db_session.scalar(
        select(Task.id).where(Task.kind == "relay_switch", Task.id != switch.id)
    )
    assert count is None
    # 作业跑完，员工换到了新实例；这条再被认领时照常跑。
    claimed = await tasks.claim(db_session, lane="normal", instance_id="worker-test")
    await db_session.commit()
    assert claimed is not None and claimed.id == switch.id
    await RelaySwitchHandler().run(build_ctx(db_engine, claimed))
    await db_session.refresh(bot)
    assert bot.relay_server_id == spare.id and relay.id != spare.id
    await run(db_engine, await reclaim(db_session, t.id), fake)
    assert len(fake.requests) == 1
    assert (await task_row(db_session, t.id)).status == "succeeded"
    assert await outcomes(db_session) == ["switched"]


async def test_no_capacity_anywhere_waits_and_tells_the_session_once(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, _, _, _ = await scene(db_session, monkeypatch)
    await db_session.commit()
    fake = FakeRelay("normal")
    t = await chat_task(db_session, bot, "你好")
    before = datetime.now(UTC)
    await run(db_engine, t, fake)
    assert fake.requests == []
    waiting = await task_row(db_session, t.id)
    # 等到账号预计恢复的时间（两小时后）。
    assert waiting.status == "queued"
    assert timedelta(minutes=115) < waiting.run_after - before < timedelta(minutes=125)
    assert waiting.payload["quota_wait_since"] and waiting.payload["queued_migrating"] is True
    (text,) = await sent(db_session)
    assert text.startswith("各运行时的额度都用完了，预计 1h5") and text.endswith("不用重发")
    assert await outcomes(db_session) == ["waiting"]
    # 没到恢复时间又被认领：接着等，不再说第二遍。
    await run(db_engine, await reclaim(db_session, t.id), fake)
    assert fake.requests == [] and len(await sent(db_session)) == 1
    assert await outcomes(db_session) == ["waiting"]
    # 额度恢复了：照常跑。
    row = await db_session.get(RuntimeAccount, ("claude", "a@example.com"))
    assert row is not None
    row.exhausted_until = None
    await db_session.commit()
    await run(db_engine, await reclaim(db_session, t.id), fake)
    assert len(fake.requests) == 1 and (await task_row(db_session, t.id)).status == "succeeded"


async def test_waiting_longer_than_seven_days_gives_up(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, _, _, _ = await scene(db_session, monkeypatch)
    await db_session.commit()
    t = await chat_task(db_session, bot, "你好")
    row = await task_row(db_session, t.id)
    since = datetime.now(UTC) - timedelta(days=7, minutes=1)
    row.payload = {**row.payload, "quota_wait_since": since.isoformat()}
    await db_session.commit()
    t.payload = dict(row.payload)
    fake = FakeRelay("normal")
    await run(db_engine, t, fake)
    assert fake.requests == []
    done = await task_row(db_session, t.id)
    assert (done.status, done.error_code) == ("failed", "quota_wait_expired")
    assert await sent(db_session) == [msg("auto_switch_wait_expired")]


async def test_interjection_and_dispatch_turns_are_not_put_back_in_the_queue(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    from coreman.runtime.worker.chat_handler import ChatTaskHandler

    bot, _, _, _ = await scene(db_session, monkeypatch)
    await db_session.commit()
    for origin in ("observe", "dispatch"):
        t = await chat_task(db_session, bot, f"群里有人在聊 {origin}")
        row = await task_row(db_session, t.id)
        row.payload = {**row.payload, "origin": origin}
        await db_session.commit()
        t.payload = dict(row.payload)
        intake = SimpleNamespace(bot=bot, session_key="zs")
        held = await ChatTaskHandler()._capacity_before_turn(build_ctx(db_engine, t), intake)  # type: ignore[arg-type]
        # 旁听插话、调度过后再说就不合时宜：不等额度，这一轮照旧开。
        assert held is False
        assert (await task_row(db_session, t.id)).status == "claimed"
    assert await sent(db_session) == []


@pytest.mark.parametrize("mode", ["off", "observe"])
async def test_known_exhausted_account_still_runs_the_turn_when_not_on(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    bot, _, _, agent = await scene(db_session, monkeypatch, seat(S1, "b@example.com"), mode=mode)
    await account_quota(db_session, "claude", "b@example.com")
    await db_session.commit()
    fake = FakeRelay("normal")
    t = await chat_task(db_session, bot, "你好")
    await run(db_engine, t, fake)
    assert len(fake.requests) == 1 and agent.calls == []
    assert (await task_row(db_session, t.id)).status == "succeeded"
    assert await outcomes(db_session) == []


async def test_failing_switch_does_not_stop_the_turn(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, _, _, _ = await scene(db_session, monkeypatch)
    await db_session.commit()

    async def boom(*args: object, **kwargs: object) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr(auto_switch_act, "ensure_capacity", boom)
    fake = FakeRelay("normal")
    t = await chat_task(db_session, bot, "你好")
    await run(db_engine, t, fake)
    assert len(fake.requests) == 1 and (await task_row(db_session, t.id)).status == "succeeded"


async def test_slow_switch_does_not_hold_the_turn_past_its_budget(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, _, _, _ = await scene(db_session, monkeypatch)
    await db_session.commit()

    async def slow(*args: object, **kwargs: object) -> auto_switch_act.Act:
        await asyncio.sleep(0.4)
        return auto_switch_act.Act("wait", resume_at=datetime.now(UTC) + timedelta(hours=1))

    monkeypatch.setattr(auto_switch_act, "ensure_capacity", slow)
    monkeypatch.setattr(auto_switch_act, "TURN_BUDGET_SECONDS", 0.05)
    fake = FakeRelay("normal")
    t = await chat_task(db_session, bot, "你好")
    await asyncio.wait_for(run(db_engine, t, fake), timeout=10)
    # 等过了预算就照旧开这一轮，不干等；迟到的结论（这里是「放回去等」）不再作数。
    assert len(fake.requests) == 1 and (await task_row(db_session, t.id)).status == "succeeded"
    await asyncio.sleep(0.5)
    assert (await task_row(db_session, t.id)).status == "succeeded"


async def test_turn_that_cannot_be_put_back_runs_as_before(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, _, _, _ = await scene(db_session, monkeypatch)
    await db_session.commit()

    async def boom(*args: object, **kwargs: object) -> bool:
        raise RuntimeError("boom")

    monkeypatch.setattr(tasks, "defer", boom)
    fake = FakeRelay("normal")
    t = await chat_task(db_session, bot, "你好")
    await run(db_engine, t, fake)
    # 哪儿都没余量、又没能放回队列：任务还在手上，照旧开这一轮，不能让这条消息没了下文。
    assert len(fake.requests) == 1 and (await task_row(db_session, t.id)).status == "succeeded"
    assert await sent(db_session) == []


async def test_failing_to_tell_the_session_leaves_the_turn_waiting(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coreman.runtime.worker.chat.capacity import CapacityStage

    bot, _, _, _ = await scene(db_session, monkeypatch)
    await db_session.commit()

    async def boom(*args: object, **kwargs: object) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr(CapacityStage, "_say_waiting", boom)
    fake = FakeRelay("normal")
    t = await chat_task(db_session, bot, "你好")
    await run(db_engine, t, fake)
    # 已经放回队列的任务不能再在这一轮里跑一遍：说明没发出去只记日志。
    assert fake.requests == []
    waiting = await task_row(db_session, t.id)
    assert waiting.status == "queued" and waiting.payload["quota_wait_since"]


@pytest.mark.usefixtures("assistant_master")
async def test_silent_assistant_turn_also_switches_seat_before_it_runs(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """不出声的平台轮次（这里是个人助理的子任务）走同一个开轮前检查：助理只跟着换席位。"""
    from coreman.core.db.models import RelayServer
    from tests.integration.test_assistant_subtask_handler import run_as, started

    bot, _, _, task = await started(db_session)
    relay = await db_session.get(RelayServer, bot.relay_server_id)
    assert relay is not None
    node = await db_session.get(RuntimeNode, relay.runtime_node_id)
    assert node is not None
    listed = [seat("default", "a@example.com", active=True), seat(S1, "b@example.com")]
    provider = relay.model_provider
    await bring_online(
        db_session,
        node,
        {
            **node.capabilities,
            provider: {**node.capabilities[provider], **backend(*listed)},
        },
    )
    await account_quota(
        db_session,
        provider,
        "a@example.com",
        used=(40, 40),
        exhausted_until=datetime.now(UTC) + timedelta(hours=2),
    )
    await account_quota(db_session, provider, "b@example.com")
    await set_mode(db_session, "on")
    agent = SeatAgent(listed)
    monkeypatch.setattr(auto_switch_act, "call_agent", agent)
    done, fake = await run_as(db_engine, db_session, task)
    assert agent.calls == [("seat-activate", {"seat_id": S1})]
    assert done.status == "succeeded" and len(fake.requests) == 1
    assert await outcomes(db_session) == ["switched"]
    # 不出声的轮次不往会话里发任何说明。
    assert await sent(db_session) == []


# ---- 轮中撞限 ----
```

- [ ] **Step 2: 跑测试确认失败**

Run: `uv run pytest tests/integration/test_auto_switch_turns.py -q`
Expected: 七条 FAIL——换席位、等换实例、等额度、等过 7 天、个人助理的子任务这五条里，这一轮都直接在用完的账号上跑了（`agent.calls == []`、`fake.requests` 不为空）；旁听与调度那一条报 `AttributeError`（还没有 `_capacity_before_turn`）；`test_failing_to_tell_the_session_leaves_the_turn_waiting` 报 `ModuleNotFoundError`（还没有 `capacity.py`）。其余五条此时就是 PASS：`test_known_exhausted_account_still_runs_the_turn_when_not_on`（两个档位）钉的是「档位不是 on 时什么都不变」；`test_failing_switch_does_not_stop_the_turn`、`test_slow_switch_does_not_hold_the_turn_past_its_budget`、`test_turn_that_cannot_be_put_back_runs_as_before` 钉的是「自动切换出错、太慢、放不回队列时这一轮照旧开」——接上调用之后它们才起作用，实现之后必须保持通过。

- [ ] **Step 3: 文案**

`coreman/core/i18n/messages.py`，`zh` 表与 `ja` 表里各加一段，都紧跟在 `switch_in_progress` 那一项之后：

```diff
             "不需要我时 @我 说「安静」。）"
         ),
         "group_queued": "收到，我先把手上的事做完，接着就处理这个。",
         "switch_in_progress": "正在换运行时，换好后自动处理这条消息，不用重发。",
+        # 额度用完时自动换运行时（全平台自动切换为「开」时）。
+        "auto_switch_continuing": "额度用完了，正在换一个运行时接着做",
+        "auto_switch_model_changed": "额度原因，已改用 {model} 接着处理",
+        "auto_switch_waiting_at": ("各运行时的额度都用完了，预计 {time} 恢复后自动继续，不用重发"),
+        "auto_switch_waiting_in": (
+            "各运行时的额度都用完了，预计 {duration} 后恢复并自动继续，不用重发"
+        ),
+        "auto_switch_still_waiting": "额度还没恢复，恢复后自动继续，不用重发",
+        "auto_switch_wait_expired": (
+            "运行时额度等了 7 天仍未恢复，这条消息没有处理，需要的话请重新发送"
+        ),
         "assistant_private_only": (
             "这个应用是个人助理，只支持私聊，我已经退出刚才的群。有事请直接私聊我。"
         ),
         "busy_title": "上一条还在处理",
...
         ),
         "group_queued": "了解です。今の作業が終わったら続けてこれに対応します。",
         "switch_in_progress": (
             "ランタイムを切り替え中です。完了後にこのメッセージを自動で処理しますので、再送は不要です。"
+        ),
+        "auto_switch_continuing": "利用枠を使い切りました。別のランタイムに切り替えて続けます",
+        "auto_switch_model_changed": "利用枠の都合により、{model} に切り替えて続けています",
+        "auto_switch_waiting_at": (
+            "すべてのランタイムの利用枠を使い切りました。{time} ごろ回復したら自動で続けます。"
+            "再送は不要です"
+        ),
+        "auto_switch_waiting_in": (
+            "すべてのランタイムの利用枠を使い切りました。"
+            "約 {duration} 後に回復したら自動で続けます。再送は不要です"
+        ),
+        "auto_switch_still_waiting": (
+            "利用枠はまだ回復していません。回復したら自動で続けます。再送は不要です"
+        ),
+        "auto_switch_wait_expired": (
+            "ランタイムの利用枠が 7 日待っても回復しなかったため、"
+            "このメッセージは処理していません。必要であれば再送してください"
         ),
         "assistant_private_only": (
             "このアプリは個人アシスタントで、個別チャットのみ対応しています。"
             "先ほどのグループからは退出しました。ご用の際は直接メッセージをお送りください。"
```

- [ ] **Step 4: 触发点**

新建 `coreman/runtime/worker/chat/capacity.py`：

```python
"""额度用完时自动换运行时在对话流水线里的两个触发点（全平台自动切换为「开」时才生效）。

- 开轮前（`_capacity_before_turn`）：当前席位的账号已知用完就不开这一轮，先换；换席位当场完成、
  这一轮照常开；换实例或哪儿都没余量时把这一轮放回队列，换好或额度恢复后再认领。
- 轮中撞限（`_continue_after_limit`）：这一轮的回复位置只写一行状态，换完后在同一个会话里
  另排一轮把原消息接着做完（载荷 `continue_after_limit` 记第几次）。

决定换不换、换到哪、等到什么时候都在 `core/bots/auto_switch_act.py`；这里只处理这一轮任务。
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.bots import auto_switch_act
from coreman.core.bus import outbox, tasks
from coreman.core.chat import liveness
from coreman.core.chat.rate_limit import countdown
from coreman.core.i18n.messages import msg
from coreman.core.timeutils import parse_ts
from coreman.runtime.worker.chat import queued_batch
from coreman.runtime.worker.chat.base import ChatStageBase
from coreman.runtime.worker.chat.models import Intake
from coreman.runtime.worker.context import TaskContext

# 续跑任务的载荷：这是原消息因额度中断后的第几次续跑。
CONTINUE_KEY = "continue_after_limit"
# 这条消息在开轮前已经引发过几次切换。
SWITCHES_KEY = "auto_switches"
# 这条消息从什么时候开始等额度（ISO 时间）：最长等 `auto_switch_act.WAIT_MAX`。
WAIT_SINCE_KEY = "quota_wait_since"
# 续跑一轮的本轮说明：原生会话带得过去时用；带不过去的首轮本来就附着原会话的对话。
CONTINUE_NOTE = "上一轮因额度中断，接着把刚才的请求做完，已经完成的步骤不要重做。"
WAIT_EXPIRED_CODE = "quota_wait_expired"
# 旁听插话与调度是当下才有意义的轮次：换席位照做，但不为换实例或等额度把它们放回队列。
IMMEDIATE_ORIGINS = ("observe", "dispatch")


def waiting_text(ctx: TaskContext, platform: str, act: auto_switch_act.Act, now: datetime) -> str:
    """「都没余量」时告诉会话的那一句。同一次事件里说过了就只说还在等。"""
    if not act.first or act.resume_at is None:
        return msg("auto_switch_still_waiting", ctx.locale)
    if platform == "feishu":
        # 飞书卡片按看的人的时区显示时刻。
        return msg("auto_switch_waiting_at", ctx.locale, time=liveness.clock(act.resume_at, now))
    return msg(
        "auto_switch_waiting_in", ctx.locale, duration=countdown(act.resume_at, now, ctx.locale)
    )


class CapacityStage(ChatStageBase):
    """自动换运行时的两个触发点。"""

    async def _defer_for_capacity(
        self, ctx: TaskContext, seconds: float, patch: dict[str, Any]
    ) -> bool:
        """把这一轮放回队列并在载荷上记下状态；返回是否放回去了（被请求取消的放不回去）。"""
        async with ctx.session_factory() as session:
            deferred = await tasks.defer(session, ctx.task.id, seconds=seconds)
            if deferred:
                current = await tasks.get(session, ctx.task.id)
                if current is not None:
                    current.payload = {**current.payload, **patch}
            await session.commit()
        return deferred

    async def _say_waiting(
        self, session: AsyncSession, ctx: TaskContext, intake: Intake, text: str
    ) -> None:
        """还没开流的一轮要等额度：单发一条说明（飞书引用原消息）。"""
        target: dict[str, Any] = {"chat_id": intake.chat_id}
        payload: dict[str, Any] = {"markdown": text}
        message_id = intake.inbound.reply_context.get("message_id")
        if intake.bot.platform == "feishu" and message_id:
            # 飞书引用回复读的是 text，不读 markdown。
            target["message_id"] = message_id
            payload = {"text": text, "_reply": True}
        await outbox.add(
            session,
            bot_id=intake.bot.id,
            platform=intake.bot.platform,
            kind="send",
            dedupe_key=f"task:{ctx.task.id}:quota_wait:{ctx.task.attempts}",
            target=target,
            payload=payload,
        )

    async def _capacity_before_turn(self, ctx: TaskContext, intake: Intake) -> bool:
        """开轮前：当前席位的账号已知用完就先换运行时。返回 True 表示这一轮先不开，任务已由这里
        处置（放回队列，或等太久按失败结束）。自动切换没开、账号有余量时返回 False。

        自动切换出错、超时，或者这一轮没能放回队列，也返回 False：照旧开这一轮（撞限就按原来的
        方式收尾），不会因为自动切换把这条消息弄丢。
        """
        payload = ctx.task.payload
        if payload.get("api_client"):
            # 业务系统发起的任务有自己的等额度逻辑（见 chat/api.py），不在这里换。
            return False
        now = datetime.now(UTC)
        switches = int(payload.get(SWITCHES_KEY) or 0)
        act = await auto_switch_act.ensure_within(
            auto_switch_act.TURN_BUDGET_SECONDS,
            ctx.session_factory,
            ctx.settings_store,
            ctx.cipher,
            bot_id=intake.bot.id,
            trigger="pre_turn",
            now=now,
            session_key=intake.session_key,
            switches=switches,
        )
        if act.kind in ("off", "healthy"):
            return False
        if act.kind == "seat":
            # 换了席位，实例没变：这一轮照常开；记下次数，防同一条消息换个不停。
            ctx.task.payload = {**payload, SWITCHES_KEY: switches + 1}
            try:
                async with ctx.session_factory() as session:
                    current = await tasks.get(session, ctx.task.id)
                    if current is not None:
                        current.payload = {**current.payload, SWITCHES_KEY: switches + 1}
                    await session.commit()
            except Exception:  # noqa: BLE001 次数没记上不影响这一轮
                ctx.log.warning("auto_switch_count_not_saved", exc_info=True)
            return False
        if payload.get("origin") in IMMEDIATE_ORIGINS:
            # 过后再说就不合时宜了：不排队等，这一轮照旧开（撞限就按原来的方式收尾）。
            return False
        # 等的是平台的事：再认领时不按「等太久」问一次还要不要处理。
        patch: dict[str, Any] = {"queued_migrating": True}
        try:
            if act.kind == "relay":
                seconds = auto_switch_act.RELAY_WAIT_SECONDS
                patch[SWITCHES_KEY] = switches + (1 if act.started else 0)
            else:
                since = parse_ts(payload.get(WAIT_SINCE_KEY)) or now
                assert act.resume_at is not None
                if now - since > auto_switch_act.WAIT_MAX:
                    await self._wait_expired(ctx, intake)
                    return True
                seconds = (act.resume_at - now).total_seconds()
                patch[WAIT_SINCE_KEY] = since.isoformat()
            deferred = await self._defer_for_capacity(ctx, seconds, patch)
        except Exception:  # noqa: BLE001 没放回去：任务还在手上，这一轮照旧开
            ctx.log.warning("auto_switch_before_turn_failed", exc_info=True)
            return False
        # 到这里任务已经不归这一轮了（放回了队列，或刚被请求取消）：后面出错只记日志。
        try:
            if not deferred:
                # 没放回去：这条刚被请求取消（stop / 被更新的消息替代），按取消收尾。
                async with ctx.session_factory() as session:
                    await tasks.finish(
                        session,
                        ctx.task.id,
                        status="cancelled",
                        error_code=ctx.cancel_reason or "cancelled",
                        only_active=True,
                    )
                    await session.commit()
            elif act.kind == "wait" and act.first and queued_batch.is_plain(ctx.task):
                async with ctx.session_factory() as session:
                    await self._say_waiting(
                        session, ctx, intake, waiting_text(ctx, "plain", act, now)
                    )
                    await session.commit()
        except Exception:  # noqa: BLE001
            ctx.log.warning("auto_switch_before_turn_notice_failed", exc_info=True)
        ctx.log.info("auto_switch_before_turn", outcome=act.kind, deferred=deferred)
        return True

    async def _wait_expired(self, ctx: TaskContext, intake: Intake) -> None:
        """等额度等过了上限：这条不做了，告诉会话一声（不出声的轮次只结任务）。"""
        async with ctx.session_factory() as session:
            if queued_batch.is_plain(ctx.task):
                await self._say_waiting(
                    session, ctx, intake, msg("auto_switch_wait_expired", ctx.locale)
                )
            await tasks.finish(
                session,
                ctx.task.id,
                status="failed",
                error_code=WAIT_EXPIRED_CODE,
                only_active=True,
            )
            await session.commit()
        ctx.log.warning("auto_switch_wait_expired")
```

- [ ] **Step 5: 开轮前调用**

`coreman/runtime/worker/chat/handler.py`：把 `CapacityStage` 组合进处理器（放在 `FinalizeStage` 之前），并在 `_prepare` 里个人助理的「运行时能不能跑」检查之后调用。

```diff
 from coreman.core.db.models import Task
 from coreman.core.i18n.messages import msg
 from coreman.runtime.worker.background import DEFAULT_TIMING, Timing
 from coreman.runtime.worker.chat import queued_batch
+from coreman.runtime.worker.chat.capacity import CapacityStage
 from coreman.runtime.worker.chat.classify import ClassifyStage
 from coreman.runtime.worker.chat.content import ContentStage
 from coreman.runtime.worker.chat.converse import ConverseStage
 from coreman.runtime.worker.chat.finalize import FinalizeStage
...
     OpenStage,
     ContentStage,
     ConverseStage,
     ClassifyStage,
+    CapacityStage,
     FinalizeStage,
 ):
     """主流水线。各阶段实现在同包模块里，这里组合它们并串起前置流程。"""
 
...
 
             # 个人助理只在能隔离运行的节点上跑：所在运行时不行就不派，私聊告诉所有者。
             if await assistant_runtime.paused(ctx, intake):
                 return None
+        # 当前席位的账号已知用完：先换运行时再开这一轮（全平台自动切换为「开」时才做）。
+        if await self._capacity_before_turn(ctx, intake):
+            return None
         # 等过后台阶段的消息不是被新消息替代：它本来就排在后面。
         waited = bool(ctx.task.payload.get("background_waited"))
         if ctx.task.attempts > 1 and not waited and await self._outdated(ctx, intake):
             return None
```

- [ ] **Step 6: 跑测试确认通过**

Run: `uv run pytest tests/integration/test_auto_switch_turns.py tests/integration/test_chat_handler.py tests/integration/test_rate_limit_switch.py tests/integration/test_auto_switch_observe.py tests/unit/test_messages.py -q`
Expected: 全部 PASS。

Run: `uv run pytest tests/integration/test_assistant_subtask_handler.py tests/integration/test_assistant_bot_help_handler.py tests/integration/test_group_dispatch.py -q`
Expected: 全部 PASS（别的轮次类型在默认档位下不受影响）。

Run: `uv run ruff check coreman/core/i18n/messages.py coreman/runtime/worker/chat/capacity.py coreman/runtime/worker/chat/handler.py tests/integration/test_auto_switch_turns.py && uv run ruff format --check coreman/core/i18n/messages.py coreman/runtime/worker/chat/capacity.py coreman/runtime/worker/chat/handler.py tests/integration/test_auto_switch_turns.py && uv run mypy coreman`
Expected: 无报错。

- [ ] **Step 7: Commit**

```bash
git add coreman/core/i18n/messages.py coreman/runtime/worker/chat/capacity.py coreman/runtime/worker/chat/handler.py tests/integration/test_auto_switch_turns.py
```

提交主题：`feat(worker): 开轮前账号已知用完就先换运行时，没有余量时排队等恢复`

---

### Task 6: 轮中撞限：换完自动把这条消息接着做完

一轮的结果是额度告示、全平台档位又是 `on` 时：

1. 这一轮的回复位置只写一行「额度用完了，正在换一个运行时接着做」，不附英文告示和额度表，不发切换卡。（任务本身照旧按 `rate_limited` 失败结束，这是第 0 期定的。）
2. 调 `ensure_within` 换运行时（带上撞限的实例与席位：`hit=True`、`hit_relay_id=pre.relay.id`、`hit_seat=out.runtime_seat_id`）。
3. 在同一个会话里另排一轮，带着原消息（载荷 `continue_after_limit`）。原生会话还在时，这一轮的本轮说明告诉模型「上一轮因额度中断，接着把刚才的请求做完，已经完成的步骤不要重做」；换到另一种底座、原生会话带不过去时，首轮本来就附着原会话的对话（第 0 期的沿革续接），不再另加说明。
4. 哪儿都没余量时，那一行换成「各运行时的额度都用完了，预计 … 恢复后自动继续，不用重发」，续跑排到预计恢复的时间。一条消息续跑到第 3 次还撞限就不再换，只等。

另外两处：自动切换换了模型之后（任务 4 给会话打的标记），每个会话下一条成功的回复末尾加一句「额度原因，已改用〈模型〉接着处理」，只说一次；档位为 `on` 时不再写第 2a 期的 `observed` 记录（自动切换自己记它做了什么）。

档位不是 `on`、员工设为不换、不是普通的一条消息（见 Planner rulings 第 7 条）时，`_continue_after_limit` 返回 None，照旧走额度表与切换卡。**个人助理在沙箱里的一轮同样返回 None，而且根本不调自动切换**：流里的额度告示可能是沙箱里的进程伪造的，不能凭它换席位（第 2a 期只是不记录，这里补上用例）。

这两个方法都排在回复送达之前，所以：

- 自动切换出错或超过时限（`ensure_within` 返回 `off`）：返回 None，使用者拿到的和以前一样——英文告示、额度表、切换卡。
- 运行时换了、但续跑没排上：也返回 None。不能对使用者说「接着做」却没有下一轮。
- 取「换过模型」标记出错或超过 `NOTICE_TIMEOUT_SECONDS`：不加那一句，回复照常送达。

**Files:**
- Modify: `coreman/runtime/worker/chat/capacity.py`（`CapacityStage` 加两个方法）
- Modify: `coreman/runtime/worker/chat/base.py`（给类型检查器看的两个声明）
- Modify: `coreman/runtime/worker/chat/finalize.py`
- Modify: `coreman/runtime/worker/chat/opening.py`
- Test: `tests/integration/test_auto_switch_turns.py`、`tests/integration/test_auto_switch_observe.py`

**Interfaces:**
- Consumes: 任务 5 的 `capacity.py`（`CONTINUE_KEY`、`CONTINUE_NOTE`、`WAIT_SINCE_KEY`、`SWITCHES_KEY`、`waiting_text`）；任务 3 的 `ensure_within(..., hit=True, hit_seat=..., hit_relay_id=...)`；任务 2 的 `sessions.take_switch_notice`、`SessionInfo.switch_notice`；已有的 `coreman.core.systems_catalog.context.carried(payload, *drop) -> dict`（续接任务复制来源任务载荷时都用它）。
- Produces: `CapacityStage._continue_after_limit(ctx, pre, verdict, out) -> Verdict | None`；`CapacityStage._switch_notice(ctx, pre, verdict) -> Verdict`；常量 `NOTICE_TIMEOUT_SECONDS = 5`。续跑任务：类型 `chat`、同一个 `session_key` 与 `inbound_event_id`、去重键 `auto-continue:<原任务 id>`、载荷 `continue_after_limit` 加一并带 `serialize_session`、`stale_confirmed`。

- [ ] **Step 1: 写失败的测试**

`tests/integration/test_auto_switch_turns.py`：import 区补几个名字，加一个小助手 `continuation`，新用例加在文件末尾。

```diff
 from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
 
 from coreman.core.bots import auto_switch_act, switch_relay
 from coreman.core.bus import tasks
+from coreman.core.chat import interactions, sessions
 from coreman.core.db.models import (
     AutoSwitchEvent,
+    InteractionState,
     OutboxItem,
     RuntimeAccount,
     RuntimeNode,
     Task,
 )
 from coreman.core.i18n.messages import msg
 from coreman.core.relay import accounts, seat_probe
+from coreman.runtime.worker.chat.capacity import CONTINUE_NOTE
 from coreman.runtime.worker.relay_switch import RelaySwitchHandler
 from tests.fakes.fake_relay import FakeRelay
 from tests.integration.auto_switch_helpers import (
     SeatAgent,
...
     seat,
     set_mode,
 )
 from tests.integration.test_chat_handler import chat_task, run, stream_of
-from tests.integration.worker_helpers import build_ctx, seed_bot
+from tests.integration.test_rate_limit_switch import _creator_identity
+from tests.integration.worker_helpers import build_ctx, seed_bot, turn_block
 
 S1 = "aaaaaaaaaaaa"
 TABLE = "**📊 服务器额度总览**"
 
...
     assert row is not None
     return row
 
 
+async def continuation(session: AsyncSession, origin: Task) -> Task:
+    row = await session.scalar(
+        select(Task)
+        .where(Task.dedupe_key == f"auto-continue:{origin.id}")
+        .execution_options(populate_existing=True)
+    )
+    assert row is not None
+    return row
+
+
 async def outcomes(session: AsyncSession) -> list[str]:
     rows = await session.execute(select(AutoSwitchEvent.outcome).order_by(AutoSwitchEvent.id))
     return list(rows.scalars())
 
...
     assert await sent(db_session) == []
 
 
 # ---- 轮中撞限 ----
+
+
+async def test_limit_hit_switches_seat_and_continues_the_same_message(
+    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
+) -> None:
+    bot, _, node, agent = await scene(
+        db_session, monkeypatch, seat(S1, "b@example.com"), exhausted=False
+    )
+    await account_quota(db_session, "claude", "b@example.com")
+    await db_session.commit()
+    await _creator_identity(db_session, bot)
+    await sessions.get_or_create(
+        db_session,
+        bot_id=bot.id,
+        session_key="zs",
+        backend="claude",
+        ttl_hours=72,
+        speaker_user_id=None,
+    )
+    await db_session.commit()
+    t = await chat_task(db_session, bot, "跑一下报表")
+    await run(db_engine, t, FakeRelay("rate_limit"))
+    # 这一轮的回复位置只有一行状态：没有英文告示、额度表和切换卡。
+    s = await stream_of(db_session, t.id)
+    assert s.final_text == msg("auto_switch_continuing") and s.pending_card is None
+    assert TABLE not in s.final_text
+    assert (await db_session.execute(select(InteractionState))).scalars().all() == []
+    failed = await task_row(db_session, t.id)
+    assert (failed.status, failed.error_code) == ("failed", "rate_limited")
+    # 换了席位。
+    assert agent.calls == [("seat-activate", {"seat_id": S1})]
+    assert await outcomes(db_session) == ["switched"]
+    # 同一个会话里另排了一轮，带着原消息。
+    more = await continuation(db_session, t)
+    assert (more.kind, more.status, more.session_key) == ("chat", "queued", t.session_key)
+    assert more.inbound_event_id == t.inbound_event_id
+    assert more.payload["continue_after_limit"] == 1 and more.payload["serialize_session"] is True
+    assert more.payload["message"] == t.payload["message"]
+    assert more.run_after <= datetime.now(UTC) + timedelta(seconds=1)
+    # 续跑的一轮：原生会话还在，本轮说明告诉模型接着做；这一轮正常回答。
+    fake = FakeRelay("normal")
+    claimed = await tasks.claim(db_session, lane="normal", instance_id="worker-test")
+    await db_session.commit()
+    assert claimed is not None and claimed.id == more.id
+    await run(db_engine, claimed, fake)
+    (body,) = fake.requests
+    assert CONTINUE_NOTE in turn_block(body)
+    assert (await task_row(db_session, more.id)).status == "succeeded"
+    reply = await stream_of(db_session, more.id)
+    # 企业微信上原消息的 req_id 已被上一轮用掉：续跑的回复走主动推送。
+    assert reply.delivery_mode == "proactive"
+    assert reply.final_text.endswith(msg("done_suffix"))
+
+
+async def test_limit_hit_with_another_runtime_queues_the_switch_and_the_continuation(
+    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
+) -> None:
+    bot, relay, _, _ = await scene(db_session, monkeypatch, exhausted=False)
+    spare = await other_relay(db_session, "node-2")
+    await db_session.commit()
+    t = await chat_task(db_session, bot, "跑一下报表")
+    before = datetime.now(UTC)
+    await run(db_engine, t, FakeRelay("rate_limit"))
+    s = await stream_of(db_session, t.id)
+    assert s.final_text == msg("auto_switch_continuing")
+    switch = await db_session.scalar(select(Task).where(Task.kind == "relay_switch"))
+    assert switch is not None and switch.payload["target_relay_server_id"] == str(spare.id)
+    assert switch.payload["auto"]["trigger"] == "limit_hit"
+    more = await continuation(db_session, t)
+    # 续跑排在换实例之后：先等一小会儿，员工进入迁移后任务本来就不会被认领。
+    assert more.run_after > before + timedelta(seconds=10)
+    assert more.payload["continue_after_limit"] == 1
+    await db_session.refresh(bot)
+    assert bot.relay_server_id == relay.id
+
+
+async def test_limit_hit_with_nowhere_to_go_waits_and_says_when(
+    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
+) -> None:
+    bot, _, _, _ = await scene(db_session, monkeypatch, exhausted=False)
+    await db_session.commit()
+    t = await chat_task(db_session, bot, "跑一下报表")
+    before = datetime.now(UTC)
+    await run(db_engine, t, FakeRelay("rate_limit"))
+    s = await stream_of(db_session, t.id)
+    # 撞限后账号记了半小时后再试（没有哪个窗口到 90%）。
+    assert s.final_text.startswith("各运行时的额度都用完了，预计 2") and TABLE not in s.final_text
+    assert s.final_text.endswith("不用重发") and s.pending_card is None
+    more = await continuation(db_session, t)
+    assert timedelta(minutes=28) < more.run_after - before < timedelta(minutes=32)
+    assert more.payload["quota_wait_since"]
+    assert await outcomes(db_session) == ["waiting"]
+    # 到点续跑又撞限：同一次事件不再报时间，只说还在等。
+    await db_session.execute(
+        update(Task).where(Task.id == more.id).values(run_after=datetime.now(UTC))
+    )
+    row = await db_session.get(RuntimeAccount, ("claude", "a@example.com"))
+    assert row is not None
+    row.exhausted_until = None
+    await db_session.commit()
+    claimed = await tasks.claim(db_session, lane="normal", instance_id="worker-test")
+    await db_session.commit()
+    assert claimed is not None and claimed.id == more.id
+    await run(db_engine, claimed, FakeRelay("rate_limit"))
+    again = await stream_of(db_session, more.id)
+    assert again.final_text == msg("auto_switch_still_waiting")
+    third = await continuation(db_session, more)
+    assert third.payload["continue_after_limit"] == 2
+    assert third.payload["quota_wait_since"] == more.payload["quota_wait_since"]
+
+
+async def test_continuation_that_keeps_hitting_the_limit_stops_switching(
+    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
+) -> None:
+    bot, _, _, agent = await scene(
+        db_session, monkeypatch, seat(S1, "b@example.com"), exhausted=False
+    )
+    await account_quota(db_session, "claude", "b@example.com")
+    await db_session.commit()
+    t = await chat_task(db_session, bot, "跑一下报表")
+    row = await task_row(db_session, t.id)
+    row.payload = {**row.payload, "continue_after_limit": 3}
+    await db_session.commit()
+    t.payload = dict(row.payload)
+    await run(db_engine, t, FakeRelay("rate_limit"))
+    # 这条消息已经换过三次：不再换，只等。
+    assert agent.calls == []
+    s = await stream_of(db_session, t.id)
+    assert s.final_text.startswith("各运行时的额度都用完了")
+    more = await continuation(db_session, t)
+    assert more.payload["continue_after_limit"] == 4
+    assert more.run_after > datetime.now(UTC) + timedelta(minutes=20)
+
+
+@pytest.mark.parametrize("mode", ["off", "observe"])
+async def test_limit_hit_keeps_the_table_and_card_when_not_on(
+    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, mode: str
+) -> None:
+    bot, _, _, agent = await scene(
+        db_session, monkeypatch, seat(S1, "b@example.com"), mode=mode, exhausted=False
+    )
+    await account_quota(db_session, "claude", "b@example.com")
+    idle = await other_relay(db_session, "node-2")
+    await db_session.commit()
+    await _creator_identity(db_session, bot)
+    t = await chat_task(db_session, bot, "跑一下报表")
+    await run(db_engine, t, FakeRelay("rate_limit"))
+    s = await stream_of(db_session, t.id)
+    # 与没有自动切换时一样：英文告示、额度表，管理员收到切换卡；不换、不续跑。
+    assert "You've hit your limit" in s.final_text and TABLE in s.final_text
+    assert s.pending_card is not None
+    st = await interactions.get_open(
+        db_session, kind="relay_switch", scope_key=interactions.choice_scope(bot.id, "zs")
+    )
+    assert st is not None and st.state["target_relay_id"] == str(idle.id)
+    assert agent.calls == []
+    queued = await db_session.execute(select(Task.id).where(Task.id != t.id))
+    assert queued.scalars().all() == []
+    assert await outcomes(db_session) == ([] if mode == "off" else ["observed"])
+
+
+async def test_bot_that_opted_out_keeps_the_card_even_when_on(
+    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
+) -> None:
+    bot, _, _, agent = await scene(
+        db_session, monkeypatch, seat(S1, "b@example.com"), exhausted=False
+    )
+    await account_quota(db_session, "claude", "b@example.com")
+    await other_relay(db_session, "node-2")
+    bot.auto_switch = "off"
+    await db_session.commit()
+    await _creator_identity(db_session, bot)
+    t = await chat_task(db_session, bot, "跑一下报表")
+    await run(db_engine, t, FakeRelay("rate_limit"))
+    s = await stream_of(db_session, t.id)
+    assert TABLE in s.final_text and s.pending_card is not None
+    assert agent.calls == [] and await outcomes(db_session) == []
+
+
+async def test_first_reply_after_a_switch_that_changed_the_model_names_it_once(
+    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
+) -> None:
+    bot, _, _, _ = await scene(db_session, monkeypatch, exhausted=False)
+    await db_session.commit()
+    first = await chat_task(db_session, bot, "你好")
+    await run(db_engine, first, FakeRelay("normal"))
+    # 自动切换换了模型之后（换了底座，或目标实例不提供原来的模型），这个会话被标记。
+    await sessions.mark_switch_notice(db_session, bot.id, "codex/demo")
+    await db_session.commit()
+    second = await chat_task(db_session, bot, "接着说")
+    await run(db_engine, second, FakeRelay("normal"))
+    s = await stream_of(db_session, second.id)
+    line = msg("auto_switch_model_changed", model="codex/demo")
+    assert line == "额度原因，已改用 codex/demo 接着处理"
+    assert s.final_text.endswith("\n\n" + line + msg("done_suffix"))
+    third = await chat_task(db_session, bot, "再说")
+    await run(db_engine, third, FakeRelay("normal"))
+    assert line not in (await stream_of(db_session, third.id)).final_text
+
+
+@pytest.mark.usefixtures("assistant_master")
+async def test_limit_notice_in_a_sandboxed_assistant_turn_never_switches(
+    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
+) -> None:
+    """个人助理的一轮在沙箱里跑：流里的额度告示可能是沙箱里的进程伪造的，不能凭它换席位。"""
+    from coreman.core.db.models import RelayServer
+    from tests.integration.test_assistant_turn_dispatch import assistant_chat
+
+    bot, task = await assistant_chat(db_session)
+    relay = await db_session.get(RelayServer, bot.relay_server_id)
+    assert relay is not None
+    node = await db_session.get(RuntimeNode, relay.runtime_node_id)
+    assert node is not None
+    listed = [seat("default", "a@example.com", active=True), seat(S1, "b@example.com")]
+    provider = relay.model_provider
+    await bring_online(
+        db_session,
+        node,
+        {**node.capabilities, provider: {**node.capabilities[provider], **backend(*listed)}},
+    )
+    # 两个账号都有余量：开轮前不会换。
+    await account_quota(db_session, provider, "a@example.com", used=(40, 40))
+    await account_quota(db_session, provider, "b@example.com")
+    await set_mode(db_session, "on")
+    agent = SeatAgent(listed)
+    monkeypatch.setattr(auto_switch_act, "call_agent", agent)
+    fake = FakeRelay("rate_limit")
+    await run(db_engine, task, fake)
+    assert fake.requests and fake.requests[0]["sandbox"] is True
+    failed = await task_row(db_session, task.id)
+    assert (failed.status, failed.error_code) == ("failed", "rate_limited")
+    # 没有换席位、没有记录、没有另排一轮；这一轮照旧收尾。
+    assert agent.calls == [] and await outcomes(db_session) == []
+    await db_session.refresh(node)
+    assert accounts.active_seat(node, provider) == "default"
+    others = await db_session.execute(select(Task.id).where(Task.id != task.id))
+    assert others.scalars().all() == []
+    s = await stream_of(db_session, task.id)
+    assert s.final_text != msg("auto_switch_continuing")
+
+
+@pytest.mark.parametrize("problem", ["error", "slow"])
+async def test_switch_that_fails_or_is_too_slow_falls_back_to_the_table_and_card(
+    db_engine: AsyncEngine,
+    db_session: AsyncSession,
+    monkeypatch: pytest.MonkeyPatch,
+    problem: str,
+) -> None:
+    bot, _, _, _ = await scene(db_session, monkeypatch, seat(S1, "b@example.com"), exhausted=False)
+    await account_quota(db_session, "claude", "b@example.com")
+    idle = await other_relay(db_session, "node-2")
+    await db_session.commit()
+    await _creator_identity(db_session, bot)
+
+    async def broken(*args: object, **kwargs: object) -> auto_switch_act.Act:
+        if problem == "error":
+            raise RuntimeError("boom")
+        await asyncio.sleep(0.4)
+        return auto_switch_act.Act("seat")
+
+    monkeypatch.setattr(auto_switch_act, "ensure_capacity", broken)
+    monkeypatch.setattr(auto_switch_act, "TURN_BUDGET_SECONDS", 0.05)
+    t = await chat_task(db_session, bot, "跑一下报表")
+    await asyncio.wait_for(run(db_engine, t, FakeRelay("rate_limit")), timeout=10)
+    # 自动切换没给出结论：和没开时一样，英文告示、额度表、切换卡，一样不少。
+    s = await stream_of(db_session, t.id)
+    assert "You've hit your limit" in s.final_text and TABLE in s.final_text
+    assert s.pending_card is not None
+    st = await interactions.get_open(
+        db_session, kind="relay_switch", scope_key=interactions.choice_scope(bot.id, "zs")
+    )
+    assert st is not None and st.state["target_relay_id"] == str(idle.id)
+    queued = await db_session.execute(select(Task.id).where(Task.id != t.id))
+    assert queued.scalars().all() == []
+    await asyncio.sleep(0.5)
+
+
+async def test_continuation_that_cannot_be_queued_falls_back_to_the_table(
+    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
+) -> None:
+    bot, _, _, agent = await scene(
+        db_session, monkeypatch, seat(S1, "b@example.com"), exhausted=False
+    )
+    await account_quota(db_session, "claude", "b@example.com")
+    await db_session.commit()
+    t = await chat_task(db_session, bot, "跑一下报表")
+
+    async def boom(*args: object, **kwargs: object) -> None:
+        raise RuntimeError("boom")
+
+    monkeypatch.setattr(tasks, "enqueue", boom)
+    await run(db_engine, t, FakeRelay("rate_limit"))
+    # 席位换了，但续跑没排上：不能告诉使用者「接着做」，照旧给告示和额度表。
+    assert agent.calls == [("seat-activate", {"seat_id": S1})]
+    s = await stream_of(db_session, t.id)
+    assert s.final_text != msg("auto_switch_continuing") and TABLE in s.final_text
+
+
+async def test_reply_is_delivered_even_when_the_model_notice_cannot_be_read(
+    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
+) -> None:
+    bot, _, _, _ = await scene(db_session, monkeypatch, exhausted=False)
+    await db_session.commit()
+    first = await chat_task(db_session, bot, "你好")
+    await run(db_engine, first, FakeRelay("normal"))
+    await sessions.mark_switch_notice(db_session, bot.id, "codex/demo")
+    await db_session.commit()
+
+    async def boom(*args: object, **kwargs: object) -> None:
+        raise RuntimeError("boom")
+
+    monkeypatch.setattr(sessions, "take_switch_notice", boom)
+    second = await chat_task(db_session, bot, "接着说")
+    await run(db_engine, second, FakeRelay("normal"))
+    assert (await task_row(db_session, second.id)).status == "succeeded"
+    s = await stream_of(db_session, second.id)
+    assert s.final_text.endswith(msg("done_suffix")) and "codex/demo" not in s.final_text
```

`tests/integration/test_auto_switch_observe.py`：删掉第 2a 期那条「档位为 on 时也只记录」的用例（这一期起 `on` 会动手，上面的新用例覆盖了它）。

```diff
     assert "**📊 服务器额度总览**" in stream.final_text
     assert await events(db_session) == []
 
 
-async def test_mode_on_still_only_records_in_this_version(
-    db_engine: AsyncEngine, db_session: AsyncSession
-) -> None:
-    bot, relay, _ = await seed_bot(db_session)
-    await other_relay(db_session, "node-2")
-    await set_mode(db_session, "on")
-    await _creator_identity(db_session, bot)
-    stream = await limit_hit(db_engine, db_session, bot)
-    assert "**📊 服务器额度总览**" in stream.final_text and stream.pending_card is not None
-    (row,) = await events(db_session)
-    assert (row.mode, row.outcome) == ("on", "observed")
-    await db_session.refresh(bot)
-    assert bot.relay_server_id == relay.id
-
-
 async def test_turn_that_did_not_hit_the_limit_records_nothing(
     db_engine: AsyncEngine, db_session: AsyncSession
 ) -> None:
     bot, _, _ = await seed_bot(db_session)
```

- [ ] **Step 2: 跑测试确认失败**

Run: `uv run pytest tests/integration/test_auto_switch_turns.py -q`
Expected: 新加的用例里六条 FAIL——四条撞限的用例里终稿仍是英文告示加额度表、没有续跑任务；`test_first_reply_after_a_switch_that_changed_the_model_names_it_once` 里那一句没有出现；`test_continuation_that_cannot_be_queued_falls_back_to_the_table` 里席位没有换。其余此时就是 PASS，实现之后必须保持通过：`test_limit_hit_keeps_the_table_and_card_when_not_on`（两个档位）和 `test_bot_that_opted_out_keeps_the_card_even_when_on` 钉的是「档位不是 on、或员工设为不换时一切照旧」；`test_limit_notice_in_a_sandboxed_assistant_turn_never_switches` 钉的是沙箱里的轮次不触发切换（把实现里的 `pre.request.sandbox` 那一行去掉它就会失败——实现完可以这样验一次再改回来）；`test_switch_that_fails_or_is_too_slow_falls_back_to_the_table_and_card`（两种情况）和 `test_reply_is_delivered_even_when_the_model_notice_cannot_be_read` 钉的是自动切换出错、太慢时不影响回复。

- [ ] **Step 3: 两个方法**

`coreman/runtime/worker/chat/capacity.py`：import 区按下面的 diff 补齐，两个方法加在 `CapacityStage` 的末尾。

```diff
 """
 
 from __future__ import annotations
 
-from datetime import UTC, datetime
+import asyncio
+from dataclasses import replace
+from datetime import UTC, datetime, timedelta
 from typing import Any
 
 from sqlalchemy.ext.asyncio import AsyncSession
 
 from coreman.core.bots import auto_switch_act
 from coreman.core.bus import outbox, tasks
-from coreman.core.chat import liveness
-from coreman.core.chat.rate_limit import countdown
+from coreman.core.chat import liveness, sessions
+from coreman.core.chat.rate_limit import RATE_LIMITED_CODE, countdown
 from coreman.core.i18n.messages import msg
+from coreman.core.systems_catalog.context import carried
 from coreman.core.timeutils import parse_ts
 from coreman.runtime.worker.chat import queued_batch
 from coreman.runtime.worker.chat.base import ChatStageBase
-from coreman.runtime.worker.chat.models import Intake
+from coreman.runtime.worker.chat.models import Intake, Outcome, Prepared, Verdict
 from coreman.runtime.worker.context import TaskContext
 
 # 续跑任务的载荷：这是原消息因额度中断后的第几次续跑。
 CONTINUE_KEY = "continue_after_limit"
...
 CONTINUE_NOTE = "上一轮因额度中断，接着把刚才的请求做完，已经完成的步骤不要重做。"
 WAIT_EXPIRED_CODE = "quota_wait_expired"
 # 旁听插话与调度是当下才有意义的轮次：换席位照做，但不为换实例或等额度把它们放回队列。
 IMMEDIATE_ORIGINS = ("observe", "dispatch")
+# 回复末尾那句「已改用〈模型〉」在送达之前取，最多等这么久（秒）。
+NOTICE_TIMEOUT_SECONDS = 5
 
 
 def waiting_text(ctx: TaskContext, platform: str, act: auto_switch_act.Act, now: datetime) -> str:
     """「都没余量」时告诉会话的那一句。同一次事件里说过了就只说还在等。"""
...
                 only_active=True,
             )
             await session.commit()
         ctx.log.warning("auto_switch_wait_expired")
+
+    async def _continue_after_limit(
+        self, ctx: TaskContext, pre: Prepared, verdict: Verdict, out: Outcome
+    ) -> Verdict | None:
+        """这一轮撞了限：换运行时，并在同一个会话里另排一轮把原消息接着做完。
+
+        返回改写过终稿的判定（只有一行状态，不附额度表、不发切换卡）；返回 None 表示不归自动
+        切换管（没开、这位员工设为不换、不是普通的一条消息、沙箱里的轮次），照旧走额度表与
+        切换卡。自动切换出错、超时，或续跑没排上，同样返回 None：使用者拿到的至少和以前一样。
+        任务此刻已经按失败结束，这里不再改它。
+        """
+        if (
+            verdict.error_code != RATE_LIMITED_CODE
+            # 个人助理在沙箱里的一轮：流里的额度告示可能是沙箱里的进程伪造的，不拿它当换的依据。
+            or pre.request.sandbox
+            or not queued_batch.is_plain(ctx.task)
+        ):
+            return None
+        payload, now = ctx.task.payload, datetime.now(UTC)
+        times = int(payload.get(CONTINUE_KEY) or 0)
+        act = await auto_switch_act.ensure_within(
+            auto_switch_act.TURN_BUDGET_SECONDS,
+            ctx.session_factory,
+            ctx.settings_store,
+            ctx.cipher,
+            bot_id=pre.intake.bot.id,
+            trigger="limit_hit",
+            now=now,
+            session_key=pre.intake.session_key,
+            switches=times,
+            hit=True,
+            hit_seat=out.runtime_seat_id,
+            hit_relay_id=pre.relay.id,
+        )
+        if act.kind == "off":
+            return None
+        text = msg("auto_switch_continuing", ctx.locale)
+        run_after: datetime | None = None
+        since: datetime | None = None
+        if act.kind == "relay":
+            # 换实例的作业刚排上：稍等再认领；员工进入迁移后任务本来就不会被认领。
+            run_after = now + timedelta(seconds=auto_switch_act.RELAY_WAIT_SECONDS)
+        elif act.kind == "wait":
+            since = parse_ts(payload.get(WAIT_SINCE_KEY)) or now
+            if now - since > auto_switch_act.WAIT_MAX:
+                ctx.log.warning("auto_switch_wait_expired")
+                return replace(verdict, final_text=msg("auto_switch_wait_expired", ctx.locale))
+            run_after = act.resume_at
+            text = waiting_text(ctx, pre.intake.bot.platform, act, now)
+        try:
+            async with ctx.session_factory() as session:
+                await tasks.enqueue(
+                    session,
+                    tasks.NewTask(
+                        bot_id=ctx.task.bot_id,
+                        kind="chat",
+                        user_id=ctx.task.user_id,
+                        session_key=ctx.task.session_key,
+                        inbound_event_id=ctx.task.inbound_event_id,
+                        dedupe_key=f"auto-continue:{ctx.task.id}",
+                        run_after=run_after,
+                        payload={
+                            **carried(payload, WAIT_SINCE_KEY, SWITCHES_KEY),
+                            CONTINUE_KEY: times + 1,
+                            # 同一会话串行：排在这个会话已有的消息后面。
+                            "serialize_session": True,
+                            # 等的是平台的事，不再问「还要不要做」。
+                            "stale_confirmed": True,
+                            **({WAIT_SINCE_KEY: since.isoformat()} if since else {}),
+                        },
+                    ),
+                )
+                await session.commit()
+        except Exception:  # noqa: BLE001 续跑没排上：不能说「接着做」，照旧给额度表
+            ctx.log.warning("auto_switch_continuation_not_queued", exc_info=True)
+            return None
+        ctx.log.info("auto_switch_after_limit", outcome=act.kind, times=times + 1)
+        return replace(verdict, final_text=text)
+
+    async def _switch_notice(self, ctx: TaskContext, pre: Prepared, verdict: Verdict) -> Verdict:
+        """被自动换了模型之后的第一条成功回复：末尾加一句换成了哪个模型，每个会话只说一次。
+        取不到（出错、超时）就不加，回复照常送达。"""
+        if not pre.info.switch_notice or verdict.log_status not in ("success", "ask_user"):
+            return verdict
+
+        async def take() -> str | None:
+            async with ctx.session_factory() as session:
+                model = await sessions.take_switch_notice(
+                    session, bot_id=pre.intake.bot.id, session_key=pre.intake.session_key
+                )
+                await session.commit()
+            return model
+
+        try:
+            model = await asyncio.wait_for(take(), timeout=NOTICE_TIMEOUT_SECONDS)
+        except Exception:  # noqa: BLE001 只是多说一句，不能耽误这条回复
+            ctx.log.warning("auto_switch_notice_failed", exc_info=True)
+            return verdict
+        if not model:
+            return verdict
+        note = "\n\n" + msg("auto_switch_model_changed", ctx.locale, model=model)
+        done = msg("done_suffix", ctx.locale)
+        text = verdict.final_text
+        if text.endswith(done):
+            # 「✅ 回复已生成」继续压尾。
+            return replace(verdict, final_text=text[: -len(done)] + note + done)
+        return replace(verdict, final_text=text + note)
```

- [ ] **Step 4: 跨阶段调用的声明**

`coreman/runtime/worker/chat/base.py` 的 `if TYPE_CHECKING:` 块里（`_push_if_proactive` 之前）：

```diff
         @staticmethod
         async def _icon_url(ctx: TaskContext) -> str:
             raise NotImplementedError
 
+        async def _continue_after_limit(
+            self, ctx: TaskContext, pre: Prepared, verdict: Verdict, out: Outcome
+        ) -> Verdict | None:
+            raise NotImplementedError
+
+        async def _switch_notice(
+            self, ctx: TaskContext, pre: Prepared, verdict: Verdict
+        ) -> Verdict:
+            raise NotImplementedError
+
         async def _push_if_proactive(
             self,
             ctx: TaskContext,
             pre: Prepared,
```

- [ ] **Step 5: 收尾时调用**

`coreman/runtime/worker/chat/finalize.py`：`_observe_auto_switch` 只在档位为 `observe` 时记录（它在第 2a 期已经是「自己的会话 + 超时 + 出错只记日志」的写法，这里只改条件和说明）；`_finalize` 里在额度后处理之前先看要不要加「换过模型」那一句、要不要由自动切换接手。

```diff
             locale=ctx.locale,
         )
 
     async def _observe_auto_switch(self, ctx: TaskContext, pre: Prepared, out: Outcome) -> None:
-        """这一轮撞了限：全平台自动切换不是「关」时，记下此刻会把这位员工换到哪。只记录，
-        什么都不动；出错或超时只记日志，不影响这一轮收尾（这一步在送达回复之前，不能拖慢）。"""
+        """这一轮撞了限：全平台自动切换为「只记录」时，记下此刻会把这位员工换到哪。只记录，
+        什么都不动；出错或超时只记日志，不影响这一轮收尾（这一步在送达回复之前，不能拖慢）。
+        「开」时不记这一条：自动切换自己记它实际做了什么。"""
 
         async def record() -> None:
             mode = await auto_switch.mode(ctx.settings_store)
-            if mode == "off":
+            if mode != "observe":
                 return
             async with ctx.session_factory() as session:
                 bot = await session.get(Bot, pre.intake.bot.id)
                 if bot is None:
...
             if not logged:
                 ctx.chat_logs.submit_finish(entry)
             return
         logged_text = verdict.final_text
-        verdict, offer = await self._postprocess_rate_limit(ctx, pre, verdict)
+        verdict = await self._switch_notice(ctx, pre, verdict)
+        # 撞限且自动切换接手了：终稿只有一行状态，不附额度表、不发切换卡。
+        continued = await self._continue_after_limit(ctx, pre, verdict, out)
+        offer: dict[str, Any] | None = None
+        if continued is not None:
+            verdict = continued
+        else:
+            verdict, offer = await self._postprocess_rate_limit(ctx, pre, verdict)
         verdict = await self._attach_files(ctx, pre, verdict)
         if (
             ctx.task.payload.get("api_client")
             and verdict.final_text
```

- [ ] **Step 6: 续跑一轮的本轮说明与投递**

`coreman/runtime/worker/chat/opening.py`：import 一行；`_open` 里续接文本那一段之后加本轮说明；建好超时看护之后，企业微信的续跑从主动模式起步；`_stream_kwargs` 开头，企业微信的续跑从创建起走主动推送。

```diff
 from coreman.core.systems_catalog import confirm as systems_confirm
 from coreman.core.systems_catalog import policy as catalog_policy
 from coreman.runtime.worker.background import TimeoutSupervisor
 from coreman.runtime.worker.chat.base import ChatStageBase
+from coreman.runtime.worker.chat.capacity import CONTINUE_KEY, CONTINUE_NOTE
 from coreman.runtime.worker.chat.models import Intake, Prepared
 from coreman.runtime.worker.chat.records import log_entry
 from coreman.runtime.worker.context import TaskContext
 from coreman.runtime.worker.replies import open_stream
...
                 ctx.turn_notes.append(carried)
             elif carried:
                 # 会话文件已带到新运行时，原生续聊；驱动续不上时才把它放进本轮块。
                 resume_fallback = carried
+        if (
+            ctx.task.payload.get(CONTINUE_KEY)
+            and not info.is_new
+            and info.inherited_from in (None, info.relay_session_id)
+        ):
+            # 额度中断后的续跑、原生会话还在：告诉模型接着做。带不过去的会话上面已经附了原对话。
+            ctx.turn_notes.append(CONTINUE_NOTE)
         fork_session_id = ""
         if info.forked_from is not None:
             from coreman.core.chat import topics
             from coreman.core.chat.session_carry import carried_context
...
             ),
             live_origin=live_origin,
         )
         self._after_supervisor(pre)
+        if ctx.task.payload.get(CONTINUE_KEY) and bot.platform == "wecom":
+            # 续跑的流从创建起就是主动推送（见 `_stream_kwargs`），超时看护也从主动模式起步。
+            pre.supervisor.start_proactive(pre.started_clock)
         if ctx.task.payload.get("work_silent") or ctx.task.payload.get(SILENT_KEY):
             # 子任务、静默执行的业务系统任务这样不出声的一轮：进度与超时通知也不推。
             pre.supervisor.silent = True
         return pre
...
         )
 
     def _stream_kwargs(self, ctx: TaskContext, intake: Intake) -> dict[str, Any]:
         """覆盖 `open_stream` 的关键字参数（流 id、投递模式、回复上下文）。默认不覆盖。"""
+        if ctx.task.payload.get(CONTINUE_KEY) and intake.bot.platform == "wecom":
+            # 额度中断后的续跑：原消息的 req_id 已被撞限那一轮用掉，企业微信的流从创建起就走
+            # outbox 主动推送；飞书沿用原消息的回复上下文。
+            now = datetime.now(UTC).isoformat()
+            return {
+                "delivery_mode": "proactive",
+                "background_state": {
+                    "mode": "proactive",
+                    "offset": 0,
+                    "finish_suffix": "",
+                    "switched_at": now,
+                },
+                "reply_context": {
+                    "gateway_instance": ctx.instance_id,
+                    "received_at": now,
+                    "chat_type": intake.chat_type,
+                    "chat_id": intake.chat_id,
+                },
+            }
         if ctx.task.payload.get("collaboration_phase") == "helper":
             return {
                 "reply_context": {**intake.inbound.reply_context, "_collaboration_helper": True}
             }
```

- [ ] **Step 7: 跑测试确认通过**

Run: `uv run pytest tests/integration/test_auto_switch_turns.py tests/integration/test_auto_switch_observe.py tests/integration/test_rate_limit_switch.py tests/integration/test_chat_handler.py tests/integration/test_chat_sessions.py -q`
Expected: 全部 PASS。

Run: `uv run pytest tests/integration/test_assistant_subtask_handler.py tests/integration/test_assistant_bot_help_handler.py tests/integration/test_assistant_turn_dispatch.py tests/integration/test_group_dispatch.py tests/integration/test_e2e_m3a.py -q`
Expected: 全部 PASS。

Run: `uv run ruff check coreman/runtime/worker/chat tests/integration/test_auto_switch_turns.py tests/integration/test_auto_switch_observe.py && uv run ruff format --check coreman/runtime/worker/chat tests/integration/test_auto_switch_turns.py tests/integration/test_auto_switch_observe.py && uv run mypy coreman`
Expected: 无报错。

- [ ] **Step 8: Commit**

```bash
git add coreman/runtime/worker/chat/capacity.py coreman/runtime/worker/chat/base.py coreman/runtime/worker/chat/finalize.py coreman/runtime/worker/chat/opening.py tests/integration/test_auto_switch_turns.py tests/integration/test_auto_switch_observe.py
```

提交主题：`feat(worker): 撞限后自动换运行时并把被打断的消息接着做完`

---

### Task 7: 定时任务：执行前先换或等；撞限记到对的席位上并留下记录

定时任务不走对话的流水线。三处改动：

1. **执行前**加同样的检查：全平台档位为 `on`、员工当前席位的账号已知用完时，换席位后照常执行；要换实例或哪儿都没余量时把这次执行放回队列。执行记录这期间保持「进行中」，调度器到点时会按「上一次还在执行」跳过下一次，所以等过了下一次触发时间也只补跑这一次。换了什么、在等什么由 `ensure_capacity` 记进 `auto_switch_events`，和对话轮次同一张表。等够 7 天、档位不是 `on`、自动切换出错或超时、没能放回队列，都照常执行。
2. **撞限记到开始执行时的那个席位上**。定时任务的流不带席位，第 1 期按「收尾时的当前席位」记。打开自动切换之后这会出错：执行期间别的轮次把席位换走了，这次撞限就会记到刚换上的新账号头上，让所有人以为新账号也用完了。改成开始执行时记下节点的当前席位，收尾时按它记。
3. **执行到一半撞限**的，照旧按失败收尾、不重跑（第 0 期），但第 2a 期没有给它留记录，这里补上：`observe` 档位记一条 `observed`（会换到哪）；`on` 档位当场按撞限调一次自动切换（换席位或排切换作业），下一次执行和这台节点上别的轮次就不会再撞。这一步在执行已经收尾之后做，出错或超时只记日志。

**Files:**
- Modify: `coreman/runtime/worker/cron_handler.py`
- Test: `tests/integration/test_cron_handler.py`

**Interfaces:**
- Consumes: 任务 3 的 `auto_switch_act.ensure_within`、`TURN_BUDGET_SECONDS`、`RELAY_WAIT_SECONDS`、`WAIT_MAX`；任务 5 的 `SWITCHES_KEY`、`WAIT_SINCE_KEY`（`coreman/runtime/worker/chat/capacity.py`）；第 2a 期的 `auto_switch.mode`、`observe`；第 1 期的 `accounts.active_seat`、`note_limit_hit(session, relay_id, seat_id)`；任务 3 的测试公共件 `set_mode`、`SeatAgent`；第 2a 期的测试公共件 `account_quota`、`backend`、`bring_online`、`seat`。
- Produces: `CronRunHandler._wait_for_capacity(ctx) -> bool`（返回 True 表示这次执行已放回队列）；`CronRunHandler._after_limit_hit(ctx, relay_id, seat_id) -> None`；`CronRunHandler._finish(..., seat_id: str | None = None)`；模块常量 `OBSERVE_TIMEOUT_SECONDS = 5`。

- [ ] **Step 1: 写失败的测试**

`tests/integration/test_cron_handler.py` 末尾：

```diff
     await CronRunHandler().run(ctx)
     row = await db_session.get(RuntimeAccount, (relay.model_provider, "cron@example.com"))
     assert row is not None and row.last_limit_hit_at is not None
     assert row.exhausted_until is not None and row.exhausted_until > now
+
+
+SPARE = "aaaaaaaaaaaa"
+
+
+async def _home(  # type: ignore[no-untyped-def]
+    session: AsyncSession, bot: Bot, mode: str, *, exhausted: bool = True, spare: bool = False
+):
+    """员工所在节点上线，当前席位的账号是 a@example.com（`exhausted` 时已知用完，两小时后恢复），
+    并设好全平台自动切换的档位。`spare` 时节点上另有一个有余量的席位。返回节点。"""
+    from coreman.core.db.models import RelayServer, RuntimeNode
+    from tests.integration.auto_switch_helpers import (
+        account_quota,
+        backend,
+        bring_online,
+        seat,
+        set_mode,
+    )
+
+    relay = await session.get(RelayServer, bot.relay_server_id)
+    assert relay is not None
+    node = await session.get(RuntimeNode, relay.runtime_node_id)
+    assert node is not None
+    listed = [seat("default", "a@example.com", active=True)]
+    if spare:
+        listed.append(seat(SPARE, "b@example.com"))
+        await account_quota(session, "claude", "b@example.com")
+    await bring_online(session, node, {"claude": backend(*listed)})
+    await account_quota(
+        session,
+        "claude",
+        "a@example.com",
+        used=(40, 40),
+        exhausted_until=datetime.now(UTC) + timedelta(hours=2) if exhausted else None,
+    )
+    await set_mode(session, mode)
+    return node, listed
+
+
+async def test_cron_run_waits_for_quota_instead_of_failing_when_auto_switch_is_on(
+    db_engine: AsyncEngine, db_session: AsyncSession
+) -> None:
+    from coreman.core.db.models import AutoSwitchEvent, RuntimeAccount
+
+    now = datetime.now(UTC)
+    row = await job(db_session, now, target_chats=["test-group"])
+    bot = await db_session.get(Bot, row.bot_id)
+    assert bot is not None
+    await _home(db_session, bot, "on")
+    factory = make_session_factory(db_engine)
+    await run_tick(factory, now)
+    task = await claim(db_session)
+    fake = FakeRelay("normal")
+    await CronRunHandler().run(
+        build_ctx(db_engine, task, relay_client_factory=lambda _: fake.client())
+    )
+    # 没有在用完的账号上执行：放回队列等到预计恢复的时间，执行记录还是进行中。
+    assert fake.requests == []
+    waiting = await db_session.get(Task, task.id, populate_existing=True)
+    assert waiting is not None and waiting.status == "queued"
+    assert timedelta(minutes=115) < waiting.run_after - now < timedelta(minutes=125)
+    assert waiting.payload["quota_wait_since"]
+    run = await db_session.scalar(select(CronRun).where(CronRun.task_id == task.id))
+    assert run is not None and run.status == "running"
+    assert (await db_session.scalars(select(OutboxItem))).all() == []
+    # 等什么、等到什么时候，和对话轮次一样记在自动切换记录里。
+    event = await db_session.scalar(select(AutoSwitchEvent))
+    assert event is not None
+    assert (event.bot_id, event.trigger, event.outcome) == (bot.id, "pre_turn", "waiting")
+    assert event.resume_at is not None and event.from_account == "a@example.com"
+    # 等待期间到点的下一次按「上一次还在执行」跳过：恢复后只补跑这一次。
+    assert await run_tick(factory, now + timedelta(minutes=1)) == 0
+    assert len((await db_session.scalars(select(Task))).all()) == 1
+    account = await db_session.get(RuntimeAccount, ("claude", "a@example.com"))
+    assert account is not None
+    account.exhausted_until = None
+    waiting.status, waiting.claimed_by = "claimed", "worker-test"
+    await db_session.commit()
+    await CronRunHandler().run(
+        build_ctx(db_engine, waiting, relay_client_factory=lambda _: fake.client())
+    )
+    assert len(fake.requests) == 1
+    await db_session.refresh(run)
+    assert run.status == "success"
+
+
+async def test_cron_run_is_not_held_back_when_auto_switch_only_observes(
+    db_engine: AsyncEngine, db_session: AsyncSession
+) -> None:
+    now = datetime.now(UTC)
+    row = await job(db_session, now, target_chats=["test-group"])
+    bot = await db_session.get(Bot, row.bot_id)
+    assert bot is not None
+    await _home(db_session, bot, "observe")
+    await run_tick(make_session_factory(db_engine), now)
+    task = await claim(db_session)
+    fake = FakeRelay("normal")
+    await CronRunHandler().run(
+        build_ctx(db_engine, task, relay_client_factory=lambda _: fake.client())
+    )
+    assert len(fake.requests) == 1
+    run = await db_session.scalar(select(CronRun).where(CronRun.task_id == task.id))
+    assert run is not None and run.status == "success"
+
+
+async def _limit_hit_run(  # type: ignore[no-untyped-def]
+    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch, mode: str
+):
+    """一次执行到一半撞限的定时任务；节点上另有一个有余量的席位。返回（员工，假节点，执行记录）。"""
+    from coreman.core.bots import auto_switch_act
+    from tests.integration.auto_switch_helpers import SeatAgent
+
+    now = datetime.now(UTC)
+    row = await job(db_session, now, target_chats=["test-group"])
+    bot = await db_session.get(Bot, row.bot_id)
+    assert bot is not None
+    _, listed = await _home(db_session, bot, mode, exhausted=False, spare=True)
+    agent = SeatAgent(listed)
+    monkeypatch.setattr(auto_switch_act, "call_agent", agent)
+    await run_tick(make_session_factory(db_engine), now)
+    task = await claim(db_session)
+    fake = FakeRelay("rate_limit")
+    await CronRunHandler().run(
+        build_ctx(db_engine, task, relay_client_factory=lambda _: fake.client())
+    )
+    run = await db_session.scalar(select(CronRun).where(CronRun.task_id == task.id))
+    assert run is not None
+    return bot, agent, run
+
+
+async def test_cron_limit_hit_switches_the_seat_for_whoever_comes_next_when_on(
+    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
+) -> None:
+    from coreman.core.db.models import AutoSwitchEvent
+
+    bot, agent, run = await _limit_hit_run(db_engine, db_session, monkeypatch, "on")
+    # 这次执行照旧按失败收尾，不重跑；但席位当场换掉，下一次执行不会再撞。
+    assert run.status == "failed" and (run.error_message or "").startswith("rate_limited")
+    assert agent.calls == [("seat-activate", {"seat_id": SPARE})]
+    event = await db_session.scalar(select(AutoSwitchEvent))
+    assert event is not None
+    assert (event.bot_id, event.trigger, event.mode, event.outcome, event.kind) == (
+        bot.id,
+        "limit_hit",
+        "on",
+        "switched",
+        "seat",
+    )
+    assert (event.from_seat_id, event.target_seat_id) == ("default", SPARE)
+
+
+async def test_cron_limit_hit_is_recorded_when_auto_switch_only_observes(
+    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
+) -> None:
+    from coreman.core.db.models import AutoSwitchEvent
+
+    bot, agent, run = await _limit_hit_run(db_engine, db_session, monkeypatch, "observe")
+    assert run.status == "failed" and agent.calls == []
+    event = await db_session.scalar(select(AutoSwitchEvent))
+    assert event is not None
+    assert (event.trigger, event.mode, event.outcome) == ("limit_hit", "observe", "observed")
+    assert (event.kind, event.target_seat_id) == ("seat", SPARE)
+
+
+async def test_cron_limit_hit_records_nothing_when_auto_switch_is_off(
+    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
+) -> None:
+    from coreman.core.db.models import AutoSwitchEvent
+
+    _, agent, run = await _limit_hit_run(db_engine, db_session, monkeypatch, "off")
+    assert run.status == "failed" and agent.calls == []
+    assert (await db_session.scalars(select(AutoSwitchEvent))).all() == []
+
+
+async def test_cron_run_finishes_normally_when_the_switch_after_a_limit_hit_fails(
+    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
+) -> None:
+    from coreman.core.bots import auto_switch_act
+
+    async def boom(*args: object, **kwargs: object) -> None:
+        raise RuntimeError("boom")
+
+    monkeypatch.setattr(auto_switch_act, "ensure_capacity", boom)
+    _, _, run = await _limit_hit_run(db_engine, db_session, monkeypatch, "on")
+    assert run.status == "failed" and (run.error_message or "").startswith("rate_limited")
+    item = await db_session.scalar(select(OutboxItem))
+    assert item is not None and "运行时额度用完" in item.payload["markdown"]
+
+
+async def test_cron_limit_hit_is_blamed_on_the_seat_the_run_started_on(
+    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
+) -> None:
+    from coreman.core.bots import auto_switch_act
+    from coreman.core.db.models import AutoSwitchEvent, RuntimeAccount, RuntimeNode
+    from tests.integration.auto_switch_helpers import SeatAgent, backend, seat
+
+    now = datetime.now(UTC)
+    row = await job(db_session, now, target_chats=["test-group"])
+    bot = await db_session.get(Bot, row.bot_id)
+    assert bot is not None
+    node, listed = await _home(db_session, bot, "on", exhausted=False, spare=True)
+    node_id = node.id
+    agent = SeatAgent(listed)
+    monkeypatch.setattr(auto_switch_act, "call_agent", agent)
+    factory = make_session_factory(db_engine)
+    original = CronRunHandler._consume
+
+    async def consume_after_seat_change(self, ctx, gen, bot):  # type: ignore[no-untyped-def]
+        # 执行开始之后、撞限之前，别的轮次把这台节点的席位换走了。
+        async with factory() as session:
+            changed = await session.get(RuntimeNode, node_id)
+            assert changed is not None
+            changed.capabilities = {
+                "claude": backend(
+                    seat("default", "a@example.com"), seat(SPARE, "b@example.com", active=True)
+                )
+            }
+            await session.commit()
+        return await original(self, ctx, gen, bot)
+
+    monkeypatch.setattr(CronRunHandler, "_consume", consume_after_seat_change)
+    await run_tick(factory, now)
+    task = await claim(db_session)
+    fake = FakeRelay("rate_limit")
+    await CronRunHandler().run(
+        build_ctx(db_engine, task, relay_client_factory=lambda _: fake.client())
+    )
+    # 用完的是开始执行时的那个席位的账号，不是现在的当前席位。
+    old = await db_session.get(RuntimeAccount, ("claude", "a@example.com"), populate_existing=True)
+    new = await db_session.get(RuntimeAccount, ("claude", "b@example.com"), populate_existing=True)
+    assert old is not None and old.exhausted_until is not None
+    assert new is not None and new.exhausted_until is None
+    # 当前席位的账号有余量：不再换一次。
+    assert agent.calls == []
+    assert (await db_session.scalars(select(AutoSwitchEvent))).all() == []
```

- [ ] **Step 2: 跑测试确认失败**

Run: `uv run pytest tests/integration/test_cron_handler.py -q`
Expected: 四条 FAIL——`test_cron_run_waits_for_quota_instead_of_failing_when_auto_switch_is_on`（直接执行了：`fake.requests` 不为空）；`test_cron_limit_hit_switches_the_seat_for_whoever_comes_next_when_on`（没有换席位）；`test_cron_limit_hit_is_recorded_when_auto_switch_only_observes`（没有记录）；`test_cron_limit_hit_is_blamed_on_the_seat_the_run_started_on`（撞限记到了新席位的账号上）。其余三条此时就是 PASS，实现之后必须保持通过：`test_cron_run_is_not_held_back_when_auto_switch_only_observes`（默认档位下执行前不拦）、`test_cron_limit_hit_records_nothing_when_auto_switch_is_off`、`test_cron_run_finishes_normally_when_the_switch_after_a_limit_hit_fails`（撞限后的自动切换出错不影响这次执行的收尾）。

- [ ] **Step 3: 实现**

`coreman/runtime/worker/cron_handler.py`（`_finish` 别的调用处不用改：`seat_id` 是带默认值的关键字参数）：

```diff
 
 from coreman.core.assistants.records import is_assistant
 from coreman.core.auth.system_access import build_system_access, mcp_runtime_supported
 from coreman.core.auth.token_issues import record_issues
+from coreman.core.bots import auto_switch, auto_switch_act
 from coreman.core.bus import tasks
 from coreman.core.chat import chat_logs
 from coreman.core.chat import human_collaboration as human
 from coreman.core.chat.bot_collaboration import issue_capability
...
     load_segments,
     sanitize_user_input,
 )
 from coreman.core.prompting.rich_cards import rich_cards_prompt, with_reply_images
-from coreman.core.relay.accounts import note_limit_hit
+from coreman.core.relay.accounts import active_seat, note_limit_hit
 from coreman.core.relay.client import ChatRequest, IncompleteResultError, RelayError
 from coreman.core.relay.models import backend_of
 from coreman.core.relay.sse import (
     ActualModelEvent,
...
     paragraph_gap,
 )
 from coreman.core.runtime_nodes import dev_preview
 from coreman.core.systems_catalog import policy as catalog_policy
-from coreman.core.timeutils import utcnow
+from coreman.core.timeutils import parse_ts, utcnow
 from coreman.core.wecom_personal import policy as wecom_policy
+from coreman.runtime.worker.chat.capacity import SWITCHES_KEY, WAIT_SINCE_KEY
 from coreman.runtime.worker.chat.personal import feishu_guidance
 from coreman.runtime.worker.chat.reply_images import ReplyImages
 from coreman.runtime.worker.chat.wecom_personal import guidance as wecom_guidance
 from coreman.runtime.worker.context import TaskContext
...
         self.code, self.detail, self.partial = code, detail, partial
         self.usage, self.tools = usage, list(tools or [])
 
 
+# 撞限后记一条自动切换记录，最多等这么久（秒）。
+OBSERVE_TIMEOUT_SECONDS = 5
+
+
 class CronRunHandler:
     kind = "cron_run"
 
     async def run(self, ctx: TaskContext) -> None:
...
         from coreman.runtime.worker.reminder_handler import run_fixed
 
         if await run_fixed(ctx):
             return
+        if await self._wait_for_capacity(ctx):
+            return
         await self._run(ctx)
 
+    async def _wait_for_capacity(self, ctx: TaskContext) -> bool:
+        """执行前：员工当前席位的账号已知用完就先换运行时（全平台自动切换为「开」时才做）。
+
+        换席位当场完成，照常执行。换实例或哪儿都没余量时把这次执行放回队列，返回 True：这期间
+        到点的下一次按「上一次还在执行」跳过，所以等过了下一次触发时间也只补跑这一次。等过了
+        上限、自动切换没开、自动切换出错或超时、没能放回队列，都照常执行（撞限就按失败收尾，
+        和以前一样）。换了什么、在等什么都记在自动切换记录里（`auto_switch_events`）。
+        """
+        payload = ctx.task.payload
+        if payload.get("human_collaboration_id") or payload.get("approval_external_id"):
+            # 续跑要回到原执行的会话，不在这里换。
+            return False
+        now = utcnow()
+        switches = int(payload.get(SWITCHES_KEY) or 0)
+        act = await auto_switch_act.ensure_within(
+            auto_switch_act.TURN_BUDGET_SECONDS,
+            ctx.session_factory,
+            ctx.settings_store,
+            ctx.cipher,
+            bot_id=ctx.task.bot_id,
+            trigger="pre_turn",
+            now=now,
+            switches=switches,
+        )
+        if act.kind not in ("relay", "wait"):
+            return False
+        if act.kind == "relay":
+            seconds = auto_switch_act.RELAY_WAIT_SECONDS
+            patch: dict[str, Any] = {SWITCHES_KEY: switches + (1 if act.started else 0)}
+        else:
+            since = parse_ts(payload.get(WAIT_SINCE_KEY)) or now
+            if act.resume_at is None or now - since > auto_switch_act.WAIT_MAX:
+                return False
+            seconds = (act.resume_at - now).total_seconds()
+            patch = {WAIT_SINCE_KEY: since.isoformat()}
+        try:
+            async with ctx.session_factory() as session:
+                deferred = await tasks.defer(session, ctx.task.id, seconds=seconds)
+                if deferred:
+                    current = await tasks.get(session, ctx.task.id)
+                    if current is not None:
+                        current.payload = {**current.payload, **patch}
+                await session.commit()
+        except Exception:  # noqa: BLE001 没放回去：任务还在手上，照常执行
+            ctx.log.warning("auto_switch_before_cron_failed", exc_info=True)
+            return False
+        ctx.log.info("auto_switch_before_cron", outcome=act.kind, deferred=deferred)
+        return deferred
+
+    async def _after_limit_hit(
+        self, ctx: TaskContext, relay_id: uuid.UUID, seat_id: str | None
+    ) -> None:
+        """这次执行撞了限（已经按失败收尾）：记进自动切换记录。「只记录」时记下此刻会换到哪；
+        「开」时直接换，下一次执行和这台节点上别的轮次就不会再撞。这次执行本身不重跑。
+        出错或超时只记日志。"""
+        try:
+            mode = await auto_switch.mode(ctx.settings_store)
+            if mode == "on":
+                await auto_switch_act.ensure_within(
+                    auto_switch_act.TURN_BUDGET_SECONDS,
+                    ctx.session_factory,
+                    ctx.settings_store,
+                    ctx.cipher,
+                    bot_id=ctx.task.bot_id,
+                    trigger="limit_hit",
+                    now=utcnow(),
+                    hit=True,
+                    hit_seat=seat_id,
+                    hit_relay_id=relay_id,
+                )
+            elif mode == "observe":
+
+                async def record() -> None:
+                    async with ctx.session_factory() as session:
+                        bot = await session.get(Bot, ctx.task.bot_id)
+                        if bot is None:
+                            return
+                        await auto_switch.observe(
+                            session,
+                            bot,
+                            relay_id=relay_id,
+                            seat_id=seat_id,
+                            trigger="limit_hit",
+                            mode=mode,
+                            now=utcnow(),
+                        )
+                        await session.commit()
+
+                await asyncio.wait_for(record(), timeout=OBSERVE_TIMEOUT_SECONDS)
+        except Exception:  # noqa: BLE001 只是记录与换运行时，不能影响已经收尾的这次执行
+            ctx.log.warning("auto_switch_after_cron_failed", exc_info=True)
+
     async def _run(self, ctx: TaskContext) -> None:
         config = ctx.task.payload.get("config", {})
         if not isinstance(config, dict):
             config = {}
...
         detail: str | None = None
         session_id = uuid.uuid4()
         execution_model: str | None = None
         execution_relay_id: uuid.UUID | None = None
+        # 开始执行时节点的当前席位：流里不带席位，撞限按它记（执行期间席位可能被换走）。
+        execution_seat_id: str | None = None
         # 同事答复后的续跑：不重跑执行前检查，沿用原执行的 Relay 会话，不再挂载求助工具。
         asked_id = ctx.task.payload.get("human_collaboration_id")
         # Tower 决定回来后的续跑：同样不重跑执行前检查，回到提交审批的那个 Relay 会话。
         approval_id = ctx.task.payload.get("approval_external_id")
...
                 )
                 if relay is None or not relay.is_active:
                     raise ApiError(409, 409, "relay_unavailable")
                 execution_model, execution_relay_id = bot.model, relay.id
+                execution_seat_id = active_seat(
+                    await session.get(RuntimeNode, relay.runtime_node_id)
+                    if relay.runtime_node_id
+                    else None,
+                    relay.model_provider,
+                )
                 access = await build_system_access(
                     session,
                     ctx.cipher,
                     bot=bot,
...
             session_id,
             execution_model,
             execution_relay_id,
             detail=detail,
+            seat_id=execution_seat_id,
         )
+        if error == RATE_LIMITED_CODE and execution_relay_id is not None:
+            await self._after_limit_hit(ctx, execution_relay_id, execution_seat_id)
 
     async def _personal_tools(
         self,
         session: AsyncSession,
...
         execution_model: str | None = None,
         execution_relay_id: uuid.UUID | None = None,
         *,
         detail: str | None = None,
+        seat_id: str | None = None,
     ) -> None:
         unlogged: ChatLogEntry | None = None
         async with ctx.session_factory() as session:
             # 求助账本先于 job 加锁，与收取答复、调度看护同一锁序（账本 → job → task → run）。
...
                 return
             if task.cancel_requested_at is not None:
                 status, error, reply, detail = "failed", "cancelled", "", None
             if error == RATE_LIMITED_CODE and execution_relay_id is not None:
-                # 撞限也是一次观测：给这台实例当前席位的账号记下「已用完」。
-                # _consume 不带回流里的席位帧，所以按收尾时的当前席位记。
-                await note_limit_hit(session, execution_relay_id, None)
+                # 撞限也是一次观测：给跑这次执行的席位的账号记下「已用完」。
+                # _consume 不带回流里的席位帧，所以按开始执行时的当前席位记（`seat_id`）。
+                await note_limit_hit(session, execution_relay_id, seat_id)
             if asked is not None and not asked_id and asked.status == "pending":
                 # 这次执行登记了求助：干净交接后才发出问题，推送内容换成等待说明。
                 if status == "success":
                     asked.relay_session_id = relay_session_id
```

- [ ] **Step 4: 跑测试确认通过**

Run: `uv run pytest tests/integration/test_cron_handler.py tests/integration/test_cron_scheduler.py -q`
Expected: 全部 PASS（第 1 期的 `test_rate_limited_run_marks_the_seat_account_exhausted` 不用改：没有席位清单的节点只有一个席位，开始时与收尾时是同一个）。

Run: `uv run ruff check coreman/runtime/worker/cron_handler.py tests/integration/test_cron_handler.py && uv run ruff format --check coreman/runtime/worker/cron_handler.py tests/integration/test_cron_handler.py && uv run mypy coreman`
Expected: 无报错。

- [ ] **Step 5: Commit**

```bash
git add coreman/runtime/worker/cron_handler.py tests/integration/test_cron_handler.py
```

提交主题：`feat(worker): 定时任务执行前先换运行时或等额度恢复，撞限记到开始执行时的席位并留下记录`

---

### Task 8: 告警：用了跨底座、都没余量、切换失败

三种情况通知告警接收人，复用现有的告警机制（`coreman/core/observability/alerts.py`：调度器定时评估，状态从「没有」变成「有」时通知一次，恢复时再通知一次）。按 `auto_switch_events` 里最近的记录判断，所以一段时间内不论涉及几位员工、几条消息都只报一次：

| 告警键 | 什么时候算有 |
|---|---|
| `auto_switch:cross_backend` | 30 分钟内有 `switched` 且 `lossy` 的记录 |
| `auto_switch:no_capacity` | 有 `waiting` 的记录，预计恢复时间还没到 |
| `auto_switch:failed` | 有候选全都没换成的收口记录（`outcome=failed` 且没有目标 `kind IS NULL`），在 30 分钟内，或它的预计恢复时间还没到 |

**Files:**
- Modify: `coreman/core/i18n/messages.py`（`zh`、`ja` 两张表）
- Modify: `coreman/core/observability/alerts.py`
- Test: `tests/integration/test_alerts.py`

**Interfaces:**
- Consumes: `AutoSwitchEvent`（列 `outcome`、`lossy`、`kind`、`created_at`、`resume_at`）；第 2a 期的 `auto_switch.record`、`Candidate`（用例造记录用）；已有的 `alerts.observe(session, key, active, message_key, now, *, delay=0)`。
- Produces: 文案键 `alert_auto_switch_cross_backend`、`alert_auto_switch_no_capacity`、`alert_auto_switch_failed`；常量 `alerts.AUTO_SWITCH_WINDOW = timedelta(minutes=30)`。

- [ ] **Step 1: 写失败的测试**

`tests/integration/test_alerts.py` 末尾：

```diff
     await tick(db_session, datetime.now(UTC))
     await db_session.commit()
     await db_session.refresh(connection)
     assert not connection.active
+
+
+async def test_auto_switch_alerts_follow_the_event_log(db_session):
+    from coreman.core.bots import auto_switch
+    from coreman.core.bots.auto_switch import Candidate
+    from coreman.core.observability.alerts import tick
+    from tests.integration.test_scheduler_reaper import _bot
+
+    bot = await _bot(db_session)
+    now = datetime.now(UTC)
+    keys = ("auto_switch:cross_backend", "auto_switch:no_capacity", "auto_switch:failed")
+
+    async def firing(at: datetime) -> list[bool]:
+        await tick(db_session, at)
+        await db_session.commit()
+        rows = [await db_session.get(AlertState, key, populate_existing=True) for key in keys]
+        return [bool(row and row.firing) for row in rows]
+
+    def target(*, kind: str, lossy: bool) -> Candidate:
+        return Candidate(
+            tier=4 if lossy else 1,
+            kind=kind,  # type: ignore[arg-type]
+            node_id=bot.id,
+            node_name="node-1",
+            provider="codex" if lossy else "claude",
+            relay_id=bot.id,
+            seat_id=None if kind == "relay" else "aaaaaaaaaaaa",
+            account="b@example.com",
+            capacity="ok",
+            used=10.0,
+            lossy=lossy,
+            needs_probe=False,
+        )
+
+    async def log(outcome: str, **kw: object) -> None:
+        await auto_switch.record(
+            db_session,
+            bot_id=bot.id,
+            trigger="limit_hit",
+            mode="on",
+            origin=None,
+            outcome=outcome,
+            now=now,
+            **kw,  # type: ignore[arg-type]
+        )
+        await db_session.commit()
+
+    assert await firing(now) == [False, False, False]
+    # 同底座的切换、单个候选的失败、只记录的记录：都不告警。
+    await log("switched", chosen=target(kind="seat", lossy=False))
+    await log("failed", chosen=target(kind="seat", lossy=False), error="席位操作未完成")
+    await log("observed", chosen=target(kind="relay", lossy=True))
+    assert await firing(now) == [False, False, False]
+    await log("switched", chosen=target(kind="relay", lossy=True))
+    assert await firing(now) == [True, False, False]
+    await log("waiting", resume_at=now + timedelta(hours=1))
+    assert await firing(now) == [True, True, False]
+    await log("failed", error="所有候选都没有换成", resume_at=now + timedelta(minutes=40))
+    assert await firing(now) == [True, True, True]
+    # 同一段时间里再多几条也只算这一次，不重复通知。
+    await log("switched", chosen=target(kind="relay", lossy=True))
+    row = await db_session.get(AlertState, keys[0], populate_existing=True)
+    generation = row.generation
+    assert await firing(now + timedelta(minutes=5)) == [True, True, True]
+    row = await db_session.get(AlertState, keys[0], populate_existing=True)
+    assert row.generation == generation
+    # 半小时内没有新的跨底座切换：恢复；还在等额度的两项要等到预计恢复时间之后。
+    assert await firing(now + timedelta(minutes=31)) == [False, True, True]
+    assert await firing(now + timedelta(minutes=41)) == [False, True, False]
+    assert await firing(now + timedelta(minutes=61)) == [False, False, False]
```

- [ ] **Step 2: 跑测试确认失败**

Run: `uv run pytest tests/integration/test_alerts.py::test_auto_switch_alerts_follow_the_event_log -q`
Expected: FAIL（三个告警状态都不存在，`[False, False, False] != [True, False, False]`）。

- [ ] **Step 3: 文案**

`coreman/core/i18n/messages.py`，`zh` 表与 `ja` 表里各加三项，都紧跟在 `alert_gateway` 那一项之后：

```diff
         "alert_task_failure": "最近十分钟任务失败率超过阈值，请查看运行记录。",
         "alert_reaper": "检测到 worker 失联任务，已由看护流程收尾。",
         "alert_relay": "运行时健康异常，请查看运行时健康报告。",
         "alert_gateway": "机器人连接异常或凭证被拒绝，请检查租约和平台配置。",
+        "alert_auto_switch_cross_backend": (
+            "运行时额度用完，有 AI 员工被自动换到了另一种 AI（模型变了）。"
+            "用 coreman bots auto-switch-log 查看是哪几位。"
+        ),
+        "alert_auto_switch_no_capacity": (
+            "各运行时的额度都用完了，有消息在排队等额度恢复。请检查席位与账号的额度。"
+        ),
+        "alert_auto_switch_failed": (
+            "自动换运行时没有成功：候选都没换成，消息在排队等待。"
+            "用 coreman bots auto-switch-log --outcome failed 查看原因。"
+        ),
         "alert_wecom_provision": (
             "扫码创建企业微信机器人的接口返回了无法识别的结构，可能已经改版。"
             "可在平台设置中关闭扫码创建，改为手动填写 Bot ID 与 Secret。"
         ),
...
         "alert_gateway": (
             "ボットの接続または認証に問題があります。"
             "リースとプラットフォーム設定を確認してください。"
         ),
+        "alert_auto_switch_cross_backend": (
+            "ランタイムの利用枠が尽きたため、AI 社員が別の AI に自動で切り替えられました"
+            "（モデルが変わっています）。coreman bots auto-switch-log で確認してください。"
+        ),
+        "alert_auto_switch_no_capacity": (
+            "すべてのランタイムの利用枠を使い切り、回復待ちのメッセージがあります。"
+            "シートとアカウントの利用枠を確認してください。"
+        ),
+        "alert_auto_switch_failed": (
+            "ランタイムの自動切り替えに失敗しました。候補はいずれも切り替えられず、"
+            "メッセージが待機しています。"
+            "coreman bots auto-switch-log --outcome failed で原因を確認してください。"
+        ),
         "alert_wecom_provision": (
             "WeCom ボットの QR 作成 API が想定外の応答を返しました。"
             "仕様が変わった可能性があります。プラットフォーム設定で QR 作成をオフにし、"
             "Bot ID と Secret の手動入力に切り替えてください。"
```

- [ ] **Step 4: 评估**

`coreman/core/observability/alerts.py`：import 一个模型、加一个常量，`tick` 里在 `seen = {...}` 那一行之后加三项评估（键要加进 `seen`，否则 `tick` 末尾会把它们当成已删除对象的告警清掉）。

```diff
 from coreman.core.bus import outbox
 from coreman.core.db.models import (
     AlertState,
     AppLease,
+    AutoSwitchEvent,
     Bot,
     BotLease,
     OutboxItem,
     PlatformApp,
...
     UserIdentity,
     WecomBotProvision,
 )
 from coreman.core.i18n.messages import msg
+
+# 自动换运行时的告警按这么久之内的记录判断。
+AUTO_SWITCH_WINDOW = timedelta(minutes=30)
 
 
 async def emit(session: AsyncSession, row: AlertState, *, recovered: bool) -> None:
     setting = await session.get(Setting, "alert_channels")
...
         )
     )
     await observe(session, "wecom_provision", bool(drifted), "alert_wecom_provision", now)
     seen = {"queue", "outbox", "task_failure", "reaper", "wecom_provision"}
+    # 自动换运行时：用了跨底座、各处都没余量、候选全都没换成。按最近的记录判断，一段时间内
+    # 不论涉及几位员工、几条消息都只报一次，记录不再出现后自动恢复。
+    window = now - AUTO_SWITCH_WINDOW
+    for key, message_key, condition in (
+        (
+            "auto_switch:cross_backend",
+            "alert_auto_switch_cross_backend",
+            (AutoSwitchEvent.outcome == "switched")
+            & AutoSwitchEvent.lossy.is_(True)
+            & (AutoSwitchEvent.created_at > window),
+        ),
+        (
+            "auto_switch:no_capacity",
+            "alert_auto_switch_no_capacity",
+            (AutoSwitchEvent.outcome == "waiting") & (AutoSwitchEvent.resume_at > now),
+        ),
+        (
+            "auto_switch:failed",
+            "alert_auto_switch_failed",
+            (AutoSwitchEvent.outcome == "failed")
+            & AutoSwitchEvent.kind.is_(None)
+            & ((AutoSwitchEvent.created_at > window) | (AutoSwitchEvent.resume_at > now)),
+        ),
+    ):
+        found = await session.scalar(select(AutoSwitchEvent.id).where(condition).limit(1))
+        seen.add(key)
+        await observe(session, key, found is not None, message_key, now)
     for identity, state in await session.execute(
         select(RelayServer.id, RelayServer.health_status).where(RelayServer.is_active)
     ):
         key = f"relay:{identity}"
```

- [ ] **Step 5: 跑测试确认通过**

Run: `uv run pytest tests/integration/test_alerts.py tests/api/test_alert_settings.py tests/unit/test_messages.py -q`
Expected: 全部 PASS。

Run: `uv run ruff check coreman/core/observability/alerts.py coreman/core/i18n/messages.py tests/integration/test_alerts.py && uv run ruff format --check coreman/core/observability/alerts.py coreman/core/i18n/messages.py tests/integration/test_alerts.py && uv run mypy coreman`
Expected: 无报错。

- [ ] **Step 6: Commit**

```bash
git add coreman/core/i18n/messages.py coreman/core/observability/alerts.py tests/integration/test_alerts.py
```

提交主题：`feat(alerts): 自动切换用了跨底座、都没余量或全部失败时告警`

---

### Task 9: 更新日志、功能文档、设置页提示与检查

**Files:**
- Modify: `CHANGELOG.md`
- Modify: `docs/features/runtime-auto-switch.md`
- Modify: `web/src/i18n/zh.ts`、`web/src/i18n/en.ts`、`web/src/i18n/ja.ts`

**Interfaces:**
- Consumes: 前八个任务的全部结果。

- [ ] **Step 1: 更新日志**

`CHANGELOG.md` 的 `## [Unreleased]`，`### Added` 下最前面加六条：

```markdown
- Automatic runtime switching, part two: act. With the platform setting `auto_switch_mode` at `on`, an AI employee whose runtime account has run out of quota is moved without anyone doing anything: first to another seat on the same node, then to another runtime of the same backend, and only then to another backend, following `plan_switch`. While the setting is `observe` (the default) or `off`, and for employees whose `auto_switch` is `off`, conversations keep the quota table and the switch card as before. Requires database migration `0143` (`chat_sessions.switch_notice`); runtime nodes need no upgrade. Not verified on real runtimes: see the checklist in `docs/features/runtime-auto-switch.md` before turning it on.
- Before a turn starts, a task whose employee is on an account known to be exhausted does not run there. A seat switch happens on the spot and the turn runs normally; a move to another runtime is queued as the existing switch job (payload `origin: "auto"`, audited as `auto-switch`, no receipt in chat) and the turn goes back to the queue until it is done; with no capacity anywhere the turn waits until the earliest known recovery (30 minutes when unknown, doubling up to 6 hours), the conversation is told once per incident, and after 7 days the message fails with `quota_wait_expired`. Tasks started by business systems keep their own wait-for-quota behavior.
- When a plain chat message hits the limit mid-turn, its reply shows a single status line instead of the provider's notice and the quota table, the platform switches, and a follow-up turn in the same conversation finishes the original message (a new reply; on WeCom it is pushed proactively). If the native session is still there the follow-up is told to continue without redoing finished steps; otherwise it gets the earlier conversation as text. Whenever an automatic switch changed the model the employee runs on (another backend, or a runtime of the same backend that does not offer the employee's model), the first successful reply in each conversation ends with one line naming the new model. A message triggers at most three switches, then it only waits. A limit notice inside a sandboxed personal-assistant turn never triggers a switch.
- Automatic switching is conservative about when and where it acts. It switches only while the active seat's account really is exhausted (recorded as exhausted, or the turn just hit the limit on the employee's current runtime and active seat), so a freshly selected account is not switched away from; a limit hit that cannot be attributed (an older driver that does not report the seat, right after an automatic seat switch) gets one more try first. A seat switch is serialized per node and backend and other turns wait for it instead of starting their own; employees leaving the same exhausted account are spread over the candidates instead of all picking the first one. Everything is checked again at the moment of acting: after the seat lock is taken, when the switch job is queued, and when the job starts (mode still `on`, employee still on the same runtime, account still exhausted, target not exhausted); a job that is no longer needed is recorded as `skipped`. The steps that run before a reply is delivered are isolated and bounded to 60 seconds: if they fail or take too long the turn ends the way it did before (the turn runs, or the quota table and switch card are shown), and a switch already in progress finishes in the background.
- Scheduled runs check capacity before they execute: a seat switch happens on the spot, otherwise the run waits in the queue, and runs that come due meanwhile are skipped as overlapping, so one run is made up afterwards. A run that hits the limit midway still fails and is not repeated, but it is now recorded in `auto_switch_events`: as `observed` under `observe`, and under `on` the platform switches right away for whoever comes next. The limit hit is attributed to the seat that was active when the run started, not the one active when it ended.
- Every attempt is recorded in `auto_switch_events` (`switched`, `failed`, `skipped`, `waiting`; `detail.model` holds the model before and after a runtime switch), and three alerts go to the alert recipients, once per incident: a cross-backend switch was used, there is no capacity anywhere, and every candidate failed.
```

`### Changed` 下最前面加三条（`[Unreleased]` 里没有 `### Changed` 小节时，在 `### Added` 小节之后新建一个）：

```markdown
- Unattended switching decisions treat the employee's creator as a plain member. `plan_switch` without an acting person, and the validation of automatic switches, no longer use the creator's manager role: runtimes visible to admins only and other teams' runtimes are never automatic targets, while public-pool runtimes, runtimes of the employee's or the creator's team and the creator's own private runtimes are. This also changes the plans recorded while `auto_switch_mode` is `observe`. The switch card, which a person clicks, still uses that person's permissions.
- Activating a runtime seat is now serialized per node and backend. A manual activation that arrives while another one is in flight waits up to 30 seconds and then answers 409 instead of running concurrently.
- The "Automatic runtime switching" hint on the settings page no longer says that "On" behaves like "Record only"; it now explains that a seat switch moves the whole node, including employees whose own setting is "Never".
```

第 2a 期的三条更新日志里有三句话到这一期不再成立。如果那三条还在 `[Unreleased]` 里（两期在同一个版本发布），按原文找到下面三处，各只出现一次，整句替换；已经归到某个版本号下面的不要动：

1. 把

   > In this release `observe` and `on` behave the same: nothing is switched yet.

   换成

   > Under `observe` nothing is switched; `on` makes the platform act (see the part-two entries above).

2. 把

   > allowed by visibility and team policy for the employee's creator (a disabled or deleted creator

   换成

   > allowed by visibility and team policy for the employee's creator counted as a plain member (a disabled or deleted creator

3. 把

   > Scheduled jobs that hit the limit are not recorded in this release (only chat turns are), employees that cannot be planned

   换成

   > Employees that cannot be planned

- [ ] **Step 2: 功能文档**

`docs/features/runtime-auto-switch.md` 里前两期的几句话已经不对了（它们写的是「平台还不会自己动手」「定时任务不记」「按创建人的身份算」）。按原文找到下面七处，各只出现一次，整句替换：

1. 把

   > 本页按期记录已经上线的部分。现在平台已经会算「该换到哪」并记下来，但还不会自己动手：额度用完后仍由管理员点切换卡片或手动切换（见 [运行时席位](runtime-seats.md)）。

   换成

   > 本页按期记录已经上线的部分。默认设置下平台只算「该换到哪」并记下来，额度用完后仍由管理员点切换卡片或手动切换（见 [运行时席位](runtime-seats.md)）；把全平台档位设成「开」之后平台才自己动手，见本页最后的「自动切换（第 2b 期）」。

2. 把

   > 全平台档位设成「开」在这一期的效果与「只记录」完全相同（同样只记录）；改了档位最多一分钟后各个进程才都生效（设置有缓存）；真正动手的自动切换在下一期上线。

   换成

   > 改了档位最多一分钟后各个进程才都生效（设置有缓存）。全平台档位设成「开」之后平台才按这些决定动手，见「自动切换（第 2b 期）」。

3. 把

   > 「关」不记录；「只记录」与「开」这一期都只记录。

   换成

   > 「关」不记录也不动手；「只记录」只记录；「开」会动手（第 2b 期）。

4. 把

   > 按员工创建人的身份过可见性和团队策略（和手动切换时一样）；普通员工不进个人助理的节点。

   换成

   > 按员工创建人的身份过可见性和团队策略，并且创建人一律按普通成员算：只去所有人可见的公共池实例、员工或创建人所在团队的实例、创建人本人的私有实例，「仅管理员可见」和别的团队的实例不去（无人值守，没有人在场确认；手动切换和切换卡片不受这一条限制）；普通员工不进个人助理的节点。

5. 把

   > 定时任务撞限这一期不记，只记对话轮次。

   换成

   > 定时任务撞限也记（第 2b 期起）。

6. 把

   > 这一期记录的结果都是「只记录」（`observed`）。

   换成

   > 「只记录」档位下记录的结果都是 `observed`。

7. 把

   > 无人值守的自动决定则按员工创建人的身份算。

   换成

   > 无人值守的自动决定则按员工创建人的身份算，而且创建人按普通成员算（见上）。

然后在文件末尾追加：

```markdown

## 自动切换（第 2b 期）

把「平台设置」里的「自动换运行时」设成「开」之后，运行时账号的额度用完不再需要人操作。默认是「只记录」：不设成「开」，本节的行为都不会发生，撞限时仍是额度表加切换卡片。员工自己设成「不换」的同样保持原样（例外见下面「换席位是整台节点一起换」）。

### 什么时候换

- **开轮前**：一条消息准备开始处理时，员工当前席位的账号已知用完（撞过限还没恢复，或某个窗口到了 100% 而重置时间没到），就不在它上面跑。能换席位就当场换，这条消息照常处理，使用者看不到任何失败。要换到别的实例时，这条消息等换好之后自动处理，期间没有提示。
- **轮中撞限**：处理到一半撞了限，这一轮的回复位置只显示一行「额度用完了，正在换一个运行时接着做」，没有英文告示、额度表和切换卡片。换好之后平台在同一个会话里自动把这条消息接着做完，结果是一条新的回复。

只有「当前席位的账号确实用完了」才换，所以不会来回切换：刚换上的账号只要还有余量，就不会被换走。「确实用完」指账号被记成了用完，或者这一轮刚在员工当前的运行时、当前的席位上撞了限。下面几种撞限不算数：撞限的是已经被换走的旧席位；员工已经不在撞限的那个运行时上；旧版驱动不报席位、而这台节点的席位十分钟内刚被自动换过（这条消息先在新席位上再试一次，再撞才算）。一台节点上的员工同时撞限时只换一次席位，其余的等它换完直接接着跑。一条消息最多引发三次切换，再撞限就只等。

### 换到哪

按上一节的五层顺序依次试：本机的另一个席位 → 同一种 AI 的别的实例 → 另一种 AI。余量不知道的候选会先读一次额度（Claude 读一次要发一个最小请求，消耗极少量用量），读不到就跳过。一个候选没换成，绑定不变，接着试下一个；失败或被跳过的候选半小时内不再试。

- 无人值守时员工创建人按普通成员算：自动切换只去所有人可见的公共池运行时、员工或创建人所在团队的运行时、创建人本人的私有运行时。「仅管理员可见」和别的团队的运行时不会成为目标，即使创建人是管理者、手动切换时去得了。
- 一个账号用完时，它上面的员工会被分散到几个候选上，不会都挤到排在最前面的那一台：十分钟内已经被自动换去、或正要换去某台的员工越多，那台在同一层、同一档余量里排得越靠后。
- 动手之前都会按当时的状态再确认一遍。换实例的作业要等员工手上这一轮结束才开始；开始时如果已经不用换了（额度恢复了、有人换过席位或把员工换走了、目标自己也用完了、自动切换被关掉了），就不换，记一条「跳过」和原因。
- 换席位、或换到同一种 AI 的别的实例而模型没变：使用者不会收到任何说明。
- 模型变了——换到另一种 AI，或同一种 AI 的目标运行时不提供员工原来的模型、落到了默认模型：之后每个会话的第一条回复末尾有一句「额度原因，已改用〈模型〉接着处理」，只说一次。换到另一种 AI 时原来的对话以文字形式带过去。
- 「两台节点共享同一份目录」的记录只影响先后顺序：换的时候照样现场探测，不共享就复制文件。
- 不自动换回。

### 换席位是整台节点一起换

席位是节点上这种 AI 当前登录的账号。换了之后，这台节点上所有用这种 AI 的员工都跟着用新账号——包括自己设成「不换」的员工和个人助理。「不换」的意思是：这位员工撞限时不触发切换，也不会被换到别的实例；它拦不住同一台节点上别的员工触发的换席位。

### 都没有余量时

消息排队，到最早的预计恢复时间自动处理；不知道什么时候恢复就半小时后再试，之后逐次加倍，最长隔六小时。会话里说一次「各运行时的额度都用完了，预计 … 恢复后自动继续，不用重发」。最长等七天，超过就告诉使用者这条没有处理。

定时任务在执行前做同样的检查：等额度期间到点的下一次会被跳过，恢复后只补跑一次。

### 哪些不自动续上

下面这些轮次撞限时和以前一样按失败结束，它们的下一轮会在开轮前先换：

- 群里的协作与向同事求助、任务会话、授权或确认之后的续接、旁听插话、调度、告警排查这些不是「普通的一条消息」的轮次。
- 个人助理和它的子任务。助理的轮次在沙箱里跑，流里的额度告示可能是伪造的，所以助理的一轮撞限不会触发任何切换；它只会在账号已经被别的来源记成用完时，在开轮前跟着本机换席位。
- 执行到一半才撞限的定时任务：这次执行按失败结束、不重跑，但平台会当场换（或排队换），下一次执行不会再撞。撞限记在开始执行时那个席位的账号上。
- 业务系统经 API 发起的任务：保持原来的排队等额度，不触发切换。

另外，旁听插话和调度是当下才有意义的轮次：账号用完时能换席位就换，但不会为了等换实例或等额度而排队，照旧在这一轮里撞限收尾。

### 自动切换自己出问题时

自动切换排在回复之前，但不会让回复丢掉：它出错，或者一分钟内没有结论，这一轮就按没开自动切换的方式收尾——开轮前照常处理这条消息，撞限时给额度表和切换卡片。已经换到一半的会在后台做完并记下来，所以偶尔会看到：聊天里给了切换卡片，随后平台自己换好了；那条消息需要重发。记录写不进去只记日志，不影响切换。

### 记录与告警

- 每次尝试记一条，`coreman bots auto-switch-log` 或 `GET /api/admin/auto-switch-events` 查看：已切换（`switched`）、失败（`failed`）、跳过（`skipped`：读不到额度，或动手前发现不用换了，原因在 `error` 里）、等额度恢复（`waiting`）。「只记录」档位下仍是 `observed`。换实例的记录里 `detail.model` 是换前、换后的模型。
- 审计：自动换席位记 `runtime.seat_activate`，自动换实例记 `bot.switch_relay`，操作人都是 `auto-switch`。
- 告警（发给平台设置里的告警接收人，同一段时间只报一次，情况消失后报恢复）：有员工被换到了另一种 AI；各处都没有余量、有消息在等；候选全都没换成。同一种 AI 内只是模型变了不告警。

### 已知局限

- 当前席位已用完、但还有备用席位的节点，不会被别的员工选作换实例的目标：要等它上面的员工自己撞限、换了席位之后。
- 节点不上报账号（很旧的节点）时，撞限记不到账号上：这类节点上的员工不会在开轮前提前换，每位都要自己撞一次。
- 席位的登录状态来自节点心跳，最多旧一分钟：刚掉登录的席位可能被选中，节点会拒绝，平台记一条失败后接着试下一个。
- 两位员工在同一瞬间各自挑目标时，仍可能挑中同一台。
- 续跑的结果是一条新消息，不接在原回复后面。

### 打开之前

这一期没有在真实的运行时上验证过。建议先用「只记录」跑几天，再按下面的顺序打开和检查：

1. 看 `coreman bots auto-switch-log --outcome observed`：每条记录里「会换到」的地方是不是你认可的；不该被换到另一种 AI 的员工先设成「只换席位」。升级后方案按「创建人算普通成员」排：管理者建的员工如果因此没有候选，把目标运行时放进公共池或员工所在的团队。
2. 确认告警接收人已配置（`coreman settings alerts`）。
3. 在一台有备用席位的节点上打开（其它员工可以先设成「不换」，但记住它们会跟着这台节点换席位），等它撞限一次，核对：聊天里只有一行状态、随后自动出了结果；`coreman runtimes seats <节点>` 的当前席位变了；记录里是 `switched`。
4. 核对续跑的那条回复在飞书、企业微信上的样子（它是一条新消息，不接在原回复后面）。
5. 核对模型变了之后第一条回复末尾的那一句，以及换到另一种 AI 时带过去的对话够不够用。
6. 出现意外时把「自动换运行时」改回「只记录」即可（一分钟内生效）：已经排队等额度的消息仍会在到点后照常处理，已经排着的切换作业开始时发现档位变了就不换，不会再触发新的切换。

### 升级说明

- 数据库迁移 `0143`：`chat_sessions.switch_notice`，只增不减。
- 不需要升级运行时节点。读备用席位额度用的是第 1 期的 `seat_quota_probe_v1`，节点没升级时余量不知道的席位会被跳过。
- 管理台手动换席位：同一台节点上另一次换席位还没做完时，会等最多 30 秒，等不到提示稍后再试。
- 无人值守排方案时创建人按普通成员算：升级后「只记录」档位下记录里的方案可能比之前少（少了仅管理员可见的和别的团队的运行时）。
- 定时任务撞限开始留记录（「只记录」档位下是 `observed`）。
```

- [ ] **Step 3: 设置页的提示**

平台设置里「自动换运行时」的提示（键 `settings.autoSwitchModeHint`）还写着「开」与「只记录」效果相同。三种语言都改：在那一项的字符串里找到左边这一句（各只出现一次），换成右边这一句，别的不动。英文那一句末尾有一个空格，替换后也保留。

| 文件 | 原来的一句 | 换成 |
|---|---|---|
| `web/src/i18n/zh.ts` | `当前版本里「开」与「只记录」效果相同，自动切换在后续版本提供。` | `「开」时换席位是整台节点一起换：这台节点上自己设为「不换」的员工也会跟着换到新账号。` |
| `web/src/i18n/en.ts` | `In this version On behaves like Record only; automatic switching arrives in a later version. ` | `With "On", a seat switch moves the whole node: employees on that node whose own setting is "Never" move to the new account too. ` |
| `web/src/i18n/ja.ts` | `このバージョンでは「オン」は「記録のみ」と同じ動作で、自動切り替えは今後のバージョンで提供されます。` | `「オン」では、シートの切り替えはノード全体に及びます。そのノードで「切り替えない」に設定した AI 社員も新しいアカウントに切り替わります。` |

- [ ] **Step 4: 检查**

Run: `uv run ruff check coreman tests migrations && uv run ruff format --check coreman tests migrations && uv run mypy coreman`
Expected: 无报错。

Run: `uv run pytest tests/integration/test_auto_switch_plan.py tests/integration/test_auto_switch_events.py tests/integration/test_auto_switch_observe.py tests/integration/test_auto_switch_act.py tests/integration/test_auto_switch_turns.py tests/integration/test_rate_limit_switch.py tests/integration/test_cron_handler.py tests/integration/test_alerts.py tests/integration/test_chat_sessions.py tests/integration/test_scheduler_reaper.py tests/integration/test_migrations.py tests/unit/test_runtime_capacity.py tests/api/test_runtime_seats.py tests/api/test_auto_switch_events.py -q`
Expected: 全部 PASS。

Run: `cd web && npx vitest run tests/SettingsView.spec.ts && npx vue-tsc --noEmit && npx eslint src/i18n/zh.ts src/i18n/en.ts src/i18n/ja.ts; cd ..`（没有 `node_modules` 时先在 `web` 目录里执行一次 `npm ci`）
Expected: 全部通过。

Run: `grep -rn '"auto_switch_mode"' coreman --include='*.py' | grep -v "settings_schema.py"`
Expected: 只有 `coreman/core/bots/auto_switch.py` 里的 `MODE_KEY` 一处——所有读档位的地方都经 `auto_switch.mode()`。

Run: `grep -rn "效果相同\|behaves like Record only\|同じ動作" web/src docs/features/runtime-auto-switch.md`
Expected: 没有输出。

再人工看一遍 `CHANGELOG.md` 与功能文档新增的内容里没有公司名、内部域名、真实账号、IP、本机绝对路径。

- [ ] **Step 5: Commit**

```bash
git add CHANGELOG.md docs/features/runtime-auto-switch.md web/src/i18n/zh.ts web/src/i18n/en.ts web/src/i18n/ja.ts
```

提交主题：`docs: 自动切换动手部分（第 2b 期）的说明、上线前检查、设置页提示与更新日志`

---

## Self-Review

- 阶段说明 2b 的七项：执行候选（换席位的领域函数与串行 → 任务 1；探测、换席位、排作业、失败换下一个、记录 → 任务 3；作业不发回执、换了模型的标记 → 任务 2、4、6）；开轮前 → 任务 5；轮中撞限与续跑、循环上限 → 任务 6；都没余量（对话、定时任务、不出声的平台轮次的开轮前等待）→ 任务 3、5、6、7；告警 → 任务 8；档位不是 `on` 时保留卡片流程 → 任务 5、6 的固定用例；防来回切换 → 任务 3。
- 第 2a 期收尾时列给这一期的十四条：
  1. 动手时带锁重新校验 → 任务 3（拿到席位锁后重排方案并确认员工；锁住员工后确认绑定、可切换、创建人在用，再过 `validate_switch(unattended=True)`）、任务 4（作业开始时的 `recheck`，以及 `switch_relay` 里带节点锁的校验）。
  2. 席位已经被换过就不再换 → 任务 3（`ensure_capacity` 的三种「撞限不算数」，等到锁之后再判）、任务 4（`recheck`）、任务 7（定时任务的撞限记到开始执行时的席位）。
  3. 动手时重读余量、不知道的先读 → 任务 3（`_probe`，换实例的目标按它的当前席位读）、任务 4（作业开始时目标账号已用完就不换）。
  4. 共享目录在动手时现场探测 → Planner rulings 第 25 条；任务 4 的 `test_automatic_switch_probes_the_directory_even_when_nodes_are_known_to_share_it`。
  5. 登录状态可能旧一分钟 → Planner rulings 第 26 条；任务 3 的 `test_failed_seat_falls_through_to_another_runtime`。
  6. 不挤到同一台 → 任务 3（`spread` 与 `_incoming`）。
  7. 无人值守的策略 → 任务 2（`plan_switch`）、任务 3（`validate_switch(unattended=True)`）、任务 4（`switch_relay(automatic=True)`）。
  8. 模型变了就说一句 → 任务 4（`relay_done` 按新旧模型判断）、任务 6（回复末尾）。
  9. 当前席位用完但有备用席位的节点不是目标 → Planner rulings 第 27 条；任务 9 的功能文档「已知局限」。
  10. 换席位是整台节点的事 → Planner rulings 第 28 条；任务 9 的功能文档与设置页提示。
  11. 沙箱里的助理轮次不触发切换 → 任务 6（`test_limit_notice_in_a_sandboxed_assistant_turn_never_switches`）。
  12. 隔离与时限 → Global Constraints；任务 3（`ensure_within`）、4（`relay_done` 的保存点）、5、6、7 各自的用例。
  13. 余量边界的用例 → 任务 2（三条参数）、任务 3（`test_account_is_usable_again_at_the_moment_it_recovers`）。
  14. 定时任务的记录 → 任务 7。
- 「默认档位下什么都不变」由这些用例钉住：`test_nothing_happens_unless_the_platform_mode_is_on`、`test_known_exhausted_account_still_runs_the_turn_when_not_on`、`test_limit_hit_keeps_the_table_and_card_when_not_on`（都对 `off`、`observe` 两个档位）、`test_bot_that_opted_out_keeps_the_card_even_when_on`、`test_cron_run_is_not_held_back_when_auto_switch_only_observes`、`test_cron_limit_hit_records_nothing_when_auto_switch_is_off`，以及第 2a 期留下的 `test_default_mode_records_the_plan_and_changes_nothing_else`、`test_observe_changes_nothing_the_user_sees`。两处有意的例外（无人值守的策略、定时任务撞限在 `observe` 下留记录）都只影响记录，不影响对话内容。
- 规格 §6.1 → 任务 5、7；§6.2、§6.3 → 任务 6；§6.4 → 任务 3（等到何时）、5、6（提示与排队）、8（告警）；§6.5 → 任务 1（换席位的锁）、3（同一位员工只有一个切换作业、最多 3 次、失败换下一个）。§9「回执」「切换卡」→ 任务 4、6。§10「告警」→ 任务 8。
- 没做的（留给后面几期，见 Planner rulings）：结果接在原回复位置后面（V6）；非普通消息的轮次、业务系统任务的自动续跑，定时任务撞限后的重跑；迁移造成的等待提示；管理台页面；挑目标时的加锁串行。
- 名称一致：`ensure_capacity` / `ensure_within` 的参数与 `Act` 的字段在任务 3 定义，任务 5、6、7 的调用与之相同；`recheck`、`relay_done` 的签名在任务 4 定义并只在处理器里调用；载荷键 `continue_after_limit` / `auto_switches` / `quota_wait_since` 在任务 5 的 `capacity.py` 里定义为常量，任务 6、7 引用常量。
