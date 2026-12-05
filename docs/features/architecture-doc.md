# 项目员工的架构现状文档

负责一个代码仓库的 AI 员工维护一份「架构现状」：仓库与模块、接口边界、数据归属、各环境差异、定时任务、对接的外部系统。调度员的知识库以它为准判断「系统现在是什么样」，群聊里「要做、要改」的说法只记成计划或决定（见[调度员知识库](dispatcher-knowledge-base.md)）。

员工只写草稿，不碰 Git；平台每天把草稿同步进它负责的仓库。这样员工不需要合并权限，草稿也不会和员工手上的开发分支冲突。

## 员工怎么写

- 草稿写在工作目录的 `.coreman/架构现状.md`，同目录放一个内容为 `*` 的 `.gitignore`，草稿就不会出现在员工自己仓库的 Git 状态里。
- 开头写一行「最后核对：YYYY-MM-DD（主分支 <提交号>）」。超过 14 天没更新或没有这一行的，同步结果里记为过期（`stale`）。
- 用代码、日志、数据核对过再写；不写密钥、账号、网络地址。

## 平台怎么同步

配置后 scheduler 每 24 小时同步一轮（每 10 分钟看一次是否到期，上一轮的结果记在 settings 表的 `arch_doc.last_run`），每个登记的员工：

1. 读草稿。没有草稿记为 `no_draft`；草稿超过 200 KiB、不是 UTF-8 文本时记为 `failed`；疑似含密钥时记为 `refused`，不同步。
2. 和仓库默认分支上的 `docs/架构现状.md` 比对，相同记为 `unchanged`。
3. 以 GitHub App 的身份从默认分支的最新提交建一个只改 `docs/架构现状.md` 的提交，推到固定分支 `coreman/architecture-doc`，开 PR（上一轮没合并成的 PR 直接复用）。
4. 合并前再列一遍 PR 的改动文件，不是恰好这一个文件就不合并（`refused`）；按刚提交的 SHA squash 合并（`merged`），合并后删掉分支。GitHub 拒绝合并时记为 `merge_refused` 并保留 PR，下一轮再试。

App 令牌每个仓库单独申请，只覆盖这一个仓库、只要 Contents 与 Pull requests 写权限。停用、未分配运行时、工作目录不在「就绪」状态的员工记为 `inactive`。整轮失败一小时后重试。

调度员知识库读员工规则文档时，也优先读这份草稿（比员工本地签出的仓库新），并排在 `AGENTS.md` 之后、其余文档之前。

## 配置

1. 建一个 GitHub App，仓库权限 Contents、Pull requests 设为 Read and write，安装到要同步的仓库上。
2. 仓库的主分支规则（ruleset）要求经 PR 合并时，把这个 App 加进放行名单（bypass，模式选 pull request），否则会一直是 `merge_refused`。
3. 在 `.env` 里配置后重启 scheduler：

   ```bash
   ARCH_DOC_REPOS={"erp-bot": "company/erp", "bi-bot": "company/bi"}
   ARCH_DOC_APP_ID=123456
   ARCH_DOC_APP_PRIVATE_KEY="-----BEGIN RSA PRIVATE KEY-----..."
   ```

4. 不想等第一次定时同步，可以先手动跑一轮。不加 `--apply` 只读草稿、报告过期情况，加上才开 PR 并合并：

   ```bash
   ./deploy/coreman arch-doc
   ./deploy/coreman arch-doc --apply
   ```

合并到默认分支会触发仓库自己的 CI 与发布流程；只想文档变更不触发发布时，在仓库的工作流里忽略 `docs/**`。

scheduler 日志事件：`arch_doc_done`（各状态的员工数、过期数）、`arch_doc_bot_failed`（单个员工失败的原因）。
