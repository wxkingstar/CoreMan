# 管理命令

管理后台的操作都可以在服务器上用命令完成：AI 员工（含记忆、工作目录、飞书应用、群聊旁听）、技能、技能审批、业务系统、团队与用户、运行时与任务总线、定时任务、公告、平台设置、模型目录、平台应用、接口调用方、审计日志、统计、对话记录与任务，以及个人的提醒、凭证与授权。没有专用命令的接口可以用 `api` 命令直接调。

## 运行方式

命令在 API 镜像里运行，不需要额外配置：

```bash
# 单机 Compose：经部署脚本在一次性 migrate 容器里执行
./deploy/coreman bots list --as alice

# Kubernetes 或已在运行的容器：镜像里自带 coreman 入口
kubectl exec deploy/<api 部署名> -- /app/.venv/bin/coreman bots list --as alice
```

`--as` 指定以哪位成员的身份操作，填登录名；也可以设置环境变量 `COREMAN_CLI_USER` 作为默认值。部署脚本会把宿主机上的 `COREMAN_CLI_USER` 带进容器，写进 `.env` 也可以。

命令不走网络，也不另写一套业务逻辑：它在进程内启动同一个 API 应用，为这位成员建一个短期管理台会话（`auth_method = cli`），请求交给管理后台的同一套接口处理，结束时吊销会话。所以：

- 权限与管理后台一致。例如改 AI 员工配置只有创建者和协作者能做，平台管理员也不行；要改别人的员工，先用 `bots member-add` 把自己加为协作者，或以创建者身份操作。
- 每次修改都记在审计日志里，操作人是 `--as` 的成员，IP 为 `127.0.0.1`。
- 校验、乐观锁与变更通知都照常生效：运行中的 worker 和网关会像在后台点按钮一样收到变更。

能在 API 容器里执行命令的人本来就能读数据库和密钥，`--as` 可以填任何在职成员，不构成额外的权限。

## 在自己电脑上使用

成员也可以在自己电脑上用同一套命令，以本人身份操作远程 CoreMan，权限与审计和在管理台里一样：

```bash
uv tool install git+https://github.com/wxkingstar/CoreMan
coreman login --server https://coreman.example.com   # 浏览器里登录并确认授权
coreman whoami
coreman bots list --mine
coreman logout                                        # 吊销授权并删掉本机令牌
```

- 登录走 CoreMan 的 OAuth 授权码流程（PKCE，回调到本机 `127.0.0.1` 的临时端口），scope 为 `api`。令牌保存在 `~/.config/coreman/credentials.json`（权限 0600，可用 `COREMAN_CONFIG_DIR` 改目录），访问令牌过期前自动续期。
- 不写 `--as`、也没设 `COREMAN_CLI_USER` 时走远程模式；写了就是上文在服务器上运行的方式。
- 远程模式算「本人不在场」：只对管理台登录开放的操作（建 API 令牌、个人凭证、个人助理的加密内容等）不能用。
- 管理台「我的 API 令牌」页的「本机应用授权」里能看到并撤销这次登录。

在服务器上以 `--as` 运行时，管理台会话的 User-Agent 记下执行命令的系统账号与主机（`coreman-cli (账号@主机)`），审计可以据此追到真正操作的人。

## 通用约定

- AI 员工可以写标识（`bot_key`）、名称或 id；成员可以写登录名、邮箱、姓名或 id；团队可以写 slug、中文名或 id；技能写名称或 id；业务系统写标识；审批写 id，写开头几位就够。名称有重名时命令会列出候选，请改用标识。
- 列表默认打印对齐的表格，详情打印「字段 值」；加 `--json` 输出接口返回的原始数据，便于配合 `jq`。
- `set` 类命令只改命令行上给出的字段，其余保持不变。
- 删除类操作和「对所有人放开」的操作必须加 `--yes`。
- 成功退出码为 0；接口报错时把错误信息打印到标准错误，退出码为 1。
- 敏感值（环境变量、环境组变量）只显示脱敏值；修改其中一项时，其余项靠脱敏值保留原值，明文不会经过终端。

## AI 员工

```bash
coreman bots list [--keyword 词] [--platform wecom|feishu] [--status enabled|disabled] [--team 团队] [--mine]
coreman bots show sales_bot
coreman bots prompt sales_bot > prompt.md          # 导出系统提示词
coreman bots set sales_bot --prompt-file prompt.md # 改完写回
coreman bots set sales_bot --model 模型 --effort high --verbosity 2 --team sales --rich-cards on
coreman bots enable|disable sales_bot
coreman bots delete sales_bot --yes
```

`set` 支持 `--name`、`--description`、`--model`、`--effort`（`default` 为模型默认）、`--verbosity`、`--team`（`none` 为不属于任何团队）、`--prompt-file`（`-` 为标准输入）、`--welcome`（空字符串清除）、`--rich-cards`、`--timeout`、`--auto-switch`（额度用完时自动换运行时的范围：`on` 都可以换、`same_model` 只换到还能用当前模型的席位或同一种 AI 的实例、`seat_only` 只换席位、`off` 不换；个人助理固定为 `seat_only`）、`--pin-model on|off`（固定模型：平台替它换运行时——自动切换、调度员代换、迁出节点、重新分配——只换到提供当前模型的同一种 AI，没有余量也不换到另一种 AI；人手动切换不受限）。切换运行时见下文 `switch-relay`。

自动切换记录（AI 委员会与平台管理员；全平台档位用 `coreman settings set auto_switch_mode=off|observe|on` 设置，默认 `observe` 只记录、什么都不动）：

```bash
coreman bots auto-switch-log                                  # 最新的在前，默认 50 条
coreman bots auto-switch-log --bot sales_bot --outcome observed --since 2026-01-01T00:00:00Z
coreman bots auto-switch-log --trigger manual_evacuate --until 2026-01-02T00:00:00Z
coreman bots auto-switch-log --gates                        # 档位与相关开关此刻的状态
```

每行是一次决定：时间、员工、原因、从哪个运行时与席位、会换到（或已换到）第几层的哪里、结果。见 `docs/features/runtime-auto-switch.md`。

环境变量：

```bash
coreman bots env sales_bot
coreman bots env-set sales_bot API_BASE=https://example.com TIMEOUT=30
coreman bots env-unset sales_bot TIMEOUT
```

进行中的任务（开始时间、触发人）：

```bash
coreman bots active-tasks sales_bot
```

协作者与使用白名单（白名单为空表示所有人都能使用）：

```bash
coreman bots members sales_bot
coreman bots member-add sales_bot alice bob
coreman bots member-remove sales_bot bob
coreman bots allowed sales_bot
coreman bots allowed-add sales_bot alice
coreman bots allowed-remove sales_bot alice
coreman bots allowed-clear sales_bot
```

`allowed-remove` 移空白名单时会拒绝执行，因为那等于对所有人放开；确实要这样请用 `allowed-clear`。

飞书应用可用范围（读写的是飞书线上实际生效的名单，增删立即生效，不需要发布版本）：

```bash
coreman bots visibility sales_bot
coreman bots visibility-add sales_bot alice bob --dept 销售部
coreman bots visibility-remove sales_bot bob --dept /公司/销售部
coreman bots visibility-all sales_bot --yes
```

成员写登录名、邮箱、姓名或 id，须有飞书账号；部门写名称、完整路径、飞书部门 ID 或 id，须是同步进来的飞书通讯录部门。当前全员可用时，`visibility-add` 会拒绝执行，因为添加名单等于收窄范围；确实要只给这些人用请加 `--restrict`。读写优先用飞书登录应用，它没有权限时用机器人自己的应用（`visibility` 的「权限来源」一行写明）；两边都没有权限时命令会提示如何开通（见[飞书接入](feishu.md)）。

技能与业务系统授权：

```bash
coreman bots skills sales_bot          # 「来源」列：全局 / 随系统 / 手动
coreman bots skill-install sales_bot query --env-group erp --var API_KEY=… [--keep-code]
coreman bots skill-uninstall sales_bot query
coreman bots systems sales_bot
coreman bots system-grant sales_bot crm [--write | --read-only] [--comment 说明]
coreman bots system-revoke sales_bot crm
```

内部技能（`security_level = internal`）的安装会提交审批，见下文「技能审批」。`system-grant` 不加 `--write` / `--read-only` 时保留原有的写权限设置。

新建 AI 员工。凭证三选一：手填 `--cred`、`--scan` 扫码创建，或用已经完成的扫码会话（`--registration` 飞书、`--provision` 企业微信）：

```bash
coreman bots create demo-bot --platform feishu --name 演示助手 --model 模型 \
  --working-dir /data/skills/demo-bot --runtime 运行时 --scan
coreman bots create demo-wecom --platform wecom --name 演示助手 --model 模型 \
  --working-dir /data/skills/demo-wecom --cred bot_id=xxx --cred secret=xxx
```

可选参数与 `set` 基本一致：`--team`、`--description`、`--prompt-file`、`--effort`、`--verbosity`、`--timeout`、`--welcome`、`--rich-cards`、`--dev-mode`、`--env KEY=VALUE`（可重复）、`--disabled`（建好后先停用）。不写 `--runtime` 时暂不分配运行时。

`--scan` 先按同样的配置试建一次（标识重复、目录被占会在扫码前就报错），然后打印扫码链接，按服务端给的间隔轮询，扫码完成后建员工；超过 `--wait` 秒（默认 600）会取消扫码会话。默认复用本人之前扫码建好、还没用掉的应用，不想复用加 `--no-reuse`。也可以把扫码和建员工拆开：

```bash
coreman bots feishu-scan-start --name 演示助手 [--description 描述] [--no-reuse]
coreman bots feishu-scan-status 会话id
coreman bots feishu-scan-cancel 会话id
coreman bots wecom-scan-start [--no-reuse]        # 打印的是二维码内容
coreman bots wecom-scan-status|wecom-scan-cancel 会话id
```

记忆（改动先存在平台上，`memory-deploy` 后才写到运行时；记忆写文件名或 id 开头几位）：

```bash
coreman bots memories demo-bot [--deleted]
coreman bots memory-show demo-bot meeting.md
coreman bots memory-add demo-bot meeting.md 内容.md --name 例会 [--description 描述] [--type 类型]
coreman bots memory-set demo-bot meeting.md --content-file 内容.md --type project
coreman bots memory-delete demo-bot meeting.md --yes
coreman bots memory-collect demo-bot              # 从运行时回收到平台
coreman bots memory-deploy demo-bot --yes         # 覆盖同名文件、删除已删记忆
```

工作目录（只有员工的创建者和协作者能看，平台管理员也不行）：

```bash
coreman bots workspace demo-bot                   # 目录与状态
coreman bots workspace-files demo-bot [子目录]
coreman bots workspace-cat demo-bot AGENTS.md > AGENTS.md
coreman bots workspace-write demo-bot AGENTS.md AGENTS.md   # 不写文件则读标准输入
coreman bots workspace-write demo-bot notes/new.md 文件 --new
coreman bots workspace-git-status demo-bot
coreman bots workspace-git-diff demo-bot src/app.py
coreman bots workspace-init demo-bot              # 初始化或重试初始化
coreman bots workspace-archives demo-bot          # 转存到对象存储的旧交付物与下载链接
coreman bots workspace-usage demo-bot             # 占用构成、换机提醒、久置 worktree、留在别的节点上的旧副本
```

`workspace-write` 只能写 UTF-8 文本（不超过 1 MiB），会带上读到的文件哈希，读写之间文件被改过会拒绝；`--new` 只新建，目标已存在时失败。员工正在执行任务或工作目录正在迁移时不能写。

切换运行时或模型。不加 `--yes` 只打印预览（目标目录是否存在、是否为空、归属、原运行时是否在线等），确认后加 `--yes` 执行：

```bash
coreman bots switch-relay demo-bot 运行时 [--model 模型] [--mode copy|existing] [--dir 目录]
coreman bots switch-relay demo-bot 运行时 --model 模型 --yes
coreman bots switch-relay demo-bot 运行时 --background --yes   # 排成后台作业（同管理台），打印作业 id
coreman bots switch-job demo-bot 123 [--wait 600]             # 进度与结论；--wait 等到结束
coreman bots switch-cancel demo-bot 123                       # 排队中或等员工手上这一轮时可取消
```

运行时写名称、节点名或 id；只换模型时写当前运行时。`--mode copy`（默认）把工作目录复制过去，`existing` 使用目标上已有的目录；原运行时离线时，`--allow-stored-memory` 允许用平台上的记忆快照（只能配合 `existing`）。

不加 `--background` 时在这一次请求里迁移完，目录大时可能要等很久。加了之后由 worker 执行：等员工手上这一轮结束再迁移，命令立即返回作业 id；`--background --yes` 不先预览目标目录，`--dir` 不填时按原目录名。`switch-job` 结束且切换成功时退出码为 0，被规则挡下、失败或取消时为 1，加了 `--wait` 却没等到结束也是 1；开始迁移后取消不了，会跑完为止。只换模型时 `--background` 不起作用，当场完成。

审批人（为空表示由发起人自己确认）：

```bash
coreman bots approvers demo-bot
coreman bots approvers-set demo-bot alice bob     # 整体替换
coreman bots approvers-set demo-bot               # 清空
```

可以求助的真人同事与 AI 员工互助（目前只支持飞书员工；同事须已绑定飞书）：

```bash
coreman bots humans demo-bot
coreman bots human-options demo-bot --keyword 张
coreman bots human-add demo-bot alice --responsibility "负责库存口径"
coreman bots human-set demo-bot alice --enabled off   # 暂停会取消进行中的求助
coreman bots human-remove demo-bot alice --yes
coreman bots bot-help demo-bot
coreman bots bot-help-set demo-bot off                 # 关闭会取消进行中的求助
```

API 驱动（目前只支持飞书员工；群别名在群里用 `/api 绑定 <别名>` 绑定）：

```bash
coreman bots api-access demo-bot
coreman bots api-access-set demo-bot on
coreman bots api-alias-remove demo-bot 值班群 --yes
```

群聊旁听：

```bash
coreman bots observe-set demo-bot --mode shadow --scope "库存与发货问题" [--role member|dispatcher]
coreman bots observe-set demo-bot --unprompted-tokens on|off   # 没人点名的轮次是否也下发 env / mcp 系统的令牌
coreman bots observe-decisions demo-bot [--chat 群id] [--would-speak|--silent] [--limit 50] [--before 记录id] [--messages]
coreman bots observe-review demo-bot 记录id should|should_not|none
coreman bots alert-source-list demo-bot
coreman bots alert-source-add demo-bot --chat 群id --sender-union-id 机器人union_id --service-user svc-demo [--dedupe-seconds 600]
coreman bots alert-source-set demo-bot 来源id [--service-user svc-demo] [--dedupe-seconds 600] [--enable|--disable]
coreman bots alert-source-remove demo-bot 来源id
```

开启旁听前须填旁听职责说明，且飞书应用要有「获取群组中所有消息」权限，见下面的 `observe-permission` 与 `feishu-app-scan --observe`。

没人点名的轮次（主动插话、调度；告警触发的轮次不算）由没人确认过的群消息触发，默认不签发令牌下发方式为 `env`、`mcp` 的业务系统令牌，本轮块会告诉 AI 员工这些系统本轮不可用、需要时请对方 @ 它再问；平台代理（`proxy`）的系统不受影响。`--unprompted-tokens on` 让这个员工恢复为照常下发：开启后，没人点名时它也会以消息作者的身份拿到这些系统的令牌，默认关闭更安全。哪些员工开着见 `systems delivery`。

飞书应用管理。名称、描述、图标和机器人菜单改完要发布新版本才生效；斜杠指令即时生效：

```bash
coreman bots feishu-app demo-bot                  # 应用信息、缺少的权限、版本
coreman bots feishu-app-base demo-bot --name 名称 --description 描述 [--help-url https://example.com/help]
coreman bots feishu-app-bot demo-bot --get-started 引导语 [--menus-file menus.json | --no-menu] [--menu-strategy 1|2|3]
coreman bots feishu-app-avatar demo-bot icon.png
coreman bots feishu-app-scopes-apply demo-bot     # 申请缺少的权限
coreman bots feishu-app-publish demo-bot --changelog "更新说明" [--remark 申请理由] [--version 1.2.0] --yes
coreman bots feishu-app-scan demo-bot [--observe] [--visibility]   # 扫码补齐权限
coreman bots observe-permission demo-bot
coreman bots feishu-commands demo-bot
coreman bots feishu-command-add demo-bot sum "总结本群讨论" [--icon xxx_outlined]
coreman bots feishu-command-set demo-bot sum --description "总结"
coreman bots feishu-command-delete demo-bot sum --yes
coreman bots feishu-command-defaults demo-bot     # 补齐内置指令
```

`--menus-file` 是菜单 JSON 数组，字段与 `feishu-app demo-bot --json` 输出里 `versions.online.bot.menus` 相同，整体替换并开启菜单。`feishu-app-publish` 默认版本号为在线版本加一，申请理由默认同更新说明。

运行环境检查与技能 MCP 登录：

```bash
coreman bots health-report demo-bot               # 只读检查，报告流式输出，最长约 5 分钟
coreman bots mcp-login demo-bot 技能               # 打印授权链接与会话
coreman bots mcp-login-complete demo-bot 技能 会话 '授权后浏览器地址栏里的完整地址'
coreman bots mcp-logout demo-bot 技能
```

`health-report` 要求操作人已绑定该员工所在平台的身份。

## 技能管理

```bash
coreman skills list [--status enabled|disabled]
coreman skills show query
coreman skills enable|disable query
coreman skills set query --category 数据 --security-level internal --security-prompt-file policy.md
coreman skills upgrade query          # 为已安装该技能的所有 AI 员工重装
coreman skills global file-share on   # 设为全局技能：所有普通 AI 员工自动安装
coreman skills global file-share off [--keep]  # 取消全局；--keep 保留各员工上的副本
coreman skills delete query --yes
coreman skills sources
coreman skills source-sync tools      # 从来源仓库同步技能目录
coreman skills presets
coreman skills preset-set erp --label ERP --var DB_HOST=db.example.com --unset OLD_KEY --tag 生产
```

启停或修改技能会让待审申请与排队中的安装作废，须重新申请。`skills sync URL --source KEY` 是不经管理 API 的运维同步命令，仍可使用。

新建技能、维护来源、导出环境变量与本地安装：

```bash
coreman skills create report --source tools --category data [--security-level internal] [--repo URL] [--enable]
coreman skills create figma --source tools --install-type mcp --mcp-config-file mcp.json --mcp-oauth on
coreman skills source-add tools --label 工具 --git-url https://git.example.com/team/skills.git --token-file - --category data=数据
coreman skills source-set tools --label 工具箱 [--git-url URL] [--username 用户名] [--token-file 文件] [--remove-token] [--sort 10]
coreman skills env-exports report [--db erp] [--data-source mysql|doris] > report.env
coreman skills local-install report   # 打印一条在本机安装技能的命令
```

`create` 默认新建为停用，加 `--enable` 直接启用；与已删除的技能同名时等于恢复并按本次内容重新配置。新建来源和技能、修改来源需要 AI 委员会或平台管理员角色。访问令牌只从文件或标准输入（`-`）读，不出现在命令行和输出里；`source-set` 不给 `--token-file` 时保留原令牌，改了仓库地址则须重新给令牌或 `--remove-token`。`--category` 会替换来源的全部分类。

需要 OAuth 的 MCP 技能可以打开账号池，由平台统一授权（见 [技能管理](skills-management.md) 的「账号池」）：

```bash
coreman skills mcp-pool figma [on|off]          # 查看账号池；on/off 打开或关闭
coreman skills mcp-pool-login figma             # 打印授权链接和下一步命令
coreman skills mcp-pool-login-complete figma <会话> '回调地址' [--label 设计1]
coreman skills mcp-pool-account figma 设计1 [--label 新名称] [--enabled on|off]
coreman skills mcp-pool-remove figma 设计1 --yes
```

`env-exports` 把技能的固定环境组和所选数据库合并成 `export` 语句，输出的是明文，只有平台管理员能用，每次导出都记审计。`local-install` 所有成员都能用，命令里的令牌绑定本人和技能，30 分钟内有效，只支持 Git 安装的已启用技能。

<!-- 以下各章接在「## 团队与用户」之后、「## 其余操作」之前 -->

## 技能审批

需要 AI 委员会或平台管理员角色。

```bash
coreman approvals list [--all]       # 默认只看待审
coreman approvals show 3f2c1ab0
coreman approvals approve 3f2c1ab0 [--db erp] [--security-prompt-file policy.md] [--comment 意见]
coreman approvals reject 3f2c1ab0 --comment 原因
```

`approve` 不加 `--db` 时批准申请的全部数据库范围；`--db` 可以收窄，不能超出申请范围。

## 业务系统

管理系统本身与「开放给哪些 AI 员工」需要 AI 委员会或平台管理员角色；给某个员工授权用上文的 `bots system-grant`。

```bash
coreman systems list [--environment production|test]
coreman systems show crm
coreman systems create crm --name CRM --base-url https://crm.example.com --openapi-url https://crm.example.com/openapi.json
coreman systems set crm --delivery proxy --test-url https://crm.example.com/api/me
coreman systems set browser --secrets-url http://browser-bridge.demo.svc --secrets-key -   # 浏览器取密接口：服务端地址与服务密钥（从标准输入读，只写不读）
coreman systems set crm --own-approval on   # 系统自带审批：契约声明 approval: system 的 write 操作不再发确认卡
coreman systems set auth_test --test-write-confirm on   # 测试环境写入也要确认：任务里写测试系统本来直接执行，登录、权限类系统打开
coreman systems create crm_test --name 'CRM（测试环境）' --environment test --base-url https://crm.test.example.com
coreman systems enable|disable crm
coreman systems allow crm sales_bot support_bot
coreman systems allow crm sales_bot --yes  # 已开放给全部员工时，改成只开放给列出的员工，并收回其他员工的授权
coreman systems disallow crm support_bot   # 同时收回该员工的授权
coreman systems allow-all crm --yes
coreman systems delivery [--mode env|mcp|proxy]   # 盘点：各系统的令牌下发方式和用得到它的 AI 员工
coreman systems detach-mcp crm --bot-id <员工UUID> --if-match <系统版本> --skill-revision <技能修订号> --description '客户查询' --yes
coreman systems refresh crm                # 以自己的身份重新拉取操作目录，没拉到时退出码为 1
coreman systems test crm                   # 以自己的身份签测试令牌访问测试地址
coreman systems delete crm --yes
```

`detach-mcp` 仅供平台管理员在所有 worker 升级后执行。先用 `systems delivery --mode mcp --json` 核对该系统所有显式授权记录（`source=grant`），逐人重复 `--bot-id`。用 `systems list --json` 的 `version` 和 `skills show <技能名> --json` 的 `revision` 校验版本。名单或版本变化、名单内存在写授权时整批拒绝。停用员工和他人的个人助理保留原授权。

新登记的系统不开放给任何员工，默认使用线上环境（`--environment production`）。仿真环境用 `--environment sand`（标识惯例为 `<线上标识>_sand`），直接读写线上数据。测试环境用 `--environment test`（标识惯例为 `<线上标识>_test`）。`refresh` 与 `test` 以 `--as` 成员的身份签发业务令牌，这位成员需要在业务系统里有身份（邮箱前缀能唯一确定）。

改为平台代理（`--delivery proxy`，新建时也一样）要求系统已填 OpenAPI 地址；已有系统从别的方式切过来时，操作目录当前不可用（`systems show` 里目录状态为 `error`）也会被拒绝，先让目录拉取成功再切。否则切过去之后 AI 员工只会被告知这个系统「无法调用」。改回 `env`、`mcp` 没有这些要求。

`delivery` 按「系统 × 用得到它的 AI 员工」列出（只列已启用的系统和员工，授权口径与每轮签发令牌时一致；别人的个人助理不列），切换下发方式前用它看影响面：

- 来源区分显式授权、默认全员和个人助理自动开放。迁移系统 MCP 时只核对显式授权名单。
- 允许写入：只对平台代理的系统有意义，其余显示 `-`。
- 运行时节点、节点支持目录：员工所在节点是否已升级到能挂载操作目录。显示「否」的员工，系统切成平台代理后就用不了，先升级节点。
- 没人点名也下发：这个员工是否开了上文的 `--unprompted-tokens`。

`--mode` 只看某一种下发方式的系统，`--json` 输出同样的字段供脚本处理。

AI 员工经平台代理提交的批量写操作，可以在这里查看近期批次并停止其中一个：

```bash
coreman systems batches                    # 发起时间、AI 员工、发起人、系统与操作、状态、进度、各结果的项数
coreman systems batch-items 3f2c1ab0 [--status ok|failed|unknown|skipped|pending] [--page 2] [--per-page 50]
coreman systems batch-stop 3f2c1ab0 --yes  # 批次 id 可以只写开头几位
```

一批的项数超过阈值时，开始执行的那一刻可以向 Webhook 发一次提醒（平台管理员设置，说明见 [业务系统目录](business-system-catalog.md)「批量写操作」）：

```bash
coreman systems batch-alert                # 地址只显示主机名，请求头只显示名称
coreman systems batch-alert-set --enabled on --threshold 1000 --timezone Asia/Shanghai \
  --url-file url.txt --header-file X-API-Key=- --template-file alert.json
coreman systems batch-alert-test           # 按已保存的设置发一条，并显示对方的响应
```

地址和请求头的值只从文件或标准输入读，不回显；没给的沿用原值，更换主机时须重新给请求头的值。

`batches` 只列元数据；每一项的写入参数、HTTP 状态与结果摘要用 `batch-items` 分页看，查看别人提交的批次会记审计。批次与每一项长期留档、不清理，用 `--page` 翻页看早期的。`batch-stop` 只能停止执行中或已暂停的批次：执行中的在手上这一项做完后收尾，已暂停的立即结束，没执行的项记为未执行、已执行的不会撤回，发起人会收到是管理员停止的说明。

个人助理遇到没权限的业务系统时，所有者可以在助理页提交申请，AI 委员会与平台管理员在这里处理：

```bash
coreman systems access-requests [--all] [--page 2]   # 默认只列待处理的
coreman systems access-decide 5e1c0a2b approve
coreman systems access-decide 5e1c0a2b reject --note "这个系统只开放给财务"
```

批准会把系统开放给这位助理并加上授权（申请了写权限的一并给写），被卡住的事交回助理；拒绝必须写理由，申请人与助理都会看到。批准只认管理员本人的登录，经 `coreman login` 登录的命令行和 API 令牌会被拒，请在管理台操作。

## 团队与用户

```bash
coreman teams list
coreman teams show sales
coreman teams create sales --name 销售部 [--name-en Sales]
coreman teams set sales --name 销售中心 --enabled off
coreman teams set sales --default on    # 新成员默认团队：同步新建的成员没命中归属规则时归入，只能有一个
coreman teams members sales
coreman teams rule-add sales /公司/销售 [--platform feishu]   # 部门路径包含该文本的成员同步时归入本团队
coreman teams rule-remove sales /公司/销售
coreman teams delete sales --yes

coreman users list [--keyword 词] [--team 团队] [--unassigned] [--role 角色] [--status active|disabled]
coreman users show alice
coreman users service-create svc-demo --name 演示服务账号 --email svc-demo@example.com  # 平台管理角色；邮箱前缀要等于登录名
coreman users set alice --team sales --role team_lead --bot-accessible on
coreman users set alice --github-login alice-gh   # GitHub 上的批准、/merge 评论认到她（见 github-webhook.md）；空字符串为清除
coreman users enable|disable alice
```

在 `users set` 里改过的团队、语言、职位等字段会记为手工维护，之后的通讯录同步不再覆盖。

## 运行时

节点用名称、主机名或 id（可只写开头几位）指代。管理后台的「运行时实例」就是节点上按 AI 各一个的实例，由节点注册时自动创建，命令里都写成「节点 + AI」（`claude`、`codex`、`opencode`）。

任何成员都能列出可见的节点、生成安装链接把自己的电脑注册为运行时；节点归链接的创建人所有，所有者与 AI 委员会、平台管理员可以修改、启停、排空、删除它。只有管理员能把节点分配给团队或设为仅管理员可见；私有节点只有所有者能看到和选用。

```bash
coreman runtimes list
coreman runtimes show node-1
coreman runtimes set node-1 --name build-01 --visibility private
coreman runtimes set node-1 --draining on          # 排空：不再接新对话，进行中的跑完
coreman runtimes set node-1 --active off           # 停用：同时取消节点上进行中的调用
coreman runtimes set node-1 --team sales           # 分配给团队；--team "" 改回公共池
coreman runtimes set node-1 --workspace-root /data/ai   # 节点在线且没有 AI 员工在用时才能改，由节点确认后生效
coreman runtimes delete node-1 --yes               # 仍有 AI 员工使用（含迁移目标）时拒绝
coreman runtimes evacuate node-1 --dry-run         # 只看每位 AI 员工会换到哪个节点，什么都不改
coreman runtimes evacuate node-1 --yes             # 给每位员工排一个切换作业；--provider claude 只迁一种 AI
coreman runtimes rebalance                        # 按各账号剩余额度与员工用量算出重新分配的方案，什么都不改
coreman runtimes rebalance --apply --skip sales_bot --yes   # 按方案给要换的员工各排一个切换作业，sales_bot 不动
coreman runtimes rebalance --apply --with-priority --yes    # 连「更优先的 AI 有余量」的员工一起换（会换 AI，默认不动）
coreman runtimes workspace-usage                  # 全部员工工作目录的占用，从大到小（平台管理员）
coreman runtimes workspace-copies                 # 员工换走之后留在节点上的旧副本
coreman runtimes workspace-copy-confirm 3f2a --yes   # 确认节点报上来的旧副本，之后按期限瘦身、删除；--left-at 写实际换走的时间
coreman runtimes workspace-copy-drop 3f2a         # 撤销一条登记，平台不再碰那个目录

coreman runtimes link-create --name laptop --visibility private
coreman runtimes link-create --proxy http://proxy.example.com:3128 --git-host git.example.com --ca-file ca.pem
coreman runtimes links
coreman runtimes link-revoke 3f2a
```

`link-create` 打印一行安装命令，在要注册的主机上执行即可；链接 24 小时内有效，只能用一次。

`evacuate` 把节点上的 AI 员工全部换到别的节点（AI 委员会与平台管理员；节点须在线）：每位员工排一个切换作业，同一台节点的作业一个一个做，进度与结果用 `coreman bots auto-switch-log` 或 `coreman bots switch-job` 查看。默认只换到同一种 AI 的运行时，`--cross-backend` 才允许换到另一种 AI（模型会变）。个人助理不迁，只报个数。迁出不会替你排空节点：节点没在排空时多打一行提醒（别的切换仍可能把员工换到它上面），要让它保持空着先 `coreman runtimes set <节点> --draining on`。怎么挑目标、哪些员工迁不了、停掉节点之前要看什么，见 `docs/features/runtime-auto-switch.md`。

`workspace-copies` 列出的旧副本：复制换机留下的由平台自动登记，换走 7 天后瘦身（只留 `.git`、被跟踪的文件和凭据文件）、30 天后整个删除；节点自己报上来的、换走时没有把文件带过去的（`not_copied`：手动切换用了 `--mode existing`，或节点断线时平台替它换走）是「待确认」，要先 `workspace-copy-confirm` 才开始计时；后一种在确认之前不能把文件复制回那个目录，要接着用它用 `--mode existing`。全平台开关 `coreman settings set workspace_copy_cleanup=off|on`，详见 [工作目录定期清理](features/workspace-cleanup.md)。

`rebalance` 重新分配运行时（AI 委员会与平台管理员）：主要看各账号 7 天窗口的剩余额度，按员工最近 7 天的 Token 用量估算到重置前还要用多少，依次往 Claude、Gemini（Antigravity）、GPT（Codex）、OpenCode 里装，每个账号计划用到 7 天 90% 为止（到这次重置前不超，排在它上面的员工按整周的用量加起来也不超），5 小时用量到预警线的账号不再接新员工；超载往外挪人时严格按底座优先级逐层挑（先同一种 AI，再 Antigravity、Codex），单人超过 90% 上限的大户优先同底座减压或高优先有计量底座承接，只有所有有计量 AI 都没有余量了才落到 OpenCode；同一个账号上的员工最近 7 天逐小时的用量叠起来，最忙的 5 小时（去掉最忙的一天）也不超过它一个 5 小时窗口的 90%，只是这一条会超的员工只在同一种 AI 里换、不换 AI，挪了也降不到线内就一个都不挪；尽量不动现有绑定。只是为了换到更优先的 AI 的员工，去处装完不超过 70%，用量不到全部员工合计 1% 的不挪，而且 `--apply` 默认不动它们，加 `--with-priority` 才一起换。固定了模型的员工（`coreman bots set <员工> --pin-model on`）只在提供它当前模型的同一种 AI 里挑。个人助理不参与。`--apply` 给要换的员工各排一个与管理台手动切换同样的作业，进度用 `coreman bots switch-job` 查看。

### 席位

一个节点上同一种 AI 可以登录多个账号（席位），由 AI 委员会或平台管理员管理。节点须在线并已升级到支持席位的版本。席位用标识或名称指代，默认席位写 `default`。

```bash
coreman runtimes seats node-1 [claude]
coreman runtimes seat-add node-1 claude --label bob
coreman runtimes seat-login node-1 claude bob      # 打印授权链接、一次性代码与登录会话
coreman runtimes seat-login-complete node-1 claude bob --session <登录会话> --code <认证码>
coreman runtimes seat-login-complete node-1 opencode bob --session <登录会话> --code-file -   # 从标准输入读 API Key
coreman runtimes seat-activate node-1 claude bob --yes   # 整机切换：新对话都用这个席位，进行中的在原席位跑完
coreman runtimes seat-remove node-1 claude bob --yes
coreman runtimes refresh-login node-1 claude            # 重新检测当前席位，已登录时发一次模型请求并读取额度
coreman runtimes seat-probe node-1 claude bob            # 用这个席位读一次额度（Claude 会发一次最小请求）
```

`seats` 的「额度」一列是每个席位的账号此刻的额度（额度按账号记），账号已知用完时带预计恢复时间。

登录分两步：`seat-login` 让节点上的 CLI 发起登录并打印下一步该执行的命令。Claude 在浏览器登录后把页面给出的认证码用 `--code` 填回；Codex 在浏览器输入一次性代码，授权完成后直接执行 `seat-login-complete`；OpenCode 填 API Key。

### AI 实例

```bash
coreman runtimes backends [--provider codex]
coreman runtimes models node-1 claude
coreman runtimes probe node-1 claude               # 健康探测并预填模型目录，不健康时退出码为 1
coreman runtimes agent-probe node-1 claude rate-limits    # 或 health-check，节点在后台执行
coreman runtimes usage node-1 claude               # 今天（UTC）的对话数、token 与费用
coreman runtimes bot-usage node-1 claude --days 7  # 绑定的 AI 员工及各自最近 7 天在这个实例上的 token 与费用
coreman runtimes status node-1 claude              # 实时状态与进行中的任务
coreman runtimes session node-1 claude <会话 id>    # 跟看一次会话的事件流，Ctrl-C 结束
coreman runtimes assistant-pool node-1 claude on   # 加入个人助理池；off 移出
coreman runtimes providers node-1 opencode         # 绑定的外部模型供应商
coreman runtimes provider-bind node-1 opencode gw --model model-a [--protocol openai_chat]
coreman runtimes provider-set node-1 opencode gw --model model-a --model model-b    # 或 --protocol、--active off
coreman runtimes provider-unbind node-1 opencode gw --yes
coreman runtimes subscription-models node-1 opencode off   # 不再提供节点登录的订阅模型，只剩外部模型
```

`assistant-pool` 需要 AI 委员会或平台管理员角色。只有能隔离运行、节点上没有普通员工、且与普通员工的节点不是同一个系统用户的实例才能加入，不满足时原样报原因。移出不改绑：已在上面的助理留在原处，非所有者的助理下一轮暂停并私聊通知所有者，直到管理员改绑。

`providers`、`provider-bind`、`provider-set`、`provider-unbind` 与 `subscription-models` 需要 AI 委员会或平台管理员角色，目前只有 `opencode` 实例能绑定。

`backends`、`models` 与 `bot-usage` 任何成员可用（只列可见的实例）；`probe`、`agent-probe`、`usage`、`status` 需要 AI 委员会或平台管理员角色。`session` 的查看权限与管理后台的会话查看页一致：自己的私聊自己可看；管理员可看群聊与企微私聊，飞书私聊和以本人身份运行的定时任务谁都不能代看。

## 任务总线

网关、工作进程与任务队列的运行状态。查看需要团队负责人及以上角色，取消、重投、排空需要 AI 委员会或平台管理员。

```bash
coreman queue overview
coreman queue tasks [--queued] [--limit 50]
coreman queue cancel-task 1234 --reason stuck --yes
coreman queue instances
coreman queue leases
coreman queue outbox [--pending]
coreman queue outbox-retry 567
coreman queue drain --instance worker-a --yes      # 整个进程不再接新活
coreman queue drain --bot sales_bot --yes          # 只让这个 AI 员工换一个网关
```

取消、重投、排空都只是落库请求，由网关与工作进程自己执行；`drain --bot` 要求该员工当前有在线网关持有。

## 定时任务

能看到自己创建或协作的 AI 员工的定时任务。任务写 id（开头几位就够）或名称。

```bash
coreman cron list [--bot sales_bot]
coreman cron show 日报
coreman cron runs 日报 [--limit 50]                 # 执行记录，新的在前
coreman cron create --bot sales_bot --name 日报 --cron '0 9 * * 1-5' \
  --prompt-file prompt.md --to-user alice --email alice@example.com
coreman cron create --file job.json --name 早报       # JSON 打底，命令行字段覆盖同名字段
coreman cron set 日报 --at 2026-12-01T09:00:00+08:00  # 改成一次性执行
coreman cron enable|disable 日报
coreman cron run 日报                               # 立即执行一次
coreman cron cancel-run 日报                        # 取消正在执行或等待触发的这一轮
coreman cron delete 日报 --yes
```

`create` 与 `set` 支持 `--name`、`--cron`（周期）或 `--at`（一次性，须带时区）、`--timezone`（默认 `Asia/Shanghai`）、`--prompt` / `--prompt-file`、`--system-prompt-file`、`--precheck-file`、`--precheck-timeout`、`--expires`（空字符串清除）、`--to-user`、`--to-chat`、`--email`（可重复，给出时整体替换原名单；`--clear-targets` 清空，没有接收人时只通知创建者）、`--webhook on|off`、`--webhook-url`（企微群机器人地址，同时打开开关；空字符串清除）。`create` 另有 `--bot`、`--data` / `--file`（字段同接口）、`--disabled`。

权限与管理后台一致：操作定时任务要先绑定该 AI 员工所属平台的身份；修改、启用、删除和测试通知只有创建者能做，停用、立即执行和取消本轮协作者也能做。成员在私聊里给自己建的定时任务（列表里「个人」为是）管理员只能停用，看不到指令。

通知与预检：

```bash
coreman cron notification-chats sales_bot          # 员工待过的群，群 id 可填进 --to-chat
coreman cron test-notification 日报                 # 按已保存的设置发一条测试通知
coreman cron notification-tests 日报                # 测试通知的投递结果
coreman cron precheck-test check.py --ctx '{"n": 3}'
```

## 公告

只有 AI 委员会和平台管理员能用。公告写 id，开头几位就够。

```bash
coreman announcements list
coreman announcements show 1a2b3c4d
coreman announcements create --content '今晚 22:00 维护' [--bot sales_bot | --relay 运行时] \
  [--start 2026-12-01T22:00:00+08:00] [--end 2026-12-01T23:00:00+08:00] [--inactive]
coreman announcements set 1a2b3c4d --content-file notice.md --global
coreman announcements enable|disable 1a2b3c4d
coreman announcements delete 1a2b3c4d --yes
```

不给 `--bot` / `--relay` 时是全局公告；`set` 用 `--global` 改回全局。`--start`、`--end` 传空字符串为不限。

## 我的提醒

只能看和管自己的：在私聊里让 AI 员工设的固定提醒，以及确认卡片建的定时任务。

```bash
coreman reminders list --as alice
coreman reminders pause|resume 1a2b3c4d --as alice   # 定时任务
coreman reminders cancel 1a2b3c4d --as alice         # 固定提醒
coreman reminders delete 1a2b3c4d --yes --as alice   # 定时任务，运行中的一轮会先取消
```

## 我的个人设置

`me` 下的命令都只作用于 `--as` 的成员本人。

个人凭证（AI 员工经表单向本人索取的账号、密钥）。值不出现在命令行上：从文件或标准输入读，在终端里直接运行时提示输入且不回显；保密项在列表里不显示值。

```bash
coreman me credentials --as alice
coreman me credential-set 销售 DEMO_PIN --as alice              # 提示输入新值
coreman me credential-set 销售 DEMO_PIN --value-file pin.txt --as alice
coreman me credential-delete 销售 DEMO_PIN --yes --as alice
coreman me credential-request <表单 id> --as alice              # 表单链接里的 id
coreman me credential-submit <表单 id> --values-file values.json --as alice
coreman me credential-submit <表单 id> --values-file values.json --use DEMO_PIN=<凭证 id> --as alice
```

AI 员工写名称或 id。`--values-file` 是 JSON 对象 `{"变量名": "值"}`，默认从标准输入读。表单要保存凭证时，`credential-request` 会列出可直接沿用的已有凭证；`--use 变量名=凭证id`（可重复）让这一项不填值、改用那条凭证。

一条凭证可以绑给多个 AI 员工（在网页「我的凭证」里设置）：列表按 AI 员工逐行列出，共用的凭证在每个 AI 员工下各出现一次；`credential-set` 改的是这条凭证本身，用它的 AI 员工一起生效；`credential-delete` 只让这个 AI 员工不再用它，没有别的 AI 员工在用时才删除凭证。

飞书个人授权与企业微信绑定：

```bash
coreman me feishu-auth --as alice
coreman me feishu-revoke 销售 --yes --as alice
coreman me wecom --as alice
coreman me wecom-set --level all_except_send --enabled on --as alice
coreman me wecom-check --as alice        # 逐项试一次只读调用
coreman me wecom-renewed --as alice      # 已在企业微信里续期后执行
coreman me wecom-scan --as alice         # 打印二维码链接，等扫码完成（--timeout 秒，--no-wait 只打印）
coreman me wecom-scan-cancel --as alice
coreman me wecom-unbind --yes --as alice
```

飞书个人授权由本人点击授权卡片完成（用到飞书能力时 AI 员工会自动私信发卡，也可私聊发「连接飞书」手动选范围），命令行只能查看和撤销。

API 令牌（外部程序以本人身份给 AI 员工下任务，见 [通过 API 驱动 AI 员工](features/api-tasks.md)）。明文只在新建时打印一次：

```bash
coreman me api-tokens --as alice
coreman me api-token-create 工单系统 --bot demo-bot --bot 销售 --days 90 --as alice
coreman me api-token-revoke 工单系统 --yes --as alice       # 名称、前缀（至少 8 位）或 id
```

本机应用授权（`coreman login` 的命令行、本机 Agent 接的 MCP 等经浏览器授权的应用），与管理台「我的 API 令牌」页的「本机应用授权」一致：

```bash
coreman me oauth-grants
coreman me oauth-revoke 7d3e91c0 --yes      # 授权 id 可以只写开头几位，立即失效
```

撤销的若是当前命令行自己这一次登录，之后要重新 `coreman login`。

## 个人助理

AI 委员会与平台管理员查看谁开通了个人助理、在哪个运行时、运行状况，以及停用某人的助理。只有元数据（人、实例、节点、状态、盯消息健康、今日轮次与预算、待交回条目数、子任务数、冷启动进度、最近一次非本人访问时间），不含任何内容：

```bash
coreman assistants list
coreman assistants deprovision alice --yes   # 所有者的登录名或姓名，或助理 id 开头几位
```

停用不可撤销：撤掉授权、销毁数据密钥、清理工作目录，返回的只是「已开始停用」。开通范围与可选 AI 在平台设置里改（`assistant_eligibility`、`assistant_backends`）。助理里的内容（知识库、跟进事项、设置等）只对所有者本人在管理台里开放，命令行一律不受理。

### 个人助理全局扩展

技能目录中启用的 SSO MCP 和尚未迁移的业务系统 MCP 向个人助理自动开放所有工具，以助理所有者的个人身份调用。尚未迁移的系统仍受机器人白名单限制。迁移后以技能目录为准。无需单独授权、设置 `allow_write` 或手动发布，旧的业务系统候选无法再发布。

个人身份 MCP 工具仅在上游明确标为只读（`readOnlyHint=true`）且未标为破坏性操作（`destructiveHint` 不为 `true`）时直接调用。其余操作每次都需要助理所有者在 Tower 审批。符合条件的后台任务可使用这些工具，子任务不能写入，冷启动等没有本人入口的轮次不可使用。

无配置的 Git 技能与 Figma 等共享账号池 MCP 仍由 AI 委员会与平台管理员单独审核和发布。个人不能自行安装，机器人令牌不能发布。

```bash
coreman assistants extensions list               # 查技能 id、系统标识、版本、发布 id
```

从目录中选择 Git 技能或账号池 MCP 生成候选。重新生成会替换同一项的旧候选，当前发布保持不变。以下示例中的版本、id、工具名和摘要需换成实际值。

```bash
coreman assistants extensions prepare --skill-id <技能id> --revision 3 --yes
coreman assistants extensions archive <候选id> --digest <SHA-256> -o review.tar.gz
coreman assistants extensions prepare --skill-id <账号池技能id> --revision 7 --tool get_design_context:read --tool create_design:write --yes
coreman assistants extensions publish <候选id> --digest <SHA-256> --yes
coreman assistants extensions revoke <发布或候选id> --yes
```

- Git 技能先用 `archive` 下载同一候选包，校验通过后只写入新文件。核对包内文件和指令后再发布。
- 带配置的 Git 技能仅平台管理员可以发布或撤销。生成候选时用 `--env-group` 选择可选环境组（可重复），用 `--data-source` 选择目录数据源。发布时用 `--entrypoint tools/report.py` 指定审核过的脚本（可重复），使用共享预设时另加 `--allow-shared`。只允许本人在场的调用，每次都需要 Tower 审批。请先核对[脚本要求和个人绑定方式](features/assistant-extensions.md)。
- 账号池 MCP 要逐个指定工具的完整名称和权限，`--tool` 可重复，每份候选最多 32 个工具。工具名为 1 至 128 个字符，不含空白或控制字符。最后一个冒号后填 `read` 或 `write`。发布前会复核读工具的上游声明和定义。
- 标为 `read` 的工具可直接调用。标为 `write` 的工具每次调用前均需通过 Tower 由助理所有者审批。发布前请核实工具实际行为，特别是会更改或删除数据的操作。上游声明会修改数据的工具只能发布为写。若上游未声明，管理员须按实际行为判断。
- 服务端按上游 `inputSchema` 校验参数，包括嵌套对象和数组。上游明确允许的额外字段按其定义校验，其余默认拒绝。可在 `prepare` 时加 `--json` 查看完整参数定义。
- 默认只供前台使用。允许后台任务使用需在 `prepare` 时加 `--background`。只有生成候选的管理员本人能下载和发布。发布时传入该候选的完整摘要，发布和撤回都对所有个人助理生效。

网页域名白名单沿用平台设置，仅平台管理员能修改。整表替换，空数组关闭。只填完整域名，子域名单独列出，不含协议、端口、路径、通配符或 IP。

```bash
coreman settings get assistant_web_domains
coreman settings set 'assistant_web_domains=["docs.example.com","help.example.com"]'
coreman settings set 'assistant_web_domains=[]'
```

## 首次上手引导

需要平台管理员角色。

```bash
coreman onboarding status      # Runtime、AI 员工、首条消息三步是否完成
coreman onboarding complete    # 标记引导已完成；重复执行不再记审计
```

## 平台设置

需要 AI 委员会或平台管理员角色（`settings defaults` 所有成员可用）。AI 委员会能看全部设置，但 `bootstrap_admin_enabled`、`feishu_login_enabled`、`wecom_login_enabled`、`session_ttl_hours`、`jwt_issuer`、`prompt_security_policy` 只有平台管理员能改；通知邮箱凭证也只给平台管理员。

```bash
coreman settings show                       # 全部设置；长文本只显示字数
coreman settings get prompt_security_policy > policy.md
coreman settings set session_ttl_hours=24 default_effort_level=high card_icon_url=https://example.com/logo.png
coreman settings set default_effort_level=null   # 清空
coreman settings set --file prompt_security_policy=policy.md
coreman settings defaults                   # 新建 AI 员工的默认值，所有成员可看
```

`set` 按接口的字段类型解析值：文本项原样保存，其余按 JSON 解析（`true`、`24`、`0.5`）；`null` 表示清空。只认管理后台可改的设置项，写错键名会报错并列出可改的键。默认模型由模型目录决定，用 `models set … --default on` 修改。

上下文压缩阈值 `max_context_tokens`（150,000–2,000,000，默认不设）设置后，Claude Code、Codex、OpenCode 2.x 和 Antigravity 的运行时驱动会在上下文接近这个 token 数时，在 Agent 内原生触发压缩；不设时沿用各运行时的默认行为。OpenCode 1.x 不受影响；未升级的旧运行时节点会忽略这个设置，服务端与节点不必同时升级。不需要数据库迁移。

```bash
coreman settings set max_context_tokens=500000
coreman settings set max_context_tokens=null   # 清空，使用各运行时默认
```

告警接收渠道与通知邮箱：

```bash
coreman settings alerts
coreman settings alerts-set --channel 通知应用=alice --channel 通知应用=bob   # 替换全部渠道
coreman settings alerts-set --clear
coreman settings notifications
coreman settings notifications-set --enabled on --host smtp.example.com --port 465 --security tls \
  --username robot --sender robot@example.com --password-file -
```

告警渠道的应用写平台应用的名称或 id，须启用且具备通知能力；接收人须为已同步、在职、绑定了该平台的管理员或 AI 委员会成员。通知邮箱的密码只从文件或标准输入读，不回显；更换服务器、端口或用户名时须重新给密码。

## 模型目录与价格

```bash
coreman models list [--provider claude]
coreman models add claude demo-model --display-name 演示 [--default] [--xhigh] [--max] [--sort 10] [--tier standard]
coreman models set claude demo-model --default on --retired off --display-name ""   # 空串清除显示名称
coreman models set claude demo-model --tier deep       # 调度员派活时哪一档用它：fast、standard、deep；none 清除
coreman models delete claude demo-model --yes
coreman models replace codex codex/gpt-6.2-sol --from codex/gpt-6.1-sol             # 预览
coreman models replace codex codex/gpt-6.2-sol --from codex/gpt-6.1-sol --display-name "GPT-6.2 Sol (Codex)" --yes
coreman models replace opencode opencode/opencode-go/deepseek-v4.1-flash --from opencode/opencode-go/kimi-k3 --from opencode/opencode-go/glm-5.3 --yes
coreman models prices [--model demo-model]
coreman models price-set demo-model --from 2026-01-01 --input 3 --output 15 --cache-read 0.3 --cache-write 3.75
coreman models price-set demo-model --from 2026-01-01 --input 4        # 改已有生效日只给要改的项
```

所有成员都能查看；增删改需要 AI 委员会或平台管理员角色。同一提供方只有一个默认模型，退役或删除默认模型时由排序最靠前的未退役模型接任；仍有 AI 员工在用的模型不能删除。

模型出新版本时用 `replace`：新模型不在目录里会自动新增（排在被替换模型的位置，思考档位按内置资料预填，可用 `--xhigh`、`--max` 指定），被替换的模型全部退役，用它们的 AI 员工和白名单运行时一起换到新模型，新模型不支持原来的思考档位时降到它支持的最高档。被替换的模型里有默认模型时新模型自动成为默认，也可用 `--default` 指定。不加 `--yes` 只预览会改动的 AI 员工、运行时和默认模型。管理台「模型目录」每行的「换新版本」做同样的事。

价格单位是美元 / 百万 Token，`--provider` 缺省时按模型名判断后端。

## 外部模型供应商

需要 AI 委员会或平台管理员角色。用途与限制见 [features/custom-model-providers.md](features/custom-model-providers.md)。

```bash
coreman model-providers list
coreman model-providers show gw                 # 密钥与请求头已脱敏
coreman model-providers create gw --name 企业网关 --endpoint openai_chat=https://gw.example.com/v1 \
  --api-key-file - --model model-a=模型甲 --model model-b [--headers-file headers.json]
coreman model-providers set gw --model model-a --model model-c    # 给了 --model 就替换全部模型
coreman model-providers set gw --endpoint openai_chat=https://new.example.com/v1 --api-key-file key.txt
coreman model-providers set gw --active off
coreman model-providers test gw [--protocol openai_chat] [--model model-a]    # 未通过时退出码为 1
coreman model-providers delete gw --yes         # 仍有实例绑定时拒绝
```

API Key 与自定义请求头只从文件或标准输入读。改地址必须同时重新给 API Key；原来有自定义请求头的还要用 `--headers-file` 重新给出（不要了就给 `{}`）。绑定到实例用 `coreman runtimes provider-bind`。

## 平台应用

企业微信与飞书应用，需要平台管理员角色。

```bash
coreman apps list [--platform wecom|feishu]
coreman apps show 企微通讯录                    # 名称或 id（可只写开头几位）；密钥已脱敏
coreman apps create --platform wecom --name 企微通讯录 --capability contact_sync --capability callback \
  --corp-id ww123 --secret-file secret.txt [--callback-token-file 文件] [--callback-aes-key-file 文件]
coreman apps create --platform feishu --name 飞书登录 --capability login --app-id cli_xxx --secret-file -
coreman apps set 企微通讯录 --name 企微应用 --enabled off [--secret-file 文件]
coreman apps test 企微通讯录                    # 用凭证换一次 access_token；未通过时退出码为 1
coreman apps sync 企微通讯录                    # 后台执行通讯录同步
coreman apps runs 企微通讯录 [--limit 20]
coreman apps run-show 42
coreman apps delete 企微通讯录 --yes
```

能力取值为 `contact_sync`、`login`、`notify`、`callback`；`set` 给了 `--capability` 就替换全部能力。Secret、回调 Token 与 AESKey 只从文件或标准输入（`-`）读，不出现在命令行；`set` 没给的密钥保持原值。

## 接口调用方与签名密钥

接口调用方需要 AI 委员会或平台管理员角色；JWT 签名密钥只给平台管理员。

```bash
coreman clients list
coreman clients create demo-app --name 演示 --scope org --scope notify [--secret-file 文件]
coreman clients set demo-app --scope relay --enabled off      # --scope 替换全部接口组；--no-scope 清空
coreman clients rotate-secret demo-app --yes                 # 旧密钥立即失效
coreman clients silent-write-options                         # 可登记为静默执行的写操作
coreman clients set intake --silent-write profile_admin.updateDraft   # 替换静默清单；--no-silent-write 清空
coreman clients set monitor --scope work_tasks --task-creator alice    # 替换能以谁的名义建任务；--no-task-creator 清空
coreman clients group-options --bot ops-bot                  # 群承接可选的群与服务账号
coreman clients group-add growth --bot demo-bot --silent-only --service-user svc-demo   # 「仅静默」承接，不要群
coreman clients group-add monitor --bot ops-bot --chat oc_xxx --service-user svc-ops
coreman clients groups monitor
coreman clients group-remove monitor <配置 id> --yes
coreman clients jwt-keys
coreman clients jwt-rotate --yes
coreman clients token-providers
```

调用方密钥只在 `create` 和 `rotate-secret` 时打印这一次，请立即保存；不给 `--secret-file` 时随机生成。

群承接：调用方为某个 AI 员工配了群承接后，驱动它时不再指定员工，任务以配置的服务账号（必须是在用的 service 账号）在群的主会话里运行，确认卡发到群里按点卡人身份执行。AI 员工要先在调用方的可驱动列表里（`--bot`）。`--silent-only` 代替 `--chat` 是「仅静默」承接：不要群，只接受 `silent: true` 的任务，飞书里什么都不发。详见 [API 驱动 AI 员工](features/api-tasks.md#群承接模式)。

任务创建人：`work_tasks` 接口组让业务系统给人建任务，创建人只能是这里登记的成员（在职、有邮箱），留空时一件都不能建。对方不接、有话要问、做完了都会通知创建人。详见 [基础设施接口](infrastructure-api.md)。

静默清单：业务系统代员工发起任务时可以带 `silent: true`，只有清单里的写操作能不经员工确认直接执行。只登记「写进 AI 结果槽、之后人在业务系统里复核」的接口，涉及资金、收款账户的不要登记。详见 [API 驱动 AI 员工](features/api-tasks.md#静默执行)。

## 审计日志、统计与对话记录

```bash
coreman audit list [--actor alice] [--action bot.] [--target-type bot] [--target-id ID] \
  [--since 2026-01-01T00:00:00Z] [--until 时间] [--limit 200]
coreman stats [--start 2026-01-01] [--end 2026-01-31] [--timezone UTC|Asia/Shanghai|America/New_York]
coreman chats list [--bot sales_bot] [--user alice] [--status error] [--chat-type group] [--keyword 词] \
  [--token-id jti] [--since 时间] [--until 时间] [--all-time] [--limit 100]
coreman chats show 12345
coreman chats stats [与 list 相同的筛选]
```

审计日志需要 AI 委员会或平台管理员角色，`--action` 按前缀匹配，`--actor` 按登录名模糊匹配。统计所有成员都能看，只有聚合数字，费用为估算。对话记录只列出自己有份的部分（自己管的 AI 员工或自己说过的话；私聊只有本人能看），列表只有摘要，全文用 `chats show`。列表默认显示最新 50 条，`--limit` 调整。`--keyword` 在消息与回复的正文里搜索，没给 `--since`、`--until` 时只查最近 30 天（输出末尾会写明）；要查更早的，指定时间范围，或加 `--all-time` 搜索全部时间，记录多时较慢。不带 `--keyword` 的列表与统计不受这个范围限制。

## 任务平台

与管理台「任务」页一致，见 [全公司任务平台](superpowers/specs/2026-11-25-company-task-platform.md)。

```bash
# 查看
coreman tasks list [--view all|needs_me|created|watching|local] [--status todo] [--assignee 执行人] [--all] \
  [--chat-id 群] [--keyword 词] [--include-shadow] [--records] [--unfinished] [--limit 50] [--before-id 100]
# 默认只列人建的顶层的事；--records 把自动记下的接口任务、求助记录也列出来，--unfinished 只看还没结束的
coreman tasks show T-12                     # 现在在等什么、待回答的问题、子任务、产出、事件、运行记录、完整汇报
coreman tasks stats [--days 30]             # 积压、各来源处理时长、交接次数、AI 员工一次验收通过率
coreman tasks asks [--days 30]             # 提问体检：推荐采纳率、先定了又被改的比例、答复耗时（1-365 天，只读，平台管理员）
coreman tasks tiers [--days 7]              # 派活时选的模型档位：各档成本与返工、逐件的选择和理由（1-90 天，只读）
coreman tasks signals [--days 1]            # 叫醒快慢、没人管的事、判断模型新旧问法的差别（1-30 天，只读）

# 新建与指派
coreman tasks create "整理供应商名单" [--summary 一句话] [--brief 文字 | --brief-file brief.md] \
  [--assignee bob] [--reviewer alice] [--review on|off] [--priority normal|high|urgent] [--due 2026-12-01T18:00] [--start]
coreman tasks assign T-12 sales_bot [--note 交接说明] [--review on|off] [--start]
coreman tasks assign T-12 bob [--mode card] [--card T-12-Q1]   # AI 员工牵头的事：只换个人点这张卡，AI 继续牵头
coreman tasks assign T-12 bob --mode whole [--children stop|keep]  # 整件事由他负责，AI 停下
coreman tasks start T-12                            # 叫任务上的 AI 员工开工或接着做，以你的身份做（同任务页的「开工」）
coreman tasks start-follow-ups T-12                 # 交付后安排给 AI 员工、还没开工的一起开工（清单上的都算选「做」）

# 在自己电脑上做开发，AI 员工继续管验收、复测（见下）
coreman tasks take T-12 [T-15 …]                    # 接手：停掉正在改代码的子任务，打印背景和分支名建议
coreman tasks ready T-12 [T-15 …] -m "改了什么、在哪测" [--pr 链接]   # 这一轮改好了；--pr 补没写编号的 PR
coreman tasks list --view local                     # 我接到本地做、还没结束的，本机的 Agent 靠它找编号
coreman tasks return T-12 -m "还剩什么"                # 不在本地做了，交回 AI 员工

# --start：交给 AI 员工时马上开工。开不了（例如你还没私聊过它，结果没处回报）时任务照样建好、派好，原因写到标准错误。

# 处理
coreman tasks answer T-12 done ["放进共享表了"]       # 派给你的事做完了；结果说明可以不写
coreman tasks answer T-12 try_ai ["先核对清单"]       # 交给 AI 试试，以你的身份做（show 的选项里有才行）
coreman tasks answer T-12 decline "不归我管"         # 不该我做，要写理由；写了方案的是「不同意」
coreman tasks answer T-12 accept                    # 写了方案的：我自己做，做完再答 done
coreman tasks answer T-12 transfer "这块归他管" --to bob  # 转给别的同事；提出人会收到通知
coreman tasks answer T-12 other "要开到什么时候？"      # 有话要问：转给提出人回复，回复后再回到你手上
coreman tasks answer T-12 reassign --to bob          # 说不该他做、退回来了（提出人）：改派；again "补充说明" 再问一次、self 自己做、cancel 取消
coreman tasks answer T-12 reject "要按渠道拆开"      # 验收退回；通过是 pass；其他是 other "说明"
coreman tasks answer T-12-Q1 items --pick q2=b --note q2="先放这里"   # 逐条答复：没写的按推荐
coreman tasks comment T-12 "推荐 A 场地"
coreman tasks complete T-12 ["结果说明"] [--yes]      # 你手上的事已完成；下面有子任务正在执行时要加 --yes
coreman tasks reopen T-12 ["原因"]
coreman tasks cancel T-12 ["原因"] --yes
coreman tasks update T-12 [--title …] [--summary …] [--brief-file …] [--priority …] [--due … | --no-due] \
  [--reviewer … | --no-reviewer] [--review on|off]
coreman tasks watch T-12 --on|--off
coreman tasks attachments T-12                       # 任务附件：群里发给这件事的、任务页上传的
coreman tasks attachments-download T-12 3 -o 价目表.pdf  # 下载一个附件（不写 -o 时输出到标准输出）
coreman tasks attachments-upload T-12 ./报价.pdf      # 上传一个附件
```

- 执行人可以是 AI 员工（标识、名称或 id）或成员（登录名、邮箱或姓名）；同一个名字两边都有时写 `bot:sales_bot` 或 `user:bob`。
- `list` 默认不含调度员旁听（shadow）时的记录，加 `--include-shadow` 或 `--status shadow` 查看；`--view needs_me` 是待我处理（要我回答、我手上的、等我验收的），和每天的「等你处理」汇总卡是同一个判断；同一份 GitHub 令牌挡住的几件只算一件，末尾写明是哪几件。
- `asks` 按 AI 员工和问题类型分，不按答复的人分、不带问题原文；请人确认讨论结论的卡单独一类；合并、发布、动钱、动正式环境的单独一张表。几条一起问的卡预先选中了推荐项，采纳率偏高；先定了没人改，也可能是没人看。「别处答了」是在群里回话或发文件、AI 员工按那个记为完成的，不算在「已答」里。报告末尾写明这些口径，它不改变任何提问规则。
- `answer` 默认回答任务当前的问题，选项 key 见 `show` 的「选项」行；问题已经变了会报错，重新 `show` 一下再答。
- 截止时间不带时区时按本机时区。
- 完成或取消一件任务时，它下面还没结束的子任务（含孙任务）一并取消；正在执行的先叫停。`complete` 遇到正在执行的子任务会先列出来，确认后加 `--yes`；`cancel` 本来就要 `--yes`。取消的子任务可以 `reopen`。
- AI 员工牵头的事转给成员：不写 `--mode` 时，有卡在等人就只换个人点那张卡（几张卡要用 `--card` 写明哪件任务上的），
  没有就是整件事由他负责。整件事由他负责时，下面还有没结束的子任务或没答的问题要写 `--children`：`stop` 停掉，
  `keep` 继续、有了结果私聊告诉他。合并卡、发布卡只能换给放行名单里的人。
- `take` 只接开发，不换负责的员工：接手期间它不派人改代码，也不发合并卡、发布卡，新的修改意见请你改，
  验收、复测、答复照常由它推进。整件事都不要它管，才用 `assign --mode whole`。限能改这件任务的人和它的需求、技术负责人；
  平台正在合并、发布时要等它做完。PR 标题或分支名写上任务编号，开 PR、合并、部署自动记到任务上，
  见 [GitHub webhook](github-webhook.md#本地开发的-pr-自动关联)。部署成功 2 小时还没说 `ready` 的，白天私聊问一次。
  测出问题要再改的，再 `take` 一次；任务页上也能点「改好了」「交回 AI 员工」。
  想让本机的 Agent 自己写编号，把下面这段放进代码仓库的 `AGENTS.md`（见「代码仓库里的规则」）。
- 指派给 AI 员工的任务不会自动开工：在飞书里对它说「做 T-12」叫它开工（`show` 的「现在」一行会提示），或用 `coreman tasks start T-12`；指派时加 `--start` 可以当场开工。
- AI 员工已经开工的任务：`update` 改了标题、一句话说明、背景与要求、截止时间，`attachments-upload` 传了附件，`comment` 补了话，员工都会接着做（接连改的合成一轮）；`reopen` 当场重新开工。改派、取消时，原来那位员工正在跑的一轮会停掉。员工正有一轮以你的身份在跑时，从命令行改的当作它自己改的，不当场叫它：改的内容跟下一轮一起交，评论和附件只记在经过里；要它马上知道，在任务页上写。平台已经动手合并、触发了发布的那一刻，这件任务和它的上级不能取消；还在等构建、复测的可以。
- 所有成员都能看、评论、关注；改任务（指派、完成、取消、重开、修改）限发起人、代表人、执行人、验收人和管理员（AI 委员会、平台管理员）。写操作成功后打印编号、状态和现在在等什么，`--json` 输出完整详情。

### 代码仓库里的规则

写在仓库的 `AGENTS.md` 里（`CLAUDE.md` 指向它），Claude Code、Codex 打开仓库就会读到，研发不用记：

```markdown
## CoreMan 任务编号

只管属于 CoreMan 任务（编号形如 `T-123`）的开发；不是的照常开发，不提编号，也不问用户。

- 建分支、开 PR 前先看有没有编号：用户或上文提到这次改的是哪件就用它；没提到、本机有 `coreman` 命令时，跑一次
  `coreman tasks list --view local`（用户接到本地做的任务），只有内容对得上的才用。没装、没登录、报错、没有对得上的，都当作
  不是 CoreMan 任务。
- 有编号的写进分支名（`t123-简短说明`）和 PR 标题末尾（`（T-123）`），平台据此把 PR、合并和部署记到任务上。分支已经建好的不用改名。
- 用户明确说要自己在本机做某件（「我来接 T-123」「T-123 我本地改」）：先跑 `coreman tasks take T-123` 再动手，它会停掉正在改
  这件事的 AI 员工；用户说改好了，跑 `coreman tasks ready T-123 -m "改了什么、在哪测、怎么验收"`。只是提到编号、问进度、查原因
  的不跑。
- 你是 CoreMan 平台上的 AI 员工时只写编号，不跑 `take`、`ready`，PR 照平台的要求登记。
```

## 仓库放行

与管理台「仓库放行」页一致：登记一个仓库的合并、上线由谁点同意，平台管理员和 AI 委员会可用。

```bash
coreman repo-gates list
coreman repo-gates set example-org/web-app --kind external --approver alice --approver bob [--note 备注] \
  [--release 'sand=promote.yml,tag={tag}' --release 'prod=prod.yml,tag={tag},migrate:run-migrations=true' [--no-verify] | --no-releases] \
  [--watch-live | --no-watch-live] [--by-hand | --no-by-hand]
coreman repo-gates remove example-org/web-app
```

- 仓库写 `<组织>/<仓库>`，也可以贴仓库链接；保存时统一成小写。
- `--kind`：`external` 面向外部用户，由研发放行；`internal` 内部系统，由系统负责人放行。放行人没存 GitHub 令牌时，平台只对 `external` 的仓库私信请他填一次；`internal` 的只经 `WORK_TASK_SHIP_SYSTEM` 合并、发布，不请他填。
- `--approver` 可重复，至少一位（登录名、邮箱、姓名或 id）。名单里任何一位点同意都算数；先后决定默认先问谁、没人答时提醒谁。`set` 整条覆盖，调整顺序就按新的顺序重写一遍。
- `--release 环境=流程文件[,输入=值…]` 登记发布步骤，可重复，先后就是发布的先后：在默认分支上触发这个 workflow 文件，输入的值里 `{tag}` 是要发的版本、`{env}` 是环境名，填完是空的不传。登记后，放行人点一次同意，平台就以他的身份合并并发布到第一个环境，跟到跑完；后面的环境验证过再逐个问。最后一个环境就是正式环境，按钮和说明写「上线（正式环境）」。不写保持原来登记的，`--no-releases` 清掉。
- `--release` 里 `migrate:` 开头的输入（如 `migrate:run-migrations=true`）只在这次带表结构改动（PR 改到了数据库迁移文件）、放行人在发布卡上看过并点了同意时才加上。没登记的，发布卡写明「平台发布时不会执行表结构改动，要先由人执行」。发布服务（`WORK_TASK_SHIP_SYSTEM`）带不了这些输入：放行人都没有 GitHub 令牌、只经它发布的仓库不要登记，登记了遇到表结构改动就发不出去。
- 只登记了一个环境的仓库（一步就到正式环境），点了「同意，合并并上线」后，平台合并、等主干构建好，先派一位 AI 员工在测试环境复测，通过了才接着上线，不再问人；没通过、60 分钟没有结论的停下交回。没有测试环境的仓库加 `--no-verify` 关掉。
- `--watch-live` 打开线上验收，面向外部用户的仓库用：上线后调度员要派一位 AI 员工只读地看正式环境的日志和数据，看到够多的真实访问（什么时候再看由平台按访问量定，最多看 4 次、最长 3 天）再由调度员收尾，任务才算完，不用请人确认。发布卡上会写明上线后盯什么、什么情况退回，或这次为什么不做（只影响后台、还没有流量）。不写保持原来的，`--no-watch-live` 关掉。没打开、没登记的仓库不做。
- `--by-hand` 用于没有发布流程、合并后由有权限的人手工生效的仓库（例如集群配置）：平台不发发布卡，也不要求批准发布。调度员派人执行、核对生效后直接记「已上线」，写明谁执行的、在哪个环境、怎么核对的。不能和发布步骤同时登记；不写保持原来的，`--no-by-hand` 关掉。
- 没登记的仓库照旧由调度员决定问谁。默认那一条 `*` 不能登记发布步骤，也不能打开线上验收、登记手工生效。

## 调度员知识库

AI 委员会与平台管理员能用，与管理台「知识库」页一致，见 [调度员知识库](features/dispatcher-knowledge-base.md)：

```bash
coreman knowledge status                               # 设置、条目计数、最近几次运行、可承接的调度员
coreman knowledge set [--bot 调度员] [--enable | --disable] [--hour 2] [--timezone Asia/Shanghai] \
  [--quota-7d 60] [--quota-5h 70] [--review daily|weekly|off] [--review-only-me | --no-review-only-me] [--keywords 董事会,并购]
coreman knowledge set --readers off|selected|all [--reader-bots 标识,标识] [--reader-topics systems,playbooks]   # 哪些 AI 员工能查
coreman knowledge set --members-can-browse | --no-members-can-browse   # 全体成员能不能在网页上浏览
coreman knowledge pages [--topic …] [--visibility visible|held|hidden|released] [--edition live|shadow] [--search 词或 K-123] [--limit 50]
coreman knowledge page <页面路径> [--edition live|shadow] [--hidden | --released]   # 看一页；隐藏或放开它
coreman knowledge set --shadow | --no-shadow           # 每晚另外编一份影子版
coreman knowledge compare                              # 影子版和现在这一份的对照
coreman knowledge switch platform|workspace --yes      # 换成平台保管，或 30 天内退回
coreman knowledge todo [--limit 50]                    # 待确认的说法
coreman knowledge sentences <页面路径> [--edition live|shadow]   # 逐句列出，带编号
coreman knowledge sentence <页面路径> S-12 edit|confirm|withdraw|restore [--text …] [--reason …]
coreman knowledge add-sentence <页面路径> <这句话> [--section 小节]
coreman knowledge edit-page <页面路径> [--title …] [--summary …] [--merge-into 页面路径]
coreman knowledge history [页面路径] [--edition live|shadow] [--limit 50]
coreman knowledge undo <改动编号>
coreman knowledge usage                                # 近 30 天 AI 员工的查询，最常查不到什么
coreman knowledge feedback [--status open|resolved|dismissed] [--limit 50]
coreman knowledge handle <反馈编号> [--status resolved|dismissed|open]
coreman knowledge runs [--limit 20]
coreman knowledge chats [--state scanning|skipped|manual]
coreman knowledge exclude <群标识> [--platform feishu|wecom] --yes
coreman knowledge include <群标识> [--platform feishu|wecom]
coreman knowledge items [--source …] [--kind …] [--status …] [--search 词或 K-123] [--limit 50]
coreman knowledge purge K-123 K-124 --yes
./deploy/coreman knowledge run [--cold-start] [--limit 500] [--apply]   # 只能在平台容器里执行
```

改句子、改页面、撤销只在换成平台保管之后能用。`--keywords` 整体替换，空字符串清空。`exclude` 会清除从这个群抽出的条目，`purge` 清除指定条目，两者都要 `--yes`；Wiki 里对应的内容由 scheduler 在几分钟内去掉。`run` 直连数据库、不经管理接口，不需要 `--as`，不加 `--apply` 只列出会读多少材料。

## 首次登录信息

```bash
./deploy/coreman setup-info                # 正式部署
docker compose run --rm setup-info         # 快速体验版
```

打印管理台地址、引导管理员的用户名和密码，不需要 `--as`，也不经管理接口；从部署的密钥文件读取，不会写进日志。

## 其余操作

管理后台的其他操作可以直接调接口，路径与管理后台请求的一致，返回接口的 `data`：

```bash
coreman api get /api/admin/cron-jobs --param page=1
coreman api post /api/admin/announcements --data @announcement.json
coreman api put /api/admin/cron-jobs/<id> --data @job.json --if-match 3
coreman api post /api/admin/cron-jobs/<id>/run
```

需要乐观锁的接口（返回体里带 `version` 的记录）要用 `--if-match` 带上当前版本号。
