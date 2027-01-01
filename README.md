<p align="center"><img src="docs/brand/social-preview/v2/social-preview.png" width="760" alt="CoreMan：团队多 Agent 与人机协作底座"></p>

<p align="center">
  <a href="https://github.com/wxkingstar/CoreMan/actions/workflows/ci.yml"><img src="https://github.com/wxkingstar/CoreMan/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <a href="https://github.com/wxkingstar/CoreMan/releases"><img src="https://img.shields.io/github/v/release/wxkingstar/CoreMan" alt="Release"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-16756B" alt="MIT License"></a>
  <a href="https://nipunaranasinghe.github.io/awesome-ai-agents/#emerging?q=CoreMan"><img src="https://img.shields.io/badge/Emerging_in-Awesome_AI_Agents-0969da" alt="Emerging in Awesome AI Agents"></a>
</p>

<p align="center">中文 · <a href="README.en.md">English</a></p>

# CoreMan

**自托管的团队多 Agent 协作与人机协作底座。**

把 Claude Code、Codex、OpenCode、Antigravity 接入团队的飞书和企业微信，组织成各司其职的 AI 员工团队——它们在你们自己的机器上运行，通过统一的任务平台、调度员、组织知识库、按人鉴权的业务系统代理和发布门禁，与同事以及彼此协作，把研发、运营、数据、运维等工作真正跑成闭环。

**视频了解 CoreMan**

| [![平台篇 · 别再让人当接口](web/public/films/platform.jpg)](https://cdn.jsdelivr.net/gh/wxkingstar/CoreMan@8f03a1d58514abd96e120897400879207054dae3/web/public/films/platform.mp4) | [![开发篇 · 刚好一百元，为什么没减？](web/public/films/checkout.jpg)](https://cdn.jsdelivr.net/gh/wxkingstar/CoreMan@8f03a1d58514abd96e120897400879207054dae3/web/public/films/checkout.mp4) |
| :---: | :---: |
| [▶ 平台篇 · 别再让人当接口](https://cdn.jsdelivr.net/gh/wxkingstar/CoreMan@8f03a1d58514abd96e120897400879207054dae3/web/public/films/platform.mp4) | [▶ 开发篇 · 刚好一百元，为什么没减？](https://cdn.jsdelivr.net/gh/wxkingstar/CoreMan@8f03a1d58514abd96e120897400879207054dae3/web/public/films/checkout.mp4) |
| 02:08 · [下载 MP4](web/public/films/platform.mp4?raw=true) | 01:04 · [下载 MP4](web/public/films/checkout.mp4?raw=true) |

- **多 Agent 协作，不止是群里一个机器人**：按业务域设专职 AI 员工，由调度员统一接单、拆子任务、协调多人多员工配合，并用不同模型互审代码与产出；每天自动从群聊、任务和规则文档沉淀团队知识库。
- **可控的人机协作边界**：调用飞书与内部业务系统始终以**提问人本人身份**鉴权；写操作弹确认卡、批量写先试跑后执行、高风险走审批、代码合并与上线按仓库放行门禁由负责人拍板。
- **多模型、多机自托管执行**：不绑定单一厂商，同时调度 Claude Code、Codex、OpenCode、Antigravity；AI 在你自己的机器和隔离用户下执行，工作文件不出内网，额度耗尽自动换席位、换机器、换底座续跑。
- **扫码即建，为团队治理设计**：飞书 / 企业微信扫码建机器人、长连接免公网回调；团队角色、技能审批、任务账本、定时任务、对话记录、用量统计与审计日志开箱即有。

> [!NOTE]
> - CoreMan 不提供模型额度。请自行安装并登录 Claude Code、Codex 等 CLI，使用你自己的订阅或 API 账号。
> - **平台能力说明**：飞书支持完整能力（富卡片、群聊旁听与调度、任务平台进度卡、个人助理、应用权限发布等）；企业微信目前支持基础聊天、扫码建机器人与个人授权。

## 它能做什么

- **在群里分担工作，也能盯告警值班**：「@运营助手 核查昨天异常订单」。回复以飞书富卡片流式输出，可折叠查看思考过程，支持图片、文件、语音和引用消息；长任务卡片展示进度和状态，完成后提醒回来看。登记告警机器人为告警来源后，群里一报线上告警就会自动介入排查并去重。
- **用统一任务平台协作与派单**：人和 AI 员工之间派活、转交、验收，AI 员工可把复杂需求拆成子任务交给其他员工或同事，结果自动回流；拿不准时也能直接转给指定同事，回复后接着处理。外部业务系统还可以通过 API 给 AI 员工派单并闭环。
- **群聊旁听、调度员分派与团队知识库**：新建飞书员工默认「只看不说」记录群上下文；配一位调度员后，它会把群里的请求记成任务、分派给合适的 AI 员工并跟进到完成，跨领域需求由它牵头协调。调度员知识库每天自动从群对话、任务记录、规则文档和系统目录里编译团队活文档。
- **调用业务系统，安全执行批量写操作**：管理员按 OpenAPI 规范登记内部系统（支持区分生产与测试环境），AI 员工按提问人身份经平台代理调用；写操作先发确认卡，批量写操作先试跑确认、后台逐项执行并留档，高风险操作走审批。
- **端到端写代码、跨模型评审与发布放行**：工作目录是 Git 仓库时打开开发模式，每个会话在独立 worktree 里改代码、开 PR，并启动开发环境预览；可另配不同模型的 AI 员工专职拉取 PR 做代码评审与端到端测试。接上 GitHub webhook 后，等 CI 或合并事件自动叫醒任务；合并与上线按「仓库放行」规则由指定负责人同意。
- **按时自动干活**：成员在私聊里说一句「每个工作日 9 点总结数据变化」，点确认就能自建个人定时任务；支持配置预检脚本，无异常时不唤醒 AI 以节省额度。管理员也可配置团队定时任务，把结果推送到群聊、私聊或邮件。
- **替你办本人的事务**：用到飞书时点一下它发来的授权卡片，或在私聊里发「连接企业微信」，即可按授权档位以你的身份读写消息、日程、邮件、任务、文档、多维表格和审批；有后果的写操作先由你点卡片确认。
- **做你的专属个人助理（按需开通）**：为个人单独开通后，它替你盯飞书消息、记待跟进事项、整理个人知识库（兼容 Obsidian 笔记），按免打扰设置发摘要；发出的写操作在场点卡片确认，不在场走审批。

**常见团队用法**：按业务或系统划分专职 AI 员工（例如研发、运营、数据、运维各司其职），再配 1 位调度员负责群内接单分派与知识库沉淀、1～2 位不同模型的评审员把关代码 PR，挂接不同 CLI 底座的多台运行时机器自动分担额度与切换。

## 工作原理

```mermaid
flowchart LR
    Chat["飞书 / 企业微信<br/>群聊、私聊"] <-->|平台长连接| CM["CoreMan<br/>管理台、调度、权限"]
    CM <-->|Runtime 主动连回| RT["Runtime<br/>你的服务器或电脑"]
    RT --> CLI["Claude Code / Codex / OpenCode / Antigravity<br/>在 AI 员工的工作目录里执行"]
```

- **CoreMan** 是用 Docker Compose 部署的管理端，负责收发聊天消息、排队调度、权限和数据存储。
- **Runtime** 是装在 Linux 或 macOS 用户环境里的守护进程。它主动连回 CoreMan，所在机器不需要开放入站端口；一个 Runtime 同时提供这个用户已登录的各个 CLI，每个 CLI 可以登记多个账号席位。
- **AI 员工** 由一个飞书或企业微信机器人、一个 Runtime、模型、工作目录、提示词和技能组成。

各组件的关系见 [架构与服务拓扑](docs/architecture.md#service-topology)，术语见 [术语表](docs/glossary.md)。

## 快速开始

下面的流程在一台电脑上就能跑通。有两条路：先用「快速体验」几分钟跑起来；要长期使用再走「正式部署」。

### 快速体验（推荐先用这个）

**准备：** 一台装有 Docker（含 Compose v2）的电脑，并在这台电脑上装好、登录 Claude Code 或 Codex 等至少一个。

**开始前确认：**

- **系统与 Python**：这台电脑的系统是 macOS 或 Linux（运行时不支持 Windows），并装有 Python 3.10 或以上，Debian / Ubuntu 还要先装 `python3-venv`；不满足时，引导第二步接入运行时的安装命令会直接报错退出。
- **Git**：从 Git 仓库装技能、拉取代码仓库、使用开发模式都要用到，没装时这些操作会失败。
- **Linux 常驻**：运行时装成用户级 systemd 服务，先执行 `loginctl enable-linger`，否则退出登录后它就停了；没有用户级 systemd 时只起一个后台进程，开机不会自动启动。完整要求见 [Runtime 安装说明](runtime_daemon/README.md#系统要求)。
- **扫码账号**：飞书账号要属于某个企业（没有可以在飞书里免费建一个），且不是国际版 Lark，否则引导第三步扫码后建不出 AI 员工；也可以改用企业微信扫码。详见 [飞书接入](docs/feishu.md#扫码创建与管理飞书应用)。
- **`--wait` 报错**：`docker compose up -d --wait` 报错不一定是启动失败，个别 Compose 版本会因为 `init`、`migrate`、`storage-init` 这几个跑完就退出的一次性服务而报错；改用 `docker compose up -d`，再用 `docker compose ps` 确认其余服务都在运行，就可以接着执行 `setup-info`。详见 [运行维护](docs/operations.md#快速体验版)。

```bash
mkdir coreman && cd coreman
curl -fsSLO https://github.com/wxkingstar/CoreMan/releases/latest/download/compose.yaml
docker compose up -d --wait
docker compose run --rm setup-info
```

打开打印出的地址登录，按引导完成四步：确认访问地址，在这台电脑上接入运行时，扫码创建第一个 AI 员工，在聊天里发第一条消息。

- 8080 端口被占用，或要用别的地址访问时，在 `compose.yaml` 旁边建一个 `.env` 文件写上 `COREMAN_PORT=9000`（端口随意；需要时再加一行 `COREMAN_PUBLIC_URL=...`），再执行上面的命令。Compose 会自动读这个文件，之后的 `setup-info` 也会打印同一个地址。
- 快速体验版仅供体验，不能迁移到正式部署；不要了就 `docker compose down -v`，会清掉全部数据。
- 部署细节与升级见 [运行维护](docs/operations.md#快速体验版)。

### 正式部署

**准备：**

- 一台装有 Git、Python 3 和 Docker（含 Compose v2）的电脑或服务器，用来运行 CoreMan。
- 一个装好并登录了 Claude Code、Codex、OpenCode 或 Antigravity 中至少一个的 Linux / macOS 用户环境，用来运行 Runtime。试用时可以就是上面这台电脑。
- 一个飞书或企业微信账号，用来扫码创建机器人。

#### 1. 启动 CoreMan

```bash
git clone https://github.com/wxkingstar/CoreMan.git
cd CoreMan
cp .env.example .env
./deploy/coreman build
./deploy/coreman up
```

首次构建要下载容器镜像和 Python、Node.js、Go 依赖，耗时取决于网络。`up` 会自动生成加密密钥、数据库密码和管理员密码，并写回 `.env`，请妥善备份这个文件。

启动后打开 <http://localhost/>，用户名为 `admin`，密码用下面的命令查看：

```bash
./deploy/coreman setup-info
```

80 端口被占用时，先在 `.env` 里设置 `CADDY_HTTP_PORT=8080`、`CADDY_HTTPS_PORT=8443`、`PUBLIC_BASE_URL=http://localhost:8080`，再执行 `./deploy/coreman up`。

#### 2. 接入 Runtime

在「运行时管理」点「安装运行时」，填写项目主目录（AI 员工的工作目录都会建在它下面），生成安装命令。到已经登录这些 CLI 的用户环境里执行这条命令，安装完成后列表里就会出现这台机器，并显示各个 CLI 的登录状态和额度。

<p align="center"><img src="docs/images/readme/zh/install-runtime.png" width="620" alt="安装运行时：复制一条 curl 命令到目标机器执行"></p>

Linux 需要用户级 systemd，Debian / Ubuntu 还要先安装 `python3-venv`，完整要求见 [Runtime 安装说明](runtime_daemon/README.md)。

#### 3. 创建 AI 员工

在「AI 员工」点「新建 AI 员工」，填写标识和名称，选择刚才的运行时，点「扫码创建飞书机器人」，再用飞书扫码确认。飞书机器人和 AI 员工会一起创建好（国际版 Lark 暂不支持扫码创建）。

<p align="center"><img src="docs/images/readme/zh/create-employee.png" width="820" alt="新建 AI 员工：填写三项后用飞书扫码"></p>

用企业微信时，把平台切换为企业微信，点「扫码创建企业微信机器人」；扫码建出的机器人默认仅个人使用，要让同事也能发消息，需在电脑端企业微信里把它的使用模式改为「多人使用」。已有机器人也可以在「更多设置」里手动填写凭证。平台侧的准备和限制见 [飞书接入](docs/feishu.md) 与 [企业微信接入](docs/wecom.md)。

#### 4. 在聊天里使用

在飞书或企业微信里找到这个机器人，私聊它，或者把它拉进群并 @ 它。每轮对话都会出现在「对话记录」里，连接和任务队列的状态在「平台运行状态」里查看。没有收到回复时，先看这两个页面，再对照上面的接入文档排查。

## 管理台

所有 AI 员工集中在一个列表里，按平台、运行时、模型和团队查找：

![AI 员工列表](docs/images/readme/zh/console-bots.png)

每台机器上各个 CLI 是否登录、是否在线、额度还剩多少，都能在运行时管理里看到：

![运行时管理](docs/images/readme/zh/console-runtimes.png)

管理台支持中文、日文和英文。管理台能做的事，`coreman` 命令行也都能做：在服务器上直接执行，或在自己电脑上 `coreman login` 后以本人身份操作远程 CoreMan。

## 功能一览

- **聊天接入**：飞书、企业微信长连接收发；飞书富卡片流式回复（按钮、表单、人员、图片、折叠面板）与思考过程；图片、文件、语音转写、合并转发、引用消息；群话题独立会话；上一条还在处理时新消息排队并让你选择等待或停下；长任务进度卡与完成提醒；建议追问；飞书斜杠指令（`/new`、`/stop` 等）。
- **群聊旁听与调度**：不 @ 也能在该说话时接话（新建的飞书机器人默认旁听：只记录不发言），同群多个机器人只让最合适的接；登记告警来源后，群内告警消息自动触发排查与去重；调度员把请求记成任务、交接给执行员工、按需跟进，也能自己牵头多人配合的目标；调度员知识库每天从规则文档、任务、群对话和系统目录里编译团队职责与口径。
- **任务平台与定时任务**：人与 AI 员工之间派活、转交、验收；AI 员工可以拆子任务给别的员工或同事，结果自动回流；截止提醒、统一账本，人工求助也并入其中；接入 GitHub webhook 与外部审批回调，CI 跑完、PR 合并或审批有结果时自动叫醒任务；支持成员私聊自建定时任务与预检脚本（无变化不唤醒 AI）。
- **AI 员工**：扫码创建机器人，提示词、模型、推理强度、输出详细度、工作目录、协作者、使用白名单与团队归属；规则文档放在 `AGENTS.md` 和 `docs/` 并每日备份到 Git；飞书应用的权限、菜单、可用范围和发布也能在管理台里完成。
- **运行时**：Claude Code、Codex、OpenCode、Antigravity 四种底座；人人可注册私有或公开的运行时；多席位管理台登录与整机切换；额度按账号采集展示；额度用完时自动换席位、换机器、再换底座，工作目录、记忆和会话跟着走；同一网络区的节点之间局域网直连换机；节点每 30 分钟自动清理闲置依赖缓存、临时检出与过期任务目录。
- **个人授权与个人助理**：成员按档位授权 AI 员工读取和办理本人的飞书、企业微信事务，用到时自动弹出授权并续接；个人助理是每人一份的专属应用，盯消息、待跟进、子任务、能力缺口、个人知识库，内容按本人密钥加密。
- **业务系统**：接口目录（OpenAPI 规范）分层浏览与搜索；按提问人签发短期令牌，或以 MCP 交付；平台代理调用，写操作确认卡、高风险操作走审批、批量写操作试跑与进度页；区分真实环境与测试环境；业务系统可以通过 API 代员工发起任务。
- **技能与开发**：从 Git 插件市场同步技能、安装审批、全局技能、MCP 技能与 OAuth 授权、环境预设、记忆同步；开发模式按会话建 worktree 开 PR，开发环境预览热更新；支持按仓库配置合并与上线的「仓库放行」负责人；成员凭证经安全表单收集，可一次性使用。
- **对外接口**：成员 API 令牌驱动 AI 员工（私聊或群承接），成员本机经 OAuth 接入目录 MCP，`/docs` 文档站同时提供网页和给 AI 读的 `llms.txt`。
- **团队与治理**：团队、角色、新成员默认团队、通讯录定时同步与扫码登录、加密凭证、用量与成本统计（内置官方模型价格）、AI 员工体检、审计日志、公告与版本更新页。
- **自托管运维**：Docker Compose 部署、数据库迁移、网关排空升级与回滚、可选 S3 兼容对象存储、Prometheus 指标与告警、覆盖全部管理页面的命令行。

## 部署到生产环境

- **域名与 HTTPS**：在 `.env` 中把 `CADDY_SITE_ADDRESS` 设为你的域名（例如 `coreman.example.com`），`PUBLIC_BASE_URL` 设为对应的 `https://` 地址，Caddy 会自动申请证书。浏览器和所有 Runtime 都需要能访问这个地址。
- **平台登录与通讯录**：在「团队与用户」建立团队，在「平台应用」配置通讯录同步和登录。确认平台登录可用后，在「设置」中关闭引导管理员登录。
- **执行边界**：AI CLI 以 Runtime 所属系统用户的权限运行。请为 Runtime 准备独立、最小权限的系统用户，按需隔离文件和网络；提示词约束不能代替操作系统隔离。信任模型见 [安全说明](SECURITY.md)。
- **工作目录容量与换机**：开启自动换机或开发模式时，避免在工作目录里长期存放大体积数据文件或大量未提交改动，否则可能超出迁移上限导致换机失败；运行时节点内置定期清理（闲置依赖缓存、临时克隆、已关闭任务目录等），规则见 [工作目录定期清理](docs/features/workspace-cleanup.md)。
- **升级与备份**：用 `./deploy/coreman build` 构建新版本，再用 `./deploy/coreman upgrade all <标签>` 滚动升级，详见 [运行维护](docs/operations.md)。定期备份 `.env`、数据库和对象存储，步骤见 [备份与恢复](docs/operations.md#备份与恢复)；`MASTER_KEY` 丢失后，库里加密保存的凭证无法解密。

当前处于 1.x 系列，每日发布补丁版本（最新版本号见顶部 Release 徽章），带镜像和快速体验用的 `compose.yaml`，逐日变化见 [GitHub Releases](https://github.com/wxkingstar/CoreMan/releases)，汇总见 [CHANGELOG](CHANGELOG.md)。

## 文档

- 概念与结构：[术语表](docs/glossary.md) · [架构与服务拓扑](docs/architecture.md#service-topology)
- 接入与能力：[飞书](docs/feishu.md) · [企业微信](docs/wecom.md) · [技能与审批](docs/skills-management.md) · [记忆](docs/memories.md) · [定时任务](docs/cron-jobs.md) · [人工求助](docs/escalations.md) · [飞书 AI 员工协作](docs/features/feishu-bot-collaboration.md) · [向同事求助](docs/features/feishu-human-collaboration.md) · [个人凭证](docs/features/personal-credentials.md) · [个人助理扩展](docs/features/assistant-extensions.md) · [规则文档与每日备份](docs/features/rules-backup.md) · [调度员知识库](docs/features/dispatcher-knowledge-base.md) · [飞书富卡片](docs/features/feishu-rich-cards.md) · [开发模式](docs/features/dev-mode.md) · [GitHub webhook](docs/github-webhook.md) · [审批结果回调](docs/approval-callback.md) · [通过 API 驱动 AI 员工](docs/features/api-tasks.md)
- 运行时：[多席位](docs/features/runtime-seats.md) · [自动切换](docs/features/runtime-auto-switch.md) · [工作目录定期清理](docs/features/workspace-cleanup.md) · [文件存放规范](docs/features/workspace-files.md) · [OpenCode](docs/features/opencode-runtime.md) · [外部模型供应商](docs/features/custom-model-providers.md) · [Antigravity](docs/features/antigravity-runtime.md) · [运行时观测](docs/runtime-observations.md)
- 运维与集成：[运行维护](docs/operations.md) · [管理命令](docs/admin-cli.md) · [基础设施 API](docs/infrastructure-api.md) · [业务系统操作目录](docs/business-system-catalog.md) · [业务系统 MCP 交付](docs/features/system-mcp.md) · [业务令牌提供方](docs/business-token-providers.md) · [云签名代理与审批](docs/tower-approval.md) · [对象存储](docs/object-storage.md) · [统计与体检](docs/statistics-and-health.md) · [IM 回复时限](docs/im-reply-lifecycle.md) · [文档站](docs/docs-site.md)
- 运行环境：[Runtime Daemon](runtime_daemon/README.md) · [Linux 环境手册](docs/environment-creation/README.md)
- 参与开发：[本地开发与测试](docs/development.md)

## 参与贡献与安全

欢迎提交 Issue 和 Pull Request。提 Issue 时请附上版本、复现步骤和脱敏后的日志；提 PR 时说明改动目的和验证方式，本地开发与测试方法见 [本地开发与测试](docs/development.md)。请不要上传真实的 `.env`、平台凭据、安装令牌、聊天记录、通讯录、数据库备份或内部系统截图。

发现凭据泄露或可利用的漏洞时，请通过仓库的私密漏洞报告渠道联系维护者（启用后可用），不要在公开 Issue 中披露细节。更多约定见 [安全说明](SECURITY.md)。

## 许可证

本项目采用 [MIT License](LICENSE)。第三方代码和图标保留各自的版权与许可证，见 [第三方声明](THIRD_PARTY_NOTICES.md)。
