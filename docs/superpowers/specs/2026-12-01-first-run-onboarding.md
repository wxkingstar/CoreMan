# 首次上手：一键启动与引导

状态：设计中。

## 背景

外部团队第一次试用 CoreMan，要走完下面这些才能在聊天里收到第一条回复：

- 克隆仓库，`deploy/coreman build` 在本地编译 Node、Go、Python（几十分钟），再 `up`。
- `grep .env` 找管理员密码。
- 在 27 个菜单里自己找到「运行时管理」，装运行时；`PUBLIC_BASE_URL` 默认 `http://localhost`，
  运行时装在别的机器上会连不上，页面没有提示。
- 找到「AI 员工」，填表、扫码。
- 去聊天里发消息，收不到回复时不知道该看哪个页面。

每一步都能走通，但没有一步告诉使用者「下一步做什么、现在卡在哪」。

## 目标

一台装了 Docker 和 Claude Code（或 Codex 等）的电脑，**30 分钟内从拿到 CoreMan 到在飞书或企业微信里收到第一条回复**。
以干净机器实测计时验收。

## 不做

- 生产部署流程不变：`deploy/coreman` 的蓝绿网关、滚动升级、回滚照旧。
- 快速体验版只用于体验：不支持迁移到生产部署，正式使用请用 `deploy/coreman` 重新安装。管理台在快速体验版上显示一条常驻提示说明这一点。
- 执行隔离、凭据不进运行时另立设计，这里不涉及。
- 员工模板、管理台「基础 / 进阶」分层、时区等默认值清理、英文文档，放到后续。
- 国际版 Lark 仍不支持扫码创建。

## 决定

1. **一个 Compose 文件一键起全套**：使用发布到 GHCR 的镜像，不在本地编译；不需要克隆仓库、不需要手写 `.env`。
2. **运行时默认装在使用者自己的电脑上**：直接复用这台电脑上已安装、已登录的 Claude Code / Codex 等，不另起运行时容器。
3. **进系统后自动进入引导**，四步：确认访问地址 → 接入运行时 → 创建第一个 AI 员工 → 发第一条消息。每一步的完成与否由平台实时检测，不靠使用者自己勾选。
4. **飞书或企业微信应用不单独作为前置步骤**：扫码创建 AI 员工时会自动建应用。成员登录与通讯录同步（「平台应用」）放到引导完成后的可选项；没有它，任何人都能和机器人聊天，只是按人识别的功能（个人授权、业务系统、使用白名单）不可用。

## 一键启动

### 使用方式

```bash
mkdir coreman && cd coreman
curl -fsSLO https://github.com/<owner>/CoreMan/releases/latest/download/compose.yaml
docker compose up -d --wait
docker compose run --rm setup-info
```

最后一条命令打印管理台地址和首次登录的账号密码（见下文「首次登录」）。

### compose.yaml（快速体验版）

作为发布产物随每个 `v*` 标签生成（`release.yml` 增加一步，把镜像标签写进文件），与 `deploy/docker-compose.yml` 分开维护：

| 服务 | 说明 |
|---|---|
| `init` | 一次性。首次运行生成 `MASTER_KEY`、`SESSION_SECRET`、数据库密码、引导管理员密码，写进命名卷 `coreman-secrets`；已存在则跳过 |
| `postgres` | 同生产 |
| `migrate` | 一次性，依赖 `init` 与 `postgres` 健康 |
| `api` | 单实例 |
| `worker` | 单实例 |
| `scheduler` | 单实例 |
| `gateway-feishu`、`gateway-wecom` | 各一个，不做 a/b |
| `caddy` | 默认映射宿主 `8080`（避开常被占用的 80），`PUBLIC_BASE_URL` 默认 `http://localhost:8080` |

配置读取：`init` 把密钥写成 `coreman-secrets` 卷里的 `coreman.env`（`KEY=VALUE`）与 `postgres_password`；其余服务的命令统一经 `sh -c 'set -a; . /run/coreman/coreman.env; set +a; exec ...'` 载入后启动，postgres 用 `POSTGRES_PASSWORD_FILE`。Python 配置代码不变。
快速体验版给各服务设 `COREMAN_DEPLOYMENT=quickstart`，管理台据此显示「仅供体验」的常驻提示。
可调项（端口、访问地址）用 compose 的环境变量覆盖：`COREMAN_PORT=9000 docker compose up -d`。

### 首次登录

不再要求从 `.env` 里找密码，仍沿用现有的引导管理员（`BOOTSTRAP_ADMIN_USERNAME` / `BOOTSTRAP_ADMIN_PASSWORD`），不新增认证方式：

- 密码不写进任何日志（现有约定，`tests/unit/test_coreman_script.py` 有断言）。
- `init` 首次运行时生成引导管理员密码写进卷里，日志只打印管理台地址和「查看账号密码」的命令。
- 新增 `coreman setup-info`：只在使用者主动运行时把地址、用户名、密码打印到终端。快速体验版为 `docker compose run --rm setup-info`（`tools` profile 下的一次性服务，同样先载入密钥文件）；生产部署为 `deploy/coreman setup-info`。
- 引导未完成且只启用了引导管理员登录时，登录页显示一行提示，给出上面的命令。

`deploy/coreman up` 结束时同样只提示 `deploy/coreman setup-info`，不再让使用者去 `.env` 里找。

## 引导

### 入口与状态

- 新增页面 `/setup`。平台管理员登录后，若 `settings.onboarding_completed_at` 为空，首页自动跳到 `/setup`；页面右上角可「跳过引导」（写入完成时间），之后可从首页的提示条重新打开。
- 每一步是否完成**按当前实际状态计算**（下表），不另存步骤进度。刷新页面、换浏览器、中途离开再回来，看到的都一样。
- 新增只读接口 `GET /api/admin/onboarding`，返回四步的状态与每步的诊断信息；页面每 3 秒轮询，进入完成状态后停止。

| 步骤 | 完成条件 | 未完成时页面显示 |
|---|---|---|
| 1 确认访问地址 | 浏览器当前地址与 `PUBLIC_BASE_URL` 一致 | 两者不一致时提示修改方法；为 `localhost` 时说明「运行时只能装在这台电脑上」 |
| 2 接入运行时 | 至少一个运行时在线，且至少一个 CLI 为已安装、已登录（`login=ready`） | 安装命令、安装进度、每个 CLI 的状态与修复提示 |
| 3 创建 AI 员工 | 至少一个启用的 AI 员工，其网关长连接已建立 | 名称输入、平台选择、扫码 |
| 4 发第一条消息 | 第 3 步那个员工有一轮对话成功回复（`chat_logs`） | 在飞书或企业微信里怎么找到它；失败时显示原因 |

四步全部完成后显示完成页，并写入 `onboarding_completed_at`。

### 第 1 步：确认访问地址

- 页面比较 `location.origin` 与 `PUBLIC_BASE_URL`：
  - 一致：自动完成。
  - 不一致：说明运行时和飞书卡片里的链接都用 `PUBLIC_BASE_URL`，给出修改方法（快速体验版：`COREMAN_PUBLIC_URL=... docker compose up -d`）。
- 为 `localhost` 时也算完成，但提示「运行时只能装在这台电脑上；要装到别的机器，请改成局域网地址或域名」。这与默认做法（装在自己电脑上）一致，不阻塞。

### 第 2 步：接入运行时（默认装在本机）

- 页面直接生成安装链接（复用 `POST /api/admin/runtime-nodes/install-links`），默认值：
  - 名称：浏览器识别出的系统 + 「我的电脑」，可改；
  - 项目主目录：`~/CoreMan`，可改。安装链接允许以 `~/` 开头的主目录：安装脚本在目标机器上展开成绝对路径，注册时平台核对展开结果以同样的相对路径结尾，节点记录展开后的绝对路径；
  - 可见范围：所有人（不用私有：扫码人认领后成为员工的创建者，私有运行时只有所有者能选，会挡住他之后编辑员工）。
- 安装命令默认带 `--replace`（用户决定）：这台电脑已装过 Runtime 时直接停止并整体备份旧的再重装，命令下方说明这一点与「原节点会离线」；没装过时该参数无影响。
- 显示一条安装命令，旁边列出这台系统的前置条件（按浏览器识别的系统切换 macOS / Linux 说明，Linux 写明 `loginctl enable-linger` 与 `python3-venv`）。
- 执行命令后页面自动推进，不需要点「下一步」：
  1. 等待安装（安装链接被使用、节点首次心跳）；
  2. 列出该节点上每个 CLI 的状态：
     - 未安装：给出官方安装方式的链接；
     - 未登录：提示「在这台电脑的终端里运行 `claude`（或 `codex login`）完成登录」，运行时下次心跳自动刷新；
     - 已就绪：显示账号与额度。
- 至少一个 CLI 就绪即完成。超过 5 分钟没有心跳时，提示常见原因（链接过期、`PUBLIC_BASE_URL` 不可达、私有证书），并给出 `coreman-runtime` 的日志查看命令。
- 页面写明执行边界：AI 会以这台电脑当前用户的身份运行，能读写该用户可访问的文件；正式使用请改用独立的系统用户或机器（链接到 `runtime_daemon/README.md`）。

### 第 3 步：创建第一个 AI 员工

- 只问两件事：**平台**（飞书 / 企业微信，默认飞书）和**名称**。其余全部用默认值：
  - 标识：由名称生成，冲突时加后缀；
  - 运行时：第 2 步接入的那个；底座取第一个就绪的 CLI，模型取目录默认；
  - 工作目录、提示词、详细度等：沿用新建 AI 员工的默认值。
- 点「扫码创建」后复用现有扫码流程（飞书 `feishu_apps/registration.py`，企业微信 `ai/qc`），扫码成功即创建员工。
- 创建后等待网关长连接建立；超过 1 分钟未连上时显示网关最近一次错误。
- 企业微信额外提示：扫码建出的机器人默认「仅个人使用」，要让同事使用，需在电脑端企业微信里改为「多人使用」（无接口可调）。

### 第 4 步：发第一条消息

- 页面告诉使用者在哪找到它：飞书「搜索机器人名称」、企业微信「工作台 / 智能机器人」，并给出可以直接发的一句话，例如「你好，介绍一下你能做什么」。
- 检测这个员工的 `chat_logs`：
  - 出现一轮成功回复：完成；
  - 出现失败：显示失败原因（运行时忙、CLI 未登录、额度用完、超时），附对话记录链接；
  - 5 分钟内没有任何入站消息：提示检查可用范围（飞书）或使用模式（企业微信），并显示网关连接状态。

### 扫码人认领管理员身份

引导管理员是本地账号，不对应任何飞书或企业微信身份。管理员自己在聊天里和机器人对话时会被当成「未知发言者」，只发给创建者的提醒卡片（例如飞书应用缺权限）也到不了他。

处理办法（只在飞书实现；企业微信扫码接口只返回 botid 与 secret，不带扫码人身份，不做认领）：

- 飞书扫码成功时已拿到扫码人在该应用下的 `open_id`（`registration.py` 的 `Poll.open_id`，存为 `owner_open_id`）。
- 这个员工收到的第一条来自 `owner_open_id` 的私聊消息，如果发送人还不是平台成员，就用这个员工的飞书应用按事件里的 `user_id` 查通讯录取姓名（事件本身不带姓名），建成员，授予平台管理员角色，并记为该员工的创建者。审计记为 `user.onboarding_claim`。
- 只在引导未完成、且该员工由引导管理员创建时生效；之后的员工不做认领。引导管理员账号保留，作为应急入口。

前提：事件里带 `user_id` 依赖 `contact:user.employee_id:readonly`，扫码清单已包含（`manifest.py`）。需在测试租户实测。

### 完成页

显示「已经可以在聊天里使用了」，并列出可选的下一步：

- 配置成员登录与通讯录同步（平台应用）——让同事用飞书或企业微信扫码登录管理台，并启用按人识别的功能；
- 把机器人拉进群；
- 关闭引导管理员登录（完成平台登录配置后）；
- 正式部署：改用 `deploy/coreman` 重新安装。快速体验版只用于体验，不提供迁移到生产部署的路径。

## 接口与数据

- `settings` 新增 `onboarding_completed_at`（时间，可空）。只加不改。
- 新增 `GET /api/admin/onboarding`（平台管理员）：

  ```json
  {
    "completed_at": null,
    "public_base_url": "http://localhost:8080",
    "steps": {
      "address": {"done": true, "hint": "localhost"},
      "runtime": {"done": false, "node_id": "…", "providers": [{"provider": "claude", "installed": true, "login": "required"}]},
      "bot": {"done": false},
      "first_message": {"done": false}
    }
  }
  ```

- 新增 `POST /api/admin/onboarding/complete`（完成或跳过）。
- 登录页的首次登录提示需要一个公开字段（例如在现有登录配置接口里加 `first_run_hint: bool`），只表示「引导未完成且只有引导管理员登录」，不暴露其他信息。
- 第 3 步的「只填名称」由前端组装现有建员工接口的参数完成，后端只补「由名称生成标识」。

## 验收

- 干净的 macOS 与 Ubuntu 各一台（已装 Docker、已登录 Claude Code），按 README 新的快速开始从零计时：
  - 到收到第一条回复 ≤ 30 分钟（不含 Docker 本身的安装）；
  - 全程不需要打开 `.env`、不需要查文档。
- 故意制造三种失败，引导页都要给出能照做的原因：
  - `PUBLIC_BASE_URL` 与访问地址不一致；
  - CLI 未登录；
  - 飞书应用不在发消息人的可用范围内。
- 已有部署升级后不受影响：`onboarding_completed_at` 为空但已在使用（有任何 AI 员工记录、引导管理员以外的成员或运行时节点）时，迁移直接写入完成时间，不弹引导。
