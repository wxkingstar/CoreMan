# 消息处理主流程

一条普通消息，从用户在飞书或企微里发出，到收到完整回答，要经过下面这些步骤。每一步在哪段代码、坏了用户会看到什么，都写在下面；守着每一步的用例登记在 `tests/main_flow.json`。

**什么算主流程**：这一步坏了，普通消息就得不到正确回答（收不到、重复、发给别人、一直转圈、内容缺失），或者服务起不来。

**不算主流程**：个人助理、任务协作、管理后台页面、定时任务、知识库、业务系统代理、进入会话的欢迎语、点赞反馈、开发模式的独立工作目录、技能安装。它们坏了要修，但不拦上线，由每天固定时间的全量用例去查。

## 一条消息怎么走

```mermaid
flowchart TD
    U(["用户在飞书或企微发消息"]) --> GW["网关收下消息<br/>飞书每个机器人一个子进程，企微一条长连接"]
    GW --> IN["验重、定会话、排队<br/>写入 inbound_events 和 tasks"]
    IN -->|"提交后通知，另有约 1 秒一次的轮询兜底"| CL["worker 认领一条<br/>同一会话一条接一条"]
    CL --> PR["认人、查可用人、认命令<br/>补引用原文和附件"]
    PR -->|"没权限、是命令、没有运行时"| RO["当场答复，不进模型"]
    PR --> OP["定会话、拼提示词和请求<br/>先写出「正在思考」"]
    OP --> RC["写入 runtime_calls，等节点来领"]
    RC -->|"节点长轮询领走"| DM["节点守护进程<br/>校验、恢复会话文件、备好环境变量"]
    DM --> DR["四个驱动之一<br/>Claude、Codex、OpenCode、Antigravity"]
    DR -->|"统一格式的流"| DM
    DM -->|"编号分批上报"| FR["平台收帧入库，叫醒 worker"]
    FR --> CV["worker 边收边写 task_streams<br/>按节流更新版本号"]
    CV -->|"有新内容"| PU["网关推送<br/>飞书更新卡片，企微推流"]
    CV --> FI["收尾：定任务终态、写记录和用量、写终稿"]
    RO --> PU
    FI --> PU
    FI -->|"网关已放手，或要主动发"| OB["出站箱 outbox"]
    OB --> PU
    PU --> E(["用户看到完整回答"])
    ST["用户点停止或发「停止」"] -.-> CV
    CV -.->|"取消调用"| DM
    SC["scheduler 看护<br/>处理掉线的任务、过期租约、没收尾的回答"] -.-> FI
    SC -.-> OB
```

进程之间不直接调用，全靠数据库里的几张表接力。看代码时可以按表找上下游：

| 表 | 谁写 | 谁读 |
|---|---|---|
| `inbound_events` | 网关 | 网关自己验重 |
| `tasks` | 网关入队，worker 改状态，scheduler 处理掉线的 | worker 认领 |
| `runtime_calls` 及分片 | worker 建调用，API 收节点上报 | 节点经 API 领取，worker 读分片 |
| `task_streams` | worker | 网关 |
| `outbox` | worker、网关、scheduler | 网关 |
| `bot_leases`（机器人租约） | 网关 | 网关、worker（决定由谁投递）、scheduler |

## 合并和上线前跑什么

PR 和合入 main 只跑静态检查加这一组用例，全量每天定时跑一次（见 `docs/operations.md` 的「CI」部分）。本地跑法：

```bash
uv run python scripts/main-flow.py pytest -n 4   # 后端
uv run python scripts/main-flow.py go            # Go 驱动
```

- 改了主流程的步骤、加了新步骤，要同时改 `tests/main_flow.json` 和这份说明。清单里有步骤没登记用例，或登记的用例不存在、没跑到，脚本会直接失败。
- 每一步至少有一条用例，把这一步改坏时会变红。慢的文件只挑需要的几条。
- 这一组全绿只说明普通消息收发正常；任务协作、管理台、定时任务等要看每天的全量结果。

## 步骤明细

### 一、服务起来（启动、迁移、节点上线）

| # | 步骤 | 代码位置 | 坏了用户看到什么 |
|---|---|---|---|
| 1 | 读配置，缺项或主密钥不合法就拒绝启动 | coreman/core/config.py get_settings | 所有进程起不来，全员没有回复 |
| 2 | 用当前主密钥加历史密钥解开机器人凭证 | coreman/core/config.py Settings.build_cipher | 轮换密钥后旧机器人凭证解不开，机器人连不上、收不到消息 |
| 3 | 数据库迁移能跑到最新，表结构和模型一致，只有一个头 | migrations/env.py、migrations/versions/ | 新代码查不到列，收消息和认领任务报错，或服务起不来 |
| 4 | 迁移只加不减，升级窗口里旧进程还能写库 | migrations/versions/*.py 的 upgrade() | 升级过程中旧 worker、旧网关写库失败，消息丢失或报错 |
| 5 | 首次启动：先迁移，再起服务 | deploy/coreman cmd_up | 服务跑在旧库上，一启动就报错 |
| 6 | 滚动升级：先迁移，再换 API；迁移容器执行的是升级到最新 | deploy/coreman upgrade_api；deploy/docker-compose.yml 的 migrate | 新版本跑在旧库上，所有消息处理报错 |
| 7 | 初始化共享附件目录的属主 | coreman/runtime/init_storage.py initialize | storage-init 失败则依赖它的进程都不启动；属主错则附件存不进去 |
| 8 | 每个容器用对启动命令，健康检查查对端口 | deploy/docker-compose.yml | 对应进程起不来或一直被判不健康 |
| 9 | API 进程按 coreman.api.main:app 取到应用对象 | coreman/api/main.py __getattr__ | API 容器起不来，整个服务不可用 |
| 10 | worker、scheduler、两个网关的 python -m 入口真能起来；worker 的登记表里有普通消息的处理器 | coreman/runtime/worker/__main__.py，以及 scheduler、gateway_feishu、gateway_wecom 的 __main__.py | 进程起不来；或对话任务找不到处理器直接失败，用户收不到回答 |
| 11 | API 启动：建连接池，/health 真的连库 | coreman/api/main.py create_app 的 lifespan；coreman/api/routers/health.py | API 不健康，运行节点连不上，对话派不下去 |
| 12 | API 挂上节点接口，启动数据库监听，并把它和共用连接池交给反向通道 | coreman/api/main.py create_app | 节点领不到活，用户的消息一直转圈 |
| 13 | 公网入口反向代理把节点和页面的请求转给 API | deploy/Caddyfile | 节点和后台页面都连不上平台，所有节点离线，每条消息都没有回答 |
| 14 | 运行时进程的公共骨架：开健康端口、执行启动、收到停止信号正常退出 | coreman/runtime/base.py Service.run | 健康检查一直失败、发布卡住；或停不下来被强杀，在途回答断掉 |
| 15 | 后台循环意外退出时，/health 变 503 | coreman/runtime/base.py Service._on_background_done | 认领或租约循环已经死了，进程仍显示健康，没人发现，消息一直没人处理 |
| 16 | worker 启动：登记实例、按并发建连接池、起两条车道的认领循环 | coreman/runtime/worker/service.py WorkerService._start | 消息已入队但没人处理，用户没有任何回答 |
| 17 | 数据库通知通道：提交后才送达，断线后自动重连 | coreman/core/bus/notify.py Listener | 数据库重启后，停止、推送和唤醒都只能靠轮询，停止按钮迟迟不生效、回答变慢 |
| 18 | 数据库抖一下，认领、租约扫描、看护三个主循环记一笔后继续 | worker/service.py _claim_loop；gateway_wecom/service.py _lease_loop；scheduler/service.py _tick_loop（都在 coreman/runtime/ 下） | 抖动之后不再认领、不再续约、不再处理掉线的任务，要人工重启才恢复 |
| 19 | 节点守护进程启动准备：数据目录锁、节点身份、信任链、私有套接字目录 | runtime_daemon/daemon.py Daemon.prepare | 节点起不来或连不上平台，这台机器上的员工全部不回话 |
| 20 | 平台受理节点注册，安装链接只能用一次 | coreman/api/routers/runtime_protocol.py enroll | 新节点装不上，或同一链接能注册出第二个节点 |
| 21 | 节点注册成功后落盘，重启时跳过注册 | runtime_daemon/daemon.py Daemon.enroll | 节点重启后又拿不存在的安装令牌去注册，进程反复崩溃，整台节点的员工不回话 |
| 22 | 节点探测各 AI 命令行，拉起四个 Go 驱动，读出可用模型 | runtime_daemon/daemon.py Daemon.discover、_start_driver | 驱动没起来或 agent 没建，这个后端的每条消息都报执行失败 |
| 23 | 驱动掉了自动重起；有在跑的对话先等，但不无限等 | runtime_daemon/daemon.py Daemon.heal_driver | socket 被系统清理后，节点显示在线但每条消息都失败，直到人工重启 |
| 24 | 节点每 10 秒上报一次心跳 | runtime_daemon/daemon.py Daemon.heartbeat_loop | 间隔超过 45 秒，节点反复被判离线，消息时好时坏 |
| 25 | 平台收到心跳后更新时间，节点据此算在线 | coreman/api/routers/runtime_protocol.py heartbeat | 注册 45 秒后所有节点都变离线，全平台每条消息都回「运行时离线」 |
| 26 | 节点接口鉴权：停用或不认识的节点拒绝 | coreman/api/routers/runtime_protocol.py node_auth | 停用或删除的节点还能领走消息去执行 |
| 27 | 节点接口鉴权：核对令牌 | coreman/api/routers/runtime_protocol.py node_auth | 知道节点 ID 的人就能冒充节点，领走别人的消息原文和凭据，或伪造回答 |

### 二、网关连上飞书和企微

| # | 步骤 | 代码位置 | 坏了用户看到什么 |
|---|---|---|---|
| 28 | 给每个机器人补一行租约，只认领启用的、没人持有或已过期的，同时只有一个网关持有 | coreman/core/bus/leases.py ensure_rows、acquirable、acquire | 网关挂了没人接管，或两个网关互抢同一个机器人，消息收不到或被处理两遍 |
| 29 | 飞书网关启动：认领机器人，每个起一个子进程，崩了按退避重启 | coreman/runtime/gateway_feishu/service.py _start、lease_connect、_supervise | 飞书网关活着却一个机器人都不连，全员发消息没人收 |
| 30 | 飞书子进程从预加载的进程里拉起，各用自己的事件循环 | coreman/runtime/gateway_feishu/preload.py；child.py run_process | 子进程起不来或多个连接共用一个循环，所有机器人连不上 |
| 31 | 飞书网关持续续租约 | coreman/runtime/gateway_feishu/service.py _heartbeat_loop | 约 30 秒后租约过期，回复因为租约已换代而发不出去，机器人在实例间反复换手 |
| 32 | 企微网关每轮扫描先续租约 | coreman/runtime/gateway_common/lease_loop.py LeaseCoordinator.round | 30 秒后租约被判过期，双实例时来回抢连，单实例时反复认领换代，进行中的回答被当成上一任的流转成主动消息 |
| 33 | 同一个飞书应用只许一条连接，交接时等上一任交出 | coreman/runtime/gateway_feishu/child.py take_app_lock | 两条连接连同一个应用，飞书把消息随机推给其中一条，消息跑到别的机器人或时有时无 |
| 34 | 飞书子进程装配：读机器人、解密凭证、拿锁、建客户端 | coreman/runtime/gateway_feishu/child.py run_child | 所有机器人的子进程起来就退出或用错凭证，全员收发都断 |
| 35 | 飞书子进程建立长连接，并把租约标成已连上 | coreman/runtime/gateway_feishu/child.py run_child | 不建连接则全员收不到；不标 subscribed 则发布交接时旧连接只能等超时才断，空档变长 |
| 36 | 飞书长连接断了能很快发现并重连 | coreman/runtime/gateway_feishu/channel.py _shorten_reconnect | 网络抖一下后几分钟收不到消息，用户以为机器人不理人 |
| 37 | 企微网关启动：认领机器人，解密凭证，建长连接 | coreman/runtime/gateway_wecom/service.py _start、lease_connect；runner.py load_bot_info | 少起租约循环就不建连接、收不到消息；少起流循环就一直没有回答；实例没登记则租约写不进去 |
| 38 | 企微长连接：订阅，定时发心跳 | coreman/runtime/gateway_wecom/ws_client.py _subscribe、_heartbeat | 连接建了但企微不给推消息，用户发什么都没反应 |
| 39 | 企微断线、订阅被拒、链路假死都会重连 | coreman/runtime/gateway_wecom/ws_client.py _run、_watchdog | 断一次就再也不连，机器人永久失联 |
| 40 | 企微被别处顶下线多次后熔断，不再互踢 | coreman/runtime/gateway_wecom/ws_client.py _record_kick | 两处连接互踢成死循环，消息随机落到其中一边或丢失 |
| 41 | 企微熔断后交还租约，冷却后再认领 | coreman/runtime/gateway_wecom/service.py note_fused、_release_fused | 熔断后租约一直占着、连接又不再重连，该机器人永久失联到重启为止 |
| 42 | 连接状态写回租约行 | coreman/runtime/gateway_wecom/runner.py BotRunner._on_state | 发布换实例时等不到新实例 subscribed，交接卡住超时；管理页与告警显示不实 |
| 43 | 机器人停用后断开连接，通知丢了由扫描兜底 | coreman/runtime/gateway_common/lease_loop.py round；gateway_wecom/service.py _apply_bot_change | 停用后机器人还在收消息 |
| 44 | 租约被别的网关拿走后，旧连接立刻断开 | coreman/runtime/gateway_common/lease_loop.py _orphans_to_cut；gateway_wecom/service.py lease_orphaned | 新旧两个实例互相踢线直到熔断，消息时有时无 |
| 45 | 一个机器人起不来，不影响其它机器人（企微） | coreman/runtime/gateway_common/lease_loop.py _try_acquire；gateway_wecom/runner.py load_bot_info | 一个坏机器人让整轮租约扫描抛错，排在它后面的机器人都连不上 |
| 46 | 换了密钥后用新凭证重连（飞书） | coreman/runtime/gateway_feishu/service.py lease_maintain | 换密钥或换代后仍连着旧的，消息收得到但回复发不出去（子进程自己也比对凭证后退出，只能部分兜住） |
| 47 | 换了密钥后用新凭证重连（企微） | coreman/runtime/gateway_wecom/service.py _apply_bot_change | 换密钥后旧连接一断就再也订阅不上，机器人失联到网关重启 |

### 三、收下消息

| # | 步骤 | 代码位置 | 坏了用户看到什么 |
|---|---|---|---|
| 48 | 飞书：连接把消息事件分发给我们 | coreman/runtime/gateway_feishu/channel.py _build_dispatcher | 连接正常但所有消息事件没人处理，全员没反应 |
| 49 | 飞书：先落库提交再应答，失败或超时让平台重推 | coreman/runtime/gateway_feishu/channel.py _persist_before_ack | 数据库抖动的几秒里，消息被应答掉却没入库，永久丢失 |
| 50 | 飞书：子进程收事件的胶水（核对机器人身份、解析、准入、提交事务） | coreman/runtime/gateway_feishu/child.py run_child 里的 accept | 消息已应答但没入库，全员发消息没有任何反应；身份没取到时群里 @ 它被当成没 @ 而丢掉 |
| 51 | 飞书：核对应用、发言人类型、私聊还是群 | coreman/runtime/gateway_feishu/inbound.py _normalize_event | 私聊（或群聊）消息整类被丢，用户发了没反应 |
| 52 | 飞书：群里只理 @ 到它的消息，或开了旁听的机器人 | coreman/runtime/gateway_feishu/inbound.py _normalize_event | 群里没 @ 它也插嘴，或 @ 了它却不理 |
| 53 | 飞书：文字消息取正文，去掉 @ 它的占位符 | coreman/runtime/gateway_feishu/inbound.py _normalize_event | 群里「@它 /new」「@它 停止」认不出是命令，正文带着 @_user_1 |
| 54 | 飞书：富文本取标题、正文和随附文件 | coreman/runtime/gateway_feishu/inbound.py _normalize_event | 带格式的消息、带附件的消息内容为空或丢附件，模型答非所问 |
| 55 | 飞书：富文本里的图片取成附件 | coreman/runtime/gateway_feishu/inbound.py _normalize_event | 图文一起发时模型看不到图，回答「没收到图片」 |
| 56 | 飞书：图片、文件、视频消息取资源编号 | coreman/runtime/gateway_feishu/inbound.py _normalize_event | 单独发的图片或文件取不到，机器人说看不到附件 |
| 57 | 飞书：语音消息取音频编号，交给 worker 转写 | coreman/runtime/gateway_feishu/inbound.py _normalize_event | 发语音得不到识别结果，只会被告知听不清或内容为空 |
| 58 | 飞书：合并转发、卡片这类网关不解析的，打标记让 worker 重读 | coreman/runtime/gateway_feishu/inbound.py _normalize_event | 把聊天记录转发给它，它只看到空白或「不支持的消息」 |
| 59 | 飞书：带上本条、被回复的那条和话题的编号，回复才找得到地方 | coreman/runtime/gateway_feishu/inbound.py _normalize_event | 回复某条消息提问时它不知道指哪条；话题里提问，答案跑到群主聊天或混了上下文 |
| 60 | 飞书：准入后入队，同一事务里排上「处理中」表情 | coreman/runtime/gateway_feishu/reply_buttons.py admit | 消息被当成已处理而不建任务，用户发了没反应；或看不到「处理中」表情，以为没收到 |
| 61 | 企微：收帧，把消息交给处理函数 | coreman/runtime/gateway_wecom/ws_client.py _receive | 消息到了网关但没人处理，用户没有任何回应 |
| 62 | 企微：一条消息处理出错或收到坏帧，连接照常收后面的 | coreman/runtime/gateway_wecom/ws_client.py _emit、_receive | 一条消息触发异常就断线重连，期间其它人的消息丢失，严重时无限重连 |
| 63 | 企微：解析出会话、发言人、正文和回复坐标 | coreman/runtime/gateway_wecom/inbound.py normalize_frame | 群消息被当成私聊，回答发到个人或串会话；请求编号丢了则回答发不回去 |
| 64 | 企微：解析图片、文件、语音文字、图文混排和引用的附件 | coreman/runtime/gateway_wecom/inbound.py _item_parts、_quote_part | 图片文件语音被当成空消息，AI 答非所问 |
| 65 | 企微：引用一条文字或语音时，把原文带进来 | coreman/runtime/gateway_wecom/inbound.py _quote_part | 用户引用一句话问「这个呢」，AI 看不到被引用的内容，回答不对 |
| 66 | 企微：收到后在同一事务里写事件和任务并提交 | coreman/runtime/gateway_wecom/runner.py BotRunner._on_frame | 消息没落库，用户永远等不到回答 |

### 四、入库、排队、通知 worker（两个平台共用）

| # | 步骤 | 代码位置 | 坏了用户看到什么 |
|---|---|---|---|
| 67 | 验重：平台重推同一条，不再建任务 | coreman/runtime/gateway_common/inbound.py _ingest | 飞书重推一次就回答两遍，或同一件事做两遍 |
| 68 | 开了旁听的机器人：@ 它的照样回答，没 @ 的只记账 | coreman/runtime/gateway_common/inbound.py _ingest | 开了旁听的群里，@ 它也不回；或每句闲聊都回 |
| 69 | 别的机器人发的消息，不当普通用户消息处理 | coreman/runtime/gateway_common/inbound.py _ingest | 两个机器人在群里互相回复，停不下来 |
| 70 | 定会话键（私聊、群、话题各自一个），区分命令和普通消息，建任务 | coreman/runtime/gateway_common/inbound.py _enqueue_task；coreman/core/chat/topics.py key_for | 话题和群主聊天串上下文，把别处的内容答到这里；「停止」「新会话」作用到错误的会话 |
| 71 | 同一人上一条没做完：新消息排后面，并给一张选择卡；不点就等上一条做完 | coreman/runtime/gateway_common/inbound.py _queue_behind_own | 补一句话就把正在做的那条直接顶掉，前一个问题没有答案 |
| 72 | 群里别人的事没做完：新消息排后面，不打断 | coreman/runtime/gateway_common/inbound.py _queue_behind_others | 群里一个人 @ 它，另一个人正在等的回答被中断 |
| 73 | 能不能插进正在跑的那一轮：只有同一个人的普通消息才行 | coreman/runtime/gateway_common/inbound.py _steers | 别人的话混进这个人的一轮，答案串人；或带附件的话并进去后丢了附件 |
| 74 | 话题里第一次找它：先问要不要带群里的上下文，再来一条就放行 | coreman/runtime/gateway_common/inbound.py _enqueue_task | 话题里首次提问不等选择就开跑、缺上下文；或一直挂着不答 |
| 75 | 换运行时期间来的消息照常排队，并说明换好后自动处理 | coreman/runtime/gateway_common/inbound.py _enqueue_task、_notice_migrating | 切换期间发消息没有任何提示，或既收到切换提示又收到一张没用的选择卡 |
| 76 | 任务入队后随事务提交通知 worker，两条车道都叫醒 | coreman/core/bus/tasks.py enqueue；coreman/runtime/worker/service.py _queued_loop | 任务没入队就没有回答；通知丢了则每条消息多等一次兜底轮询 |

### 五、worker 认领

| # | 步骤 | 代码位置 | 坏了用户看到什么 |
|---|---|---|---|
| 77 | 按车道算空位，不超并发，也不占用命令车道 | coreman/runtime/worker/service.py WorkerService._slots | 槽位算少则消息一直排队没人领；算多则超过并发上限，挤占命令车道（停止、按钮） |
| 78 | 没收到通知时自己定时醒来认领（延后重试、通知丢失都靠它） | coreman/runtime/worker/service.py _wait_for_work | 会话忙被延后的消息到点后没人领（延后到期不发通知），用户一直等到别的消息把 worker 叫醒 |
| 79 | 先按优先级、再按先来后到认领一条，并立刻提交 | coreman/core/bus/tasks.py claim；coreman/runtime/worker/service.py _claim_loop | 不置状态或不提交则同一条被反复领、重复回答，或领了不跑；顺序错则先发的后答 |
| 80 | 多个 worker 不会领到同一条 | coreman/core/bus/tasks.py claim 的 SQL | 两个 worker 领到同一条消息，用户收到两份回答 |
| 81 | 没到时间的不领，正在换运行时的员工不领 | coreman/core/bus/tasks.py claim 的 SQL | 挂起待确认的消息提前跑；换机途中开跑，读到半份工作目录或派到旧实例 |
| 82 | 同一会话一条接一条做 | coreman/core/bus/tasks.py claim 的 SQL | 上一条还在跑时后一条就开跑，两轮抢同一个 AI 会话，回答互相打断或上下文错乱 |
| 83 | 别的会话在跑，不挡住这个会话 | coreman/core/bus/tasks.py claim 的 SQL（_SESSION_FREE） | 一个员工同一时间只能服务一个人，其他人排队的消息一直等着没反应 |
| 84 | 遇到解不开的加密任务，标记失败后继续领下一条 | coreman/core/bus/tasks.py claim | 一条坏任务让 worker 每次认领都报错，所有人的消息都没人处理 |
| 85 | 找到处理器执行；处理器崩了就结掉任务、补上终稿并告诉提问的人 | coreman/runtime/worker/service.py _run、_fail、_tell_crashed | 处理出错时用户什么都收不到，或者气泡一直转圈 |

### 六、认人、放行、备好这一轮的材料

| # | 步骤 | 代码位置 | 坏了用户看到什么 |
|---|---|---|---|
| 86 | 开跑前先看这条是不是已经被取消 | coreman/runtime/worker/chat/handler.py _prepare；opening.py _open | 用户已经停掉的消息仍然开跑并回答 |
| 87 | 取出正文、会话键和员工；员工已停用就不处理 | coreman/runtime/worker/chat/intake.py _intake | 正文丢失，AI 收到空问题；会话键错则不同人、不同群的对话串到一起；停用的员工还在回话 |
| 88 | 去掉正文里 @员工 留下的名字 | coreman/runtime/worker/chat/inbound.py strip_mention | 群里“@员工 stop”认不出是命令，被当普通问题交给 AI，停不下来 |
| 89 | 认出发言人是谁；离职的不认 | coreman/core/chat/identity.py resolve_speaker、resolve_feishu_event_speaker | 所有人都变成「未知用户」，设了可用人的机器人全员被拒；或认成别人 |
| 90 | 公告拦截和可用人检查：不在名单里的明确拒绝，不进模型 | coreman/runtime/worker/chat/intake.py _announced、_denied | 该能用的人被拒，或没授权的人也能用 |
| 91 | 帮助、重置、停止这些命令不进模型 | coreman/runtime/worker/chat/intake.py _command | stop、reset 被当成普通问题交给 AI，用户停不下来也开不了新会话 |
| 92 | 有没答完的提问卡时，新问题不会被当成答案吞掉 | coreman/runtime/worker/chat/intake.py _pending_answer | 卡片还挂着时发的新问题被当成答案吞掉，用户收不到回答 |
| 93 | 员工没配运行时或运行时已停用，直接说明 | coreman/runtime/worker/chat/intake.py _intake | 没有可用运行时却继续派发，用户看到内部错误或没有任何回应 |
| 94 | 开跑前看账号额度：够用就放行，都用完就排队等 | coreman/runtime/worker/chat/capacity.py _capacity_before_turn | 误判会让所有消息都不开跑；该等时不等则直接报额度错误 |
| 95 | 「上一条还在处理」卡片的选择：现在就告诉它、等、停下上一条、放弃这条，只认本人 | coreman/runtime/worker/busy_choice.py handle | 点“停下”没停、点“放弃”照样跑，或别人能停掉我的消息 |
| 96 | 同一人连发的排队消息合成一轮，不并别人的 | coreman/runtime/worker/chat/queued_batch.py gather、apply | 连发几条只答一条，或内容丢失；并进别人的消息则以错误身份执行 |
| 97 | 排太久的消息先问还要不要，过期了告诉用户 | coreman/runtime/worker/chat/queued_batch.py hold_if_stale、tell_expired | 确认后不跑，或过期后无声消失，用户收不到回答 |
| 98 | 会话还有后台任务在跑：本人的消息接进去，别人的等 | coreman/runtime/worker/chat/handler.py _hold_for_background、_resend_live | 新消息和后台进程抢会话，回答丢失或打断后台工作 |
| 99 | 新一轮取代旧一轮，等旧的真停下再开；停不下就延后重试 | coreman/runtime/worker/chat/handler.py _take_session、_session_busy；opening.py _wait_superseded | 两轮同时写一个会话，或新消息直接失败，或旧消息在新消息之后又答一遍 |
| 100 | 飞书：回复某条消息或转发聊天记录时，补出原文和附件，只认同一会话 | coreman/runtime/worker/chat/feishu_quote.py enrich；content.py gather | 引用一条消息问「这个怎么处理」，它不知道「这个」是什么；或读到别的群的内容 |
| 101 | 先发附件再单独 @ 它：把同一个人刚发的附件带进来 | coreman/runtime/worker/chat/lead_in.py find | 先发文件再 @ 它说「看下这个」，它说没看到文件；或带进别人的附件 |
| 102 | 飞书语音先转成文字再给模型 | coreman/core/chat/content.py ContentBuilder.build | 引用内容、转发、先发的文件或语音丢失，AI 说没看到 |
| 103 | 下载图片和文件，拼进发给模型的内容 | coreman/runtime/worker/chat/content.py _build_content；coreman/core/platforms/feishu_media.py | 发图片、文件后机器人说下载失败或看不到；或能取到别处消息的附件 |
| 104 | 附件下载失败要说明并收尾，下载途中可以停止 | coreman/runtime/worker/chat/content.py _build_content | 下载失败后带着空内容继续跑，或一直转圈停不下来 |

### 七、拼请求、开流

| # | 步骤 | 代码位置 | 坏了用户看到什么 |
|---|---|---|---|
| 105 | 锁住员工重读配置：认领后换了运行时，就派到现在这台 | coreman/runtime/worker/chat/opening.py _open | 消息派到旧实例，读不到会话和工作目录 |
| 106 | 会话续接：没过期就沿用原会话 | coreman/core/chat/sessions.py get_or_create | 每条都开新会话，AI 忘掉前文；或该换新时没换，续接失败 |
| 107 | 换运行时后的第一轮：把原会话搬过来，搬不来就带最近的对话文字 | coreman/runtime/worker/chat/opening.py _open、_settle_rebound | 换机后 AI 不记得前面聊过什么，或这一轮直接失败 |
| 108 | 按本次发言人和会话重建环境变量，不会用上别人的身份 | coreman/runtime/worker/chat/opening.py _open；coreman/core/prompting/env_vars.py build_env | 工具用上一个人的身份执行（串到别人那里），或缺少必需变量 |
| 109 | 拼系统提示词和本轮说明 | coreman/runtime/worker/chat/opening.py _system_prompt；coreman/core/prompting/system_prompt.py | 员工丢了岗位说明，或不知道在跟谁说话，回答明显不对 |
| 110 | 把模型和思考深度写进请求 | coreman/runtime/worker/chat/api.py resolve_turn_model；opening.py _open | 用错模型，或模型为空、运行时报错 |
| 111 | 把工作目录和底座类型写进请求 | coreman/runtime/worker/chat/opening.py _open 建 ChatRequest | AI 在错误目录里跑：读不到员工的规则和文件，也续不上原会话 |
| 112 | 拼成发给节点的请求体：系统提示词、本轮说明加正文、会话号、环境变量 | coreman/core/relay/client.py ChatRequest.to_body | 模型收到的问题、身份说明或凭据不全，答非所问 |
| 113 | 开流：记下回复到哪条消息，写上租约代次，把这一轮记为进行中 | coreman/runtime/worker/replies.py open_stream；chat/opening.py _open | 回复不知道发到哪里，用户收不到回答；进行中看不到这一轮 |
| 114 | 开流后立刻刷出第一帧「正在思考」 | coreman/runtime/worker/chat/handler.py _prepare | 模型第一个字出来之前，用户看不到任何反应，以为没收到 |

### 八、派给运行时节点

| # | 步骤 | 代码位置 | 坏了用户看到什么 |
|---|---|---|---|
| 115 | 按员工绑定的运行时建客户端，选对节点和 AI 类型 | coreman/runtime/worker/service.py default_relay_client；coreman/core/relay/client.py RelayClient.for_relay | 接错节点或接不上，所有消息都失败 |
| 116 | 声明这一轮的总时长，调用期限按它算 | coreman/core/relay/client.py chat_stream；coreman/core/runtime_nodes/transport.py call_seconds | 丢掉声明则不排队，节点一忙就失败；时长写错则长回答中途被截断 |
| 117 | 节点离线或积压太多时当场回绝 | coreman/core/runtime_nodes/transport.py ReverseTransport.handle_async_request | 节点离线时消息先转圈几秒才报错，提示的原因也变成连接失败 |
| 118 | 节点正在排空时不接新对话 | coreman/core/runtime_nodes/transport.py ReverseTransport.handle_async_request | 正在排空的节点还收新消息，消息一直排到超时 |
| 119 | 把请求加密写库成一条排队调用，并通知节点来领 | coreman/core/runtime_nodes/transport.py ReverseTransport.handle_async_request | 节点领到空请求，或要等轮询才领到 |
| 120 | 节点满载时排队等空位，被领走后改按读超时等 | coreman/core/runtime_nodes/transport.py ReverseTransport.handle_async_request | 节点一忙，用户几秒内就收到失败 |
| 121 | 排队等超时就撤回并报繁忙；等的时候节点掉线就提前放弃 | coreman/core/runtime_nodes/transport.py handle_async_request、cancel_unclaimed | 用户已收到失败，节点空出来后又把旧消息跑一遍；或节点掉线后白等两分钟 |

### 九、节点领取并执行

| # | 步骤 | 代码位置 | 坏了用户看到什么 |
|---|---|---|---|
| 122 | 守护进程主循环：带身份连平台，一轮接一轮领取 | runtime_daemon/daemon.py Daemon.run | 节点在线但从不领活，所有消息排队两分钟后报繁忙 |
| 123 | 按空闲位置领取；满载后一有空位马上再领 | runtime_daemon/daemon.py Daemon.poll_once | 槽位算错：节点不领活，或超出并发拖垮机器；满载后空出位置要多等最多 20 秒 |
| 124 | 一轮结束后通知主循环有空位了 | runtime_daemon/daemon.py Daemon.execute 的收尾 | 节点满载时，排队的消息要多等一整轮长轮询才开始 |
| 125 | 平台按到达顺序派活，领走即标为在跑，没人等的不派 | coreman/api/routers/runtime_protocol.py poll、_collect、_dispatch | 同一条消息执行两遍，后到的先答，或用户已放弃的消息又被执行 |
| 126 | 平台派活只给这条调用所属的节点 | coreman/api/routers/runtime_protocol.py _collect | 消息被别的节点领走，在没有该员工工作目录和会话的机器上执行，私有节点的内容泄露 |
| 127 | 领到的调用立即开始执行 | runtime_daemon/daemon.py Daemon.accept_poll | 平台记为在跑、节点却没执行，用户转圈约两分钟后报错 |
| 128 | 每次领取成功都把控制租约往后延 | runtime_daemon/daemon.py Daemon.accept_poll | 节点启动 40 秒后，每条消息一开跑就被自己取消，全部失败 |
| 129 | 校验请求：目录不越界、会话号合法、不收控制类环境变量 | runtime_daemon/daemon.py Daemon.validate_command | 正常消息被拒，或一个员工读写到别的目录 |
| 130 | 开轮前备好员工的记忆目录，目录有问题也不拦聊天 | runtime_daemon/daemon.py Daemon.attach_memory | 员工忘掉以前记住的东西；或记忆目录一有问题就整条消息不回 |
| 131 | 开轮前从镜像恢复会话文件，答完再镜像出去 | runtime_daemon/daemon.py Daemon.execute | 换节点后员工不记得之前聊了什么 |
| 132 | 把这一轮的环境变量和临时区交给驱动 | runtime_daemon/daemon.py Daemon.execute | 员工拿不到自己的凭据和会话信息，技能与平台工具全部报错 |
| 133 | 会话还在旧驱动里就发给旧驱动；换席位时旧驱动等在跑的请求结束 | runtime_daemon/daemon.py Daemon.driver_gen_for、reap_retired | 同一会话被两个进程同时跑，回答错乱；或换席位时正在回答的消息中断 |
| 134 | 把请求转给本机驱动，回答原样逐段送回 | runtime_daemon/daemon.py Daemon.execute | 用户收到空回答，或参数、环境变量丢失导致答非所问 |
| 135 | 驱动连不上或执行出错时，回一个明确的错误帧 | runtime_daemon/daemon.py Daemon.execute | 驱动崩了平台却不知道，用户转圈两分钟 |
| 136 | 驱动报错的状态码原样带回平台，平台再原样交给 worker | runtime_daemon/daemon.py Daemon.execute；coreman/core/runtime_nodes/transport.py | 驱动报错被当成正常回答流，用户看到空回答或乱码，而不是失败原因 |
| 137 | 会话锁：同一会话同时只放行一轮 | runtime_daemon/drivers/pkg/proc/lifecycle.go AcquireSession | 同一会话两轮并发，历史错乱、互相覆盖 |
| 138 | 四个驱动的对话入口真的去拿会话锁 | runtime_daemon/drivers/cmd/relay-*/main.go chatCompletionsHandler | 上一轮还没退干净下一条就开跑，两个 CLI 写同一个会话，回答串到一起或丢上下文 |
| 139 | 平台、节点、驱动三方的约定对得上：请求字段名、驱动启动参数、流式返回的字段 | coreman/core/relay/client.py to_body、sse.py ↔ runtime_daemon/daemon.py _start_driver ↔ runtime_daemon/drivers/pkg/openai/types.go | 任何一边改了名字，工作目录、会话号或正文就传不过去，用户收到空回答或丢了上下文；两边各自的用例都还是绿的 |

### 十、四个驱动把 AI 命令行的输出变成统一事件

| # | 步骤 | 代码位置 | 坏了用户看到什么 |
|---|---|---|---|
| 140 | Claude 启动参数：本轮系统提示词、权限模式、续接会话号 | runtime_daemon/drivers/cmd/relay-claude/process.go buildClaudeArgs | 员工不按人设和规则回答，或每条消息都像第一次见面 |
| 141 | Claude 用指定的模型、轮数上限、思考强度，在员工自己的目录里跑 | runtime_daemon/drivers/cmd/relay-claude/process.go buildClaudeArgs、launchClaude | 用错模型、几步就停，或在错误目录里找不到员工的文件和技能 |
| 142 | Claude：把文字、图片、文件拼成输入 | runtime_daemon/drivers/cmd/relay-claude/prompt.go buildPromptFromMessages | AI 看不到用户发的图片或文件，或问题原文被改坏 |
| 143 | Claude：子进程带上本轮变量，剔除上一人的凭据 | runtime_daemon/drivers/cmd/relay-claude/process.go cleanEnv | 用别人的身份读消息和文档（串人），或个人工具全部不可用 |
| 144 | Claude：续接会话；会话丢了带文字续接重建；真实报错原样给用户 | runtime_daemon/drivers/cmd/relay-claude/process.go startClaudeStreamOpts | 换机或清理后员工一直报错，或忘掉上下文；额度用完时变成空回答 |
| 145 | Claude：启动后一直不出字，看门狗杀掉并报错 | runtime_daemon/drivers/cmd/relay-claude/process.go launchClaude | CLI 卡死时用户一直转圈，直到平台总时限 |
| 146 | Claude：还没出字就先发响应头和保活，启动失败给出原因 | runtime_daemon/drivers/cmd/relay-claude/stream.go sseHandshake、waitClaudeReady | 启动慢一点就被当成连接错误，或启动失败只看到空回答 |
| 147 | Claude：事件译成正文、工具、错误，子代理的话不混进回答 | runtime_daemon/drivers/cmd/relay-claude/translate.go sseTranslator.feed | 回答为空、重复、混入子代理内容，或出错时什么都不显示 |
| 148 | Claude 中途崩溃、没给结果时，明确报没答完 | runtime_daemon/drivers/cmd/relay-claude/translate.go EmitFinishIfNoResult | 答到一半进程崩了，用户看到半截话且没有失败提示 |
| 149 | Claude：答完就让进程退出，还有后台任务时先交付回答 | runtime_daemon/drivers/cmd/relay-claude/live_proc.go claudeProc.observe | 回答已出完但一直转圈不结束，或后台任务被提前杀掉 |
| 150 | Claude：向用户提问时出提问卡并停下；中途补的话读到且只读一次 | runtime_daemon/drivers/cmd/relay-claude/translate.go feed；steer.go steer | 提问卡丢失，答完后员工忘了问过什么；补的话被忽略或执行两次 |
| 151 | Claude：累计用量折算成本轮用量，随结束帧带回 | runtime_daemon/drivers/cmd/relay-claude/session_meter.go perTurn | 用量越聊越大、额度统计错误，或用量丢失 |
| 152 | Codex 一轮：带系统提示词开轮，正文、工具、用量译成统一事件，失败和崩溃可见 | runtime_daemon/drivers/cmd/relay-codex/appturn.go drive、notify、completed | Codex 员工回答为空、混入子代理内容，或失败时没有提示 |
| 153 | Codex 续接：续原线程只发最新一条；线程丢了带文字续接重建 | runtime_daemon/drivers/cmd/relay-codex/codex.go buildCodexInput；stream.go canRebuildStaleThread | 员工忘掉上下文，或线程丢失后这个会话每条消息都报错 |
| 154 | Codex 保留进程复用：换人、换模型、换权限就关掉重开 | runtime_daemon/drivers/cmd/relay-codex/warm.go takeWarm；appturn.go launchAppTurn | 用上一个人的凭据操作（串人），或沿用过期令牌导致工具全部失败 |
| 155 | Codex 上下文快满时先压缩再答，并说明为什么慢 | runtime_daemon/drivers/cmd/relay-codex/compaction.go ensureCompaction | 长会话突然几分钟没反应，或直接报上下文超限 |
| 156 | Codex 附件存进工作目录，后面几轮还能读到 | runtime_daemon/drivers/cmd/relay-codex/main.go chatCompletionsHandler | 用户说“改一下刚才那张图”，员工说找不到文件 |
| 157 | Codex 把用户本轮发的图片交给模型 | runtime_daemon/drivers/cmd/relay-codex/appturn.go drive | 用户发图，Codex 员工看不到图，按没有图回答 |
| 158 | Codex 一轮结束时把累计用量折算成本轮用量 | runtime_daemon/drivers/cmd/relay-codex/stream.go turnUsage | 用量和额度统计越聊越大；回答本身不受影响 |
| 159 | OpenCode 一轮：事件译成统一事件并记下会话；失败、提前退出、起不来都可见 | runtime_daemon/drivers/cmd/relay-opencode/stream.go handleStreamResponse；serve.go | OpenCode 员工回答为空、一直转圈，或失败没有提示 |
| 160 | OpenCode：参数、输入、规则文件，会话丢了带文字续接重建 | runtime_daemon/drivers/cmd/relay-opencode/opencode.go buildInput、writeSystemFile | 用错模型、问题或附件没传进去、上下文丢失后每条都报错 |
| 161 | OpenCode 对话入口：把会话绑定、规则文件、环境变量、工作目录接到这一轮上 | runtime_daemon/drivers/cmd/relay-opencode/main.go chatCompletionsHandler；opencode.go launchOpencode | 每条消息都像新会话、不按人设回答、技能拿不到凭据、在错误目录里干活 |
| 162 | Antigravity 一轮：带规则和环境变量开轮，译成统一事件；没登录、提前退出都可见 | runtime_daemon/drivers/cmd/relay-antigravity/turn.go runTurn | Antigravity 员工回答为空、不按人设，或掉登录时没有提示 |
| 163 | Antigravity 续接：只发最新一条和变更的规则，会话丢了带文字续接重开 | runtime_daemon/drivers/cmd/relay-antigravity/main.go prepare、runWithFallback | 员工忘掉上下文，或会话丢失后一直报错 |
| 164 | 回答途中命令行长时间不出字，四个驱动定时发保活 | runtime_daemon/drivers/cmd/relay-*/ 的流式主循环 | 跑一条两分钟以上的命令，守护进程 120 秒读超时，用户收到中断，任务白跑 |
| 165 | 定期清理旧会话文件，不误删还在用的 | runtime_daemon/drivers/pkg/sessions/store.go cleanupOldSessions | 天天在用的会话几天后突然忘掉全部上下文 |

### 十一、结果流回平台，worker 边收边写

| # | 步骤 | 代码位置 | 坏了用户看到什么 |
|---|---|---|---|
| 166 | 节点把回答分批、连续编号，发失败的留着重发 | runtime_daemon/daemon.py FrameBatcher | 回答不再边写边出，或中间缺一段、序号错乱被平台拒收而失败 |
| 167 | 上报回答遇到平台重启或断网时退避重试 | runtime_daemon/daemon.py Daemon.api、send_frames | 平台发布重启或库短暂抖动时，所有正在回答的消息一起中断 |
| 168 | 平台收帧：重发的跳过，断号拒收，写库后马上叫醒 worker | coreman/api/routers/runtime_protocol.py frame | 回答重复一段或缺一段，或流式显示一顿一顿 |
| 169 | 平台收帧时核对调用属于这个节点 | coreman/api/routers/runtime_protocol.py frame | 别的节点能往不属于它的对话里写内容，回答串到别人那里 |
| 170 | worker 来不及读时让节点等（未读最多 128 片） | coreman/api/routers/runtime_protocol.py frame | worker 卡住时响应在库里无限堆积，拖慢整个数据库 |
| 171 | 正常结束：最后一帧把调用记为完成，剩下的读完才算完 | coreman/api/routers/runtime_protocol.py frame；coreman/core/runtime_nodes/transport.py ReverseStream | 回答已经写完，卡片却一直转圈到超时 |
| 172 | worker 按序号读，读一片删一片 | coreman/core/runtime_nodes/transport.py ReverseStream._read_batch | 回答文字顺序错乱，或同一段反复出现 |
| 173 | worker 读的时候续租，超过两分钟的回答不会被当成没人要 | coreman/core/runtime_nodes/transport.py ReverseStream._read_batch | 超过两分钟的回答都会被平台当成没人等而取消 |
| 174 | 节点报错后，正在等的 worker 立刻知道 | coreman/api/routers/runtime_protocol.py frame；coreman/core/runtime_nodes/transport.py ReverseStream | 执行中断被当成正常结束，用户拿到半截回答，看不到失败原因 |
| 175 | 流到一半 120 秒没有动静就结束，不无限等 | coreman/core/runtime_nodes/transport.py ReverseStream | 节点崩溃或断网后没人发终态，卡片一直转圈到总时限（可达数小时） |
| 176 | 把每一帧认成正文、思考、工具、用量或错误 | coreman/core/relay/sse.py | 节点明明回了内容，用户却收到空回答，或把报错当成正常回答 |
| 177 | 没有结束标记按失败处理；节点错误、繁忙、离线各有各的说法 | coreman/core/relay/client.py RelayClient.chat_stream | 收不到文字，半截回答被当成完整回答，或失败原因全变成连接失败 |
| 178 | 逐帧记进这一轮的结果，正文累加，工具之后另起一段 | coreman/runtime/worker/chat/converse.py _converse、_apply；stream_writer.py add_text | 回答缺失，变成空回复 |
| 179 | 边生成边按节流写库 | coreman/runtime/worker/stream_writer.py StreamWriter.flush | 整个过程一直停在「正在思考」，直到结束才一次性出现 |
| 180 | 每写一次版本加一，网关据此知道有新内容 | coreman/core/bus/streams.py update_state | 网关以为没有新内容，画面不再更新 |
| 181 | 写库时数据库短暂断开，等恢复后重写 | coreman/runtime/worker/stream_writer.py StreamWriter.flush | 数据库抖一下，正在生成的回答就中断报错 |
| 182 | 数据库短暂不可用：平台回 503，读到一半的流等恢复后接着读，节点也不取消 | coreman/api/errors.py；transport.py ReverseStream.read_batch；runtime_daemon/daemon.py hold_control_lease | 数据库重启几秒，所有正在回答的消息全部失败 |
| 183 | 凭证出站前先打码 | coreman/runtime/worker/stream_writer.py StreamWriter.visible | 凭证明文出现在聊天和对话记录里 |
| 184 | 回答途中同一人补的话，点了「现在就告诉它」：不占位置领取，送进正在跑的那一轮，只答一次 | coreman/runtime/worker/chat/steering.py；coreman/core/relay/client.py steer；runtime_daemon/daemon.py execute_steer | 补充的话没进这一轮，或读过之后又单独答一遍 |
| 185 | 到了硬性时限或长时间没动静就停掉，保留正文并说明原因 | coreman/runtime/worker/background.py tick；chat/converse.py _converse | 一直转圈，没有任何结论 |
| 186 | 失败分类：运行时报错、空回复、连接中断、被停止各有说明，已写出的正文保留 | coreman/runtime/worker/chat/classify.py _classify | 失败时收到空白，或只有一句笼统的「连接错误」，原因和半截正文都丢了 |
| 187 | 额度用完换成人话，按失败收尾 | coreman/runtime/worker/chat/classify.py；finalize.py _postprocess_rate_limit | 用户看到一句英文额度告示还打着完成标记，也不知道该怎么办 |

### 十二、收尾入库

| # | 步骤 | 代码位置 | 坏了用户看到什么 |
|---|---|---|---|
| 188 | 抢这条任务的终态，被别处收过尾的就收手，不发第二份 | coreman/runtime/worker/chat/finalize.py _finalize、_record_final | 同一条消息先收到「异常中断」又收到完整回答，或两份回答 |
| 189 | 对话记录和用量跟任务终态一起入库 | coreman/runtime/worker/chat/finalize.py _record_final；coreman/core/chat/chat_logs.py finish_turn | 查看页看不到这一轮，用量和额度统计少算 |
| 190 | 对话记录写失败不拖垮回答 | coreman/core/chat/chat_logs.py finish_turn | 记录写不进去时整条回复跟着失败，用户收不到答案 |
| 191 | 当时没写成的对话记录事后补写 | coreman/runtime/worker/chat/finalize.py _finalize 末尾 | 回答照常送达，但这一轮在记录里一直停在「进行中」，用量丢失 |
| 192 | 终稿写库并标记完成，带回此刻由谁负责投递 | coreman/runtime/worker/stream_writer.py StreamWriter.complete；coreman/core/bus/streams.py complete | 卡片一直转圈，或最后一段缺失 |
| 193 | 收尾时发现网关已放手，由 worker 把剩下的正文排进出站箱 | coreman/runtime/worker/chat/finalize.py _push_if_proactive | 网关重启或流失效后，后半段回答永远不来 |
| 194 | 不进模型的即时答复（没权限、命令回执、节点不可用）当场收尾 | coreman/runtime/worker/replies.py reply_once | 发命令或没有权限时卡片一直转圈 |

### 十三、发回给用户：飞书

| # | 步骤 | 代码位置 | 坏了用户看到什么 |
|---|---|---|---|
| 195 | 子进程被本机器人的通知叫醒，没通知时定时看 | coreman/runtime/gateway_feishu/child.py wait_for_notice | 流式更新和回答要等兜底轮询才动，明显变慢 |
| 196 | 子进程主循环：一轮轮推送，换凭证就退出，丢了租约先留着连接收消息 | coreman/runtime/gateway_feishu/child.py run_child、linger | 发布交接的空档里消息没人收，飞书几分钟后才重推，用户等很久才有回应 |
| 197 | 推送前核对租约并持有出站锁，新旧进程不会同时发 | coreman/runtime/gateway_feishu/transport.py fence、round | 发布交接时同一条回答出现两张卡片，或两个进程互相覆盖 |
| 198 | 只推本机器人还没收尾的回答 | coreman/runtime/gateway_feishu/transport.py _deliver | 用别的机器人的身份回复，或把别人的流提前收尾 |
| 199 | 建流式卡片并记下编号，换进程后不重发 | coreman/runtime/gateway_feishu/transport.py push、send | 同一个问题冒出两张卡片，或前一张永远转圈 |
| 200 | 卡片回复到提问的那条消息、那个会话 | coreman/runtime/gateway_feishu/transport.py push | 回答挂到别的消息下，或发进别的群，串到别人那里 |
| 201 | 新增正文写进卡片 | coreman/runtime/gateway_feishu/transport.py stream_update | 卡片停在占位状态，直到结束才出内容 |
| 202 | 流式模式被平台关掉就续开重写，快到 10 分钟提前续期 | coreman/runtime/gateway_feishu/transport.py put_text、renew_streaming、rebuild_stream | 长回答写到一半卡片不再更新 |
| 203 | 终稿整卡替换并标记收尾 | coreman/runtime/gateway_feishu/transport.py push、final_cards | 最后一段缺失，或已完成的回答被每轮反复重推 |
| 204 | 带表格、图表的卡片被拒收时，换成只有文字的卡 | coreman/runtime/gateway_feishu/transport.py plain_cards | 带表格或图表的回答发不出来 |
| 205 | 长回答拆成多张卡依次发 | coreman/core/feishu_cards/compile.py compile_reply；gateway_feishu/transport.py enqueue_cards | 长回答只看到第一张卡，后面全丢 |
| 206 | 一条回复出错只影响自己，连续失败后改发普通消息 | coreman/runtime/gateway_feishu/transport.py _deliver、enqueue_final | 一条坏回复堵住整个机器人的所有回复，或坏的那条永远没有结果 |
| 207 | 答案送达后撤掉「处理中」表情 | coreman/runtime/gateway_feishu/reactions.py typing | 已经答完，消息上仍显示处理中 |
| 208 | 中断的一轮卡片标红，群里提醒提问人一次 | coreman/runtime/gateway_feishu/transport.py enqueue_interrupt_notice | 回答断在半截，提问人不知道要回复「继续」 |
| 209 | 出站箱：发文字卡，被拒改普通消息，成功后标记已发 | coreman/runtime/gateway_feishu/transport.py consume_one | 续卡、失败提示、主动消息发不出，或同一条反复发 |
| 210 | 飞书接口令牌过期时，刷新后重试一次 | coreman/core/platforms/feishu.py FeishuClient.call | 令牌提前失效时，这个机器人的所有回复都失败 |

### 十四、发回给用户：企微

| # | 步骤 | 代码位置 | 坏了用户看到什么 |
|---|---|---|---|
| 211 | 找出有新内容的回答，各机器人各推各的，一个卡住不拖累别的 | coreman/runtime/gateway_wecom/service.py _stream_loop、_outbox_loop、_dispatch；coreman/core/bus/streams.py pending_for_bot | 答案写进库了但没推出去，用户一直转圈 |
| 212 | 把回答渲染成企微内容，不超过平台的长度上限 | coreman/core/wecom/stream_render.py render_wecom_stream | 正文被包进思考区看不见；超长被企微拒收，内容缺失 |
| 213 | 进行中的内容按节流推，没变不重复推 | coreman/runtime/gateway_wecom/pusher.py _progress | 用户看不到进度；或推得太密触发频控，后面的内容推不出去 |
| 214 | 答完发收尾帧，标记收尾，再放行选择卡 | coreman/runtime/gateway_wecom/pusher.py _finish、_send_frame | 一直转圈不结束，或终稿丢失；没标记则反复重推 |
| 215 | 发出后等平台回执，分清送达、被拒和结果未知 | coreman/runtime/gateway_wecom/ws_client.py send_confirmed、_handle_ack | 收不到确认，每帧等满 10 秒再重推，回答极慢或重复 |
| 216 | 推送时断线或没等到回执，不算已推，重连后重推 | coreman/runtime/gateway_wecom/pusher.py _send_frame | 网络抖一下，最后那段或整个终稿就没了，用户停在半截 |
| 217 | 平台回临时错误时，下一轮原样重推 | coreman/runtime/gateway_wecom/pusher.py _send_frame | 一次平台繁忙就把流判死，回答转成另发消息或内容重复 |
| 218 | 平台把流关掉后：没答完的交给 worker 主动推，答完的改走出站箱 | coreman/runtime/gateway_wecom/pusher.py note_stream_dead、hand_off、deliver_final | 长任务超过企微流时限后，答案静默丢失 |
| 219 | 收尾帧当场被判流失效，终稿改走出站箱 | coreman/runtime/gateway_wecom/pusher.py _on_dead | 超时后完成的回答直接消失，用户只看到半截 |
| 220 | 快到 10 分钟的时限时转后台，改用主动消息接着推，不重复不漏段 | coreman/runtime/worker/chat/opening.py _open；background.py tick、decide、finish | 企微上超过约 10 分钟的回答，后半段发不出来 |
| 221 | 转后台时给原消息补一帧收尾，只带已经交代过的那段 | coreman/runtime/gateway_wecom/pusher.py _push_row、_view_up_to | 原消息一直转圈；或同一段内容在流里和主动消息里各出现一次 |
| 222 | 出站箱：断线不领，被拒或没写出去的退避重试 | coreman/runtime/gateway_wecom/outbox_consumer.py consume、_handle | 后台任务结果、终稿补发、选择卡都收不到，或发错会话 |
| 223 | 企微写出去却没等到回执：按结果未知重试，不当成已送达 | coreman/runtime/gateway_wecom/outbox_consumer.py _handle | 断线那一刻的主动消息静默丢失，长任务答案收不到 |
| 224 | 同一会话的发送间隔和被限频后的等待 | coreman/runtime/gateway_wecom/outbox_consumer.py wait_seconds、_handle | 连发几段时触发企微限频，后面几段反复被拒，最后丢失 |
| 225 | 出站箱本身：同一条只入队一次，同一任务按先后发，失败退避、到上限放行后面的 | coreman/core/bus/outbox.py add、claim_next、_retry_or_fail | 重试收尾时同一条消息发两遍，或直接报错 |

### 十五、停止

| # | 步骤 | 代码位置 | 坏了用户看到什么 |
|---|---|---|---|
| 226 | 用户发「停止」：停掉自己问的那一轮，群里不碰别人的 | coreman/runtime/worker/commands.py do_stop | 发了停止还在继续，或把别人正在等的回答也停掉 |
| 227 | 飞书卡片上点「停止」：只认提问人，只停这一条 | coreman/runtime/gateway_feishu/reply_buttons.py _stop_click；coreman/runtime/worker/stream_stop.py handle | 点了停止没反应，或别人能停掉我的回答 |
| 228 | 停止请求传到正在跑的那一轮，worker 断开和节点的连接 | coreman/runtime/worker/service.py _cancel_loop、_apply_cancel；chat/converse.py _converse | 用户点停止后还在继续写 |
| 229 | 平台把调用记为取消，通知节点，之后的内容不再收 | coreman/core/runtime_nodes/transport.py ReverseStream.aclose；coreman/api/routers/runtime_protocol.py _collect、frame | 用户点了停止，节点还在继续干活、占着槽位 |
| 230 | 节点收到取消编号后真的停掉本机任务 | runtime_daemon/daemon.py Daemon.accept_poll | 用户点停止后，AI 继续在后台改文件、花额度，直到下一次有输出才停 |
| 231 | 四个驱动在连接断开时让 AI 命令行停下，不退就强杀 | runtime_daemon/drivers/cmd/relay-claude/stream.go abortTurn；relay-codex/stream.go；relay-opencode/stream.go；relay-antigravity/turn.go | 点了停止命令还在跑，或同会话下一条一直等 |
| 232 | 停止正好落在答完和收尾之间，仍按停止算 | coreman/runtime/worker/chat/finalize.py _record_final | 用户点了停止，仍然显示正常完成 |

### 十六、发布交接

| # | 步骤 | 代码位置 | 坏了用户看到什么 |
|---|---|---|---|
| 233 | 排空工具：接手的就绪了才请旧的排空，等它的任务、租约、连接都交完 | coreman/operations.py drain | 没有接手方就停掉旧进程，或在途回答被切断 |
| 234 | 升级脚本：先起新的，排空旧的，再停旧的 | deploy/coreman upgrade_worker、upgrade_gateway | 发布时在途回答被杀，消息漏收 |
| 235 | worker 排空：不再领新的，手上的做完，新消息由新 worker 接 | coreman/runtime/worker/service.py _heartbeat_loop、_claim_loop | 发布时回答中断，或新消息没人接 |
| 236 | worker 直接收到停止信号：等手上的做完再退 | coreman/runtime/worker/service.py on_shutdown | 每次发布，正在回答的对话全部断掉 |
| 237 | worker 等手上的做完时，继续写心跳 | coreman/runtime/worker/service.py _heartbeat_loop | 发布时超过 60 秒的在途回答被 scheduler 误判失联，用户收到“中断”，实际回答还在跑 |
| 238 | 企微网关排空：在答的补上收尾，断开连接，交还租约，新的接手不丢不重 | coreman/runtime/gateway_wecom/service.py _instance_loop、lease_drain；runner.py drain | 发布期间正在回答的消息一直转圈，或新实例迟迟接不上导致消息没人收 |
| 239 | 机器人很多时分批并发排空，在停机宽限内做完 | coreman/runtime/gateway_common/drain.py；gateway_wecom/service.py _drain_all | 机器人多时排到一半被强杀，剩下的回答卡住、答案整段重发 |
| 240 | 企微网关直接收到停止信号时也排空 | coreman/runtime/gateway_wecom/service.py on_shutdown | 普通重启不释放租约，新实例要等 30 秒过期才能连，期间消息收不到，在途回答卡住 |
| 241 | 新网关接管上一任没推完的回答：企微改主动消息补齐，飞书沿用同一张卡 | coreman/runtime/gateway_wecom/pusher.py _takeover；gateway_feishu/transport.py fence | 发布或重启时正在回答的对话卡住，永远没有结果 |
| 242 | 企微接管时 worker 恰好先收了尾，终稿由新网关自己送 | coreman/runtime/gateway_wecom/pusher.py _takeover | 网关重启那一刻刚答完的消息，用户永远收不到 |
| 243 | 飞书先连后断：旧连接留到新网关连上再断 | coreman/runtime/gateway_feishu/service.py on_shutdown、hand_off；gateway_common/lease_loop.py _orphans_to_cut；child.py give_up_app_lock | 每次发布都有一段时间没人收消息，发布期间的消息晚几分钟才回 |
| 244 | 节点关停：刚领到的交还平台，再停掉驱动 | runtime_daemon/daemon.py Daemon.accept_poll、stop_work | 节点升级那一刻领到的消息没人处理，或旧驱动残留继续跑 |
| 245 | 驱动收到停止信号或守护进程没了时，把 AI 命令行整组收掉 | runtime_daemon/drivers/pkg/proc/lifecycle.go Serve；proc.go KillGroup | 节点重启后残留的 CLI 继续跑旧任务，内存耗尽，会话文件被两个进程写 |

### 十七、出故障后的恢复

| # | 步骤 | 代码位置 | 坏了用户看到什么 |
|---|---|---|---|
| 246 | worker 每轮给在跑的任务写心跳，被判失联或取消的就地停手 | coreman/runtime/worker/service.py _heartbeat_loop；context.py on_heartbeat | 长回答被误判失联而中断；或已被回收的任务还在写，用户看到两份结论 |
| 247 | scheduler 同时只有一个在看护，主退出后备用接手 | coreman/runtime/scheduler/service.py _leader_loop、_try_lock | 没人处理掉线的任务，被杀的对话永远转圈；或两边同时处理，用户收到重复说明 |
| 248 | 刚接手看护先等满 60 秒，再判谁失联 | coreman/runtime/scheduler/service.py _tick_loop | 数据库或 scheduler 重启后，把正常在跑的对话全部判死；或从不处理掉线的任务 |
| 249 | worker 被杀后收掉它的任务，保留半截内容并告诉用户 | coreman/runtime/scheduler/reaper.py reap_lost_tasks、_tell_user | worker 被杀后用户永远转圈，同一会话后面的消息也被堵住 |
| 250 | 任务已结束但回答没收尾的，补上终稿 | coreman/runtime/scheduler/reaper.py recover_terminal_streams | 答案已经写好，卡片却一直转圈 |
| 251 | 网关死在等回执时，那条出站消息放回队列 | coreman/core/bus/outbox.py recover_abandoned | 这条回答永远发不出，排在后面的卡片也被挡住 |
| 252 | 看护每一轮真的调用补终稿、放过期租约、回收出站消息 | coreman/runtime/scheduler/reaper.py run_tick | 函数本身都对，但没人调用：答完的卡片一直转圈，出站消息永远发不出，死掉的网关没人接替 |
| 253 | 死网关的租约会被放掉，过期的会话和旧回答流会被清掉 | coreman/runtime/scheduler/reaper.py release_stale_leases、cleanup_sessions、cleanup_streams | 网关死后机器人没人接管，或库越来越大拖慢所有人 |
| 254 | 还活着的网关租约不会被误放 | coreman/runtime/scheduler/reaper.py release_stale_leases | 误放活着的租约，所有机器人每 15 秒掉一次线 |
| 255 | 还在聊的会话不会被误清 | coreman/runtime/scheduler/reaper.py cleanup_sessions | 还在聊的会话被清掉，每分钟忘一次上下文 |
| 256 | worker 崩溃后，没人等的调用由节点心跳收掉 | coreman/api/routers/runtime_protocol.py heartbeat | worker 重启后旧调用留在库里，占着节点的等待名额 |
| 257 | worker 崩溃后，节点上还在跑但没人等的调用由领取接口取消 | coreman/api/routers/runtime_protocol.py poll | worker 重启后，节点继续跑没人要的回答，和重跑的那一轮同时改同一个工作目录 |
| 258 | 节点和平台失联超过 40 秒，停掉在跑的对话；短暂抖动不停 | runtime_daemon/daemon.py Daemon.watch_control_lease | 断网后节点继续执行，恢复后和重试的那一轮重复干活 |
| 259 | 节点放弃的调用，平台记为失败，不重新派一遍 | coreman/api/routers/runtime_protocol.py poll | 失联后用户等到超时才知道，或同一条消息被再执行一遍 |
| 260 | 节点恢复连接后，上报自己放弃了哪些调用 | runtime_daemon/daemon.py Daemon.poll_once | 平台不知道节点已放弃，用户多转圈到 120 秒读超时 |
| 261 | 等待领取期间节点被停用：取消在跑的，不再派活 | coreman/api/routers/runtime_protocol.py _collect | 停用节点后，最多 25 秒内还会把新消息派给它 |

### 十八、整链路

| # | 步骤 | 代码位置 | 坏了用户看到什么 |
|---|---|---|---|
| 262 | 企微整链路：真网关加真 worker，一条消息从收到到答完，再点停止（运行时是假的） | coreman/runtime/gateway_wecom/service.py；coreman/runtime/worker/service.py | 任何一处接线断开，用户都收不到回答 |
| 263 | 飞书整链路：真网关加真 worker，从收到到答完 | coreman/runtime/gateway_feishu/、coreman/runtime/worker/ | 飞书这边任何一处接线断了 |
| 264 | 真实节点整链路：守护进程、真驱动、平台三方往返 | tests/api/test_runtime_daemon_e2e.py | 平台和节点之间任何一处接线断了，全员收不到回答 |

### 容易漏的细节

| 细节 | 代码位置 | 坏了用户看到什么 |
|---|---|---|
| worker 把连接池和数据库监听交给反向通道 | coreman/runtime/worker/service.py WorkerService._start | 每条消息都另开数据库连接、靠轮询等结果，回答变慢，高峰时连接不够用 |
| 员工自己设定的总时长真的生效 | coreman/runtime/worker/chat/converse.py _converse | 长任务被提前掐断，或该停的一直不停 |
| 排队久了，在进度里告诉用户等了多久 | coreman/runtime/worker/chat/opening.py QUEUED_NOTICE_SECONDS | 用户等了很久，却不知道是在排队 |
| 飞书网关拉起子进程时，参数顺序对 | coreman/runtime/gateway_feishu/service.py _supervise | 子进程认错机器人，所有飞书机器人都连不上 |
| 飞书收到格式不对的事件时丢掉并记日志，不抛错 | coreman/runtime/gateway_feishu/inbound.py normalize_event | 同一条坏事件被飞书反复重推 |
| 企微只取本机器人的待推回答 | coreman/core/bus/streams.py pending_for_bot | 用别的机器人的连接去推，回答推不出去 |
| 判断接手方就绪时，要看心跳是不是新的 | coreman/operations.py ready | 接手的进程已经死了还当它在线，发布时把旧的停掉后没人干活 |
| worker 等到宽限期满，取消还没做完的任务 | coreman/runtime/worker/service.py on_shutdown | 进程被强杀，回答断掉且没有任何说明 |
| 恢复一批掉线任务时，单件失败不拖垮整批 | coreman/runtime/scheduler/reaper.py reap_lost_tasks | 一件坏任务让所有掉线的对话都没人收尾 |
| 定期清理旧记录时，不删最近的任务 | coreman/runtime/scheduler/reaper.py 历史保留清理 | 刚完成的任务被删，查不到记录 |
| 每次写正文后发出「有新内容」通知 | coreman/core/bus/streams.py update_state、complete | 功能还在，但网关只能靠定时查看，更新变慢 |
