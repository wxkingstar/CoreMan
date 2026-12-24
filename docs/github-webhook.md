# GitHub webhook：事件叫醒任务

开发类任务里，AI 员工等 CI、等合并、等发布结果原本要在一轮里守着（`gh run watch`、`gh pr checks`），
或者等平台定时轮询。接上 GitHub webhook 后，员工推完代码就结束这一轮，事情发生时平台把结果交回它：

| GitHub 事件 | 平台做什么 |
|---|---|
| `workflow_run`、`check_suite` 跑完 | 有任务用 `wait_for_ci` 在等这个 PR 的 CI：这个 PR 当前提交的检查都跑完后，把结论、没过的 job 和运行链接交回它。90 分钟没收到结果也叫它自己看一眼。 |
| `pull_request` 合并 / 关掉 | 当场给这件事记「已合并」（或记一笔「被关掉了」，又打开了的接着等它合并），叫醒牵头的员工。一件事登记过几个 PR 的，哪一个有动静都认；只评审、只引用别人 PR 的事不受影响。定时轮询（`WORK_TASK_GITHUB_TOKEN`）退为 30 分钟一次的兜底，看到的合并、关掉一样叫醒。 |
| `pull_request` 有新提交（synchronize） | 是任务在跟的那个 PR 的，在任务上记下当前的提交（`delivery.head_sha`）和一条经过。 |
| `push` 到默认分支 | 查这个仓库里还开着的任务 PR 能不能合并；变成冲突（`mergeable_state = dirty`）就叫醒牵头的员工，让它先派人解决冲突再问合并。同一个提交的冲突只记一条、只叫醒一次，默认分支再往前走不重复；PR 推了新提交还冲突、或者解决过又冲突了，下次检查时再叫。需要令牌。 |
| `pull_request_review` 批准、`issue_comment` 评论 `/merge` | 评论人是这件事的技术负责人（或合并卡问的那个人），而且提交和合并卡上的一致：当作他在合并卡上点了「同意合并」（只合并，不接着发布）；一张卡问了几个 PR 的不算，要在卡上点。GitHub 用户名要先对应到成员（见下）。 |
| 发布 workflow 跑完（`workflow_run`） | 按 `GITHUB_DEPLOY_WORKFLOWS` 认出是哪个环境的发布：在包含这次合并的任务上记发布结果（环境、结论、运行链接，失败时带失败的 job 和步骤），叫醒牵头的员工。 |

认不出的仓库、PR（没有开着的任务用到它）一律忽略。合并卡、发布卡点过同意、平台自己正在合并或发布的，只记「已合并」，不另外叫醒牵头的员工：平台做完会把结果交回它。交回时没发成、后来在 GitHub 上重跑成功的，照常记发布结果并叫醒。

人暂停了的事（在进展卡上点了「暂停」、在群里叫调度员暂停，或依据的群消息撤回了）照常记阶段、记经过，但不叫醒牵头的员工，任务保持暂停。要告诉它的话攒着，点「继续推进」后和继续的那一轮一起交给它，不另外叫一轮；继续后还在等人批准的（在进展卡上暂停不会作废批准卡），等他答复后再一起交。

主干上之后别人的每次发布也都包含这次合并，不会每次都叫醒牵头的员工。同一次合并、同一个环境：

- 确认发到了（看得出版本，见下），之后的发布不再记、不再叫醒；
- 看不出版本的，发成了、没发成各说一次，发成过的不再说没发成；测试、预览环境手动触发又看不出版本的
  不说（谁都可能发一次试自己的）；
- 手动触发没发成的，只在这件事已经批准发布、在等上线时说；
- 取消的发布不算结果（多半是被更新的一次顶掉了）。

## 配置

写进部署的环境变量：

| 设置项 | 说明 |
|---|---|
| `GITHUB_WEBHOOK_SECRET` | webhook 的签名密钥（GitHub 上填的 Secret）。配了才开接口；不配时接口回 503，平台照旧只靠轮询。 |
| `WORK_TASK_GITHUB_TOKEN` | 可选，但建议配。只读令牌（Pull requests、Checks、Actions、Contents、Deployments 读）：查 PR 当前提交与能否合并、CI 每个 job 的结果、发布失败的步骤、某次发布是否包含这次合并。没配时 CI 结果按收到的事件算（只到 workflow 一级），冲突检查不做，发布只认合并提交本身。 |
| `GITHUB_DEPLOY_WORKFLOWS` | 可选，JSON。哪些 workflow 是发布：仓库（`owner/name`，`"*"` 为所有仓库）→ {环境名: workflow 名的通配}。仓库自己的优先于 `"*"`。例：`{"*": {"test": "deploy-test*", "prod": "release*"}, "acme/web": {"staging": "Deploy staging"}}`。发布 workflow 不算进 CI 结果。 |

手动触发（`workflow_dispatch`）的发布，运行记录里的提交只是触发时的默认分支，平台不当成发布版本。
依次从两处认实际发的提交，都认不出就保持未确认（照常通知、照常发发布卡）：

1. 运行标题（`run-name`）里写的提交号；
2. 这次运行自己写的 GitHub Deployment：`task` 是 `release`，`environment` 与上面配的环境名相同，
   `ref` 是实际发的提交，`payload` 带 `run_id`、`run_attempt`，由 GitHub Actions 写入且状态是 `success`。
   查它要令牌有 Deployments 读权限。

认出版本只说明线上包含哪些提交，不算有人批准或验收过。

处理在 scheduler 里，单独一条循环，5 秒一轮，巡检、读群消息慢了不拖它；接口只验签、去重、存下就回。
没有新事件时，能不能合并、CI 明细约 30 秒才向 GitHub 再读一次；GitHub 没答上来的隔得更久（见下）。

## 没处理成时

- **GitHub 没答上来**（限流、服务端出错、网络不通）或处理时出错：这条事件不算处理过，隔 1、2、5、10、
  30 分钟各再试一次，还不行才记成 `error` 并写一条 `github_hooks_event_given_up` 日志。GitHub 明确说
  没有、令牌没有权限的不重试。后面的事件照常处理，不等它。查能不能合并、查 CI 明细时没答上来，也按这个间隔
  再查；定时轮询只要有一个 PR 没答上来，这一轮就停下，所有 PR 都过 5 分钟再查。
- **隔了一会儿才处理成的**，以后来的为准：评论 `/merge` 之后才发出的合并卡不算他同意了，要重新评论或在卡上点；
  发布成功的通知到了之后、处理成之前，同一个环境又记过别的版本的发布，就不再说线上跑着的是它。
- **叫不起来**（代表人或员工停用了等）：任务的经过里写明原因，隔 1、5、15 分钟各再叫一次。都不行就先留着：
  经过里再记一条，私聊告诉技术负责人（没有就代表人、发起人），等这件事下次因为别的原因开工时一起交给它。
  攒得太多时省略最早的，最新的都在。

一件任务、一条事件出错只影响它自己。

## 在 GitHub 上配置

在仓库或组织的 Settings → Webhooks 加一个（也可以用 GitHub App 的 webhook）：

- **Payload URL**：`<PUBLIC_BASE_URL>/api/github/webhook`。这个地址要能从 GitHub 访问；管理台前面有 IP 白名单的，要为这个路径放行 GitHub 的 hook 地址段（见 GitHub 的 `/meta` 接口里的 `hooks`）。
- **Content type**：`application/json`（`application/x-www-form-urlencoded` 也认）。
- **Secret**：与 `GITHUB_WEBHOOK_SECRET` 相同。
- **事件**：选 *Let me select individual events*，勾上：
  - Pull requests
  - Pull request reviews
  - Issue comments
  - Pushes
  - Workflow runs
  - Check suites（用 GitHub Actions 以外的 CI 时需要；只用 Actions 可以不勾）

签名不对回 401，同一个 `X-GitHub-Delivery` 重投只记一次，不处理的事件回 202。GitHub 页面上的 Recent Deliveries 可以看每次的响应。

## GitHub 用户名对应成员

GitHub 上的批准、`/merge` 评论要认到成员，才算他的确认：

```bash
coreman users set alice --github-login alice-gh
coreman users show alice        # 「GitHub 用户名」一行
coreman users set alice --github-login ""   # 清除
```

只认这件事的技术负责人（任务群公告里的那位）或合并卡问的那个人；提交要和合并卡上的一致，之后有新提交的批准不算。

## 员工怎么用

任务的那一轮里多一个工具 `wait_for_ci(pr_url)`（只在配了 `GITHUB_WEBHOOK_SECRET` 时出现）：推完提交后调用它、结束这一轮。
CI 已经跑完时直接返回结果；还有没结果的子任务时一起等，哪个先有结果先交回。
