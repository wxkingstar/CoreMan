<p align="center"><img src="docs/brand/social-preview/v2/social-preview.en.png" width="760" alt="CoreMan: Multi-Agent and Human-AI Collaboration Foundation"></p>

<p align="center">
  <a href="https://github.com/wxkingstar/CoreMan/actions/workflows/ci.yml"><img src="https://github.com/wxkingstar/CoreMan/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <a href="https://github.com/wxkingstar/CoreMan/releases"><img src="https://img.shields.io/github/v/release/wxkingstar/CoreMan" alt="Release"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-16756B" alt="MIT License"></a>
  <a href="https://nipunaranasinghe.github.io/awesome-ai-agents/#emerging?q=CoreMan"><img src="https://img.shields.io/badge/Emerging_in-Awesome_AI_Agents-0969da" alt="Emerging in Awesome AI Agents"></a>
</p>

<p align="center"><a href="README.md">中文</a> · English</p>

# CoreMan

**A self-hosted foundation for team multi-agent and human–AI collaboration.**

Bring Claude Code, Codex, OpenCode and Antigravity into your team's Feishu (Lark) and WeCom as a coordinated team of specialized AI employees. They run on your own machines and work with colleagues—and with each other—through a shared task platform, a dispatcher, an org-wide knowledge base, speaker-scoped business system proxies and release gates, closing the loop across engineering, operations, analytics and SRE.

**Watch CoreMan in action · Mandarin audio**

| [![Platform overview](web/public/films/platform.jpg)](https://cdn.jsdelivr.net/gh/wxkingstar/CoreMan@8f03a1d58514abd96e120897400879207054dae3/web/public/films/platform.mp4) | [![A checkout bug, from report to release](web/public/films/checkout.jpg)](https://cdn.jsdelivr.net/gh/wxkingstar/CoreMan@8f03a1d58514abd96e120897400879207054dae3/web/public/films/checkout.mp4) |
| :---: | :---: |
| [▶ Platform overview](https://cdn.jsdelivr.net/gh/wxkingstar/CoreMan@8f03a1d58514abd96e120897400879207054dae3/web/public/films/platform.mp4) | [▶ A checkout bug, from report to release](https://cdn.jsdelivr.net/gh/wxkingstar/CoreMan@8f03a1d58514abd96e120897400879207054dae3/web/public/films/checkout.mp4) |
| 02:08 · [Download MP4](web/public/films/platform.mp4?raw=true) | 01:04 · [Download MP4](web/public/films/checkout.mp4?raw=true) |

- **Multi-agent collaboration, not just a single chat bot**: create specialized AI employees by domain, let a dispatcher route requests, split subtasks and coordinate multi-employee goals, pair different models for cross-model code review, and compile a team knowledge base every day from chats, tasks and rule documents.
- **Controlled human–AI boundaries**: calls to Feishu and internal business systems always authenticate **as the person who asked**; writes prompt with confirmation cards, batch writes run a trial before background execution, high-risk actions require approval, and code merges or releases wait for designated repository gate approvers.
- **Multi-model, multi-machine self-hosted execution**: avoid single-vendor lock-in by orchestrating Claude Code, Codex, OpenCode and Antigravity together on your own machines under isolated OS users; working files stay inside your network, and exhausted quota automatically fails over across seats, machines and backends.
- **QR-code onboarding, built for team governance**: scan with Feishu or WeCom to create bots over platform long connections with no public callback URL; teams and roles, skill approval, a unified task ledger, scheduled tasks, conversation logs, usage statistics and audit logs come out of the box.

> [!NOTE]
> - CoreMan does not provide model quota. Install and sign in to Claude Code, Codex or another supported CLI yourself, with your own subscription or API account.
> - **Platform coverage**: Feishu supports the full feature set (rich cards, group listening and dispatch, task progress cards, personal assistant, app permission publishing and more). WeCom currently supports basic chat, QR bot creation and personal authorization.

## What it does

- **Shares the work in group chats and watches alert channels**: "@Ops Helper check yesterday's anomalous orders". Replies stream in as rich Feishu cards with a collapsible thinking panel, and images, files, voice messages and quoted messages work. Long tasks show progress and status on the card and remind you when they finish. Register an alert bot as an alert source, and production alerts posted in a group automatically trigger investigation and deduplication.
- **Coordinates work through a shared task platform and API**: people and AI employees assign, hand over and review tasks in one place; AI employees split complex work into subtasks for other employees or colleagues and bring the results back, or escalate to a named colleague when unsure. External business systems can also dispatch and close tasks through the API.
- **Listens in groups, dispatches work and builds a team knowledge base**: new Feishu bots listen silently by default to record group context. Appoint a dispatcher and it records requests as tasks, routes them to the right AI employee, follows them through and coordinates cross-domain work. Every night the dispatcher knowledge base compiles a living team wiki from group chats, tasks, rule documents and system catalogs.
- **Calls business systems and runs safe batch writes**: administrators register internal systems from OpenAPI specs (with separate production and test environments), and AI employees call them through the platform proxy as the person who asked. Writes prompt with a confirmation card; batch writes run a trial first, then execute item by item in the background with an archive; high-risk actions require approval.
- **Writes code, runs cross-model reviews and gates releases**: when the working directory is a Git repository, dev mode edits code in per-session worktrees, opens PRs and spins up dev previews. You can assign separate AI employees on different models to review PRs and run end-to-end tests. With GitHub webhooks connected, CI and merge events wake waiting tasks automatically, and repository release gates require sign-off from designated approvers before merging or deploying.
- **Works on a schedule**: members can say "every weekday at 9, summarize key metric changes" in a private chat and confirm the card to create a personal scheduled task, with optional precheck scripts that skip waking the AI when nothing changed to save quota. Administrators can also schedule team tasks delivered to group chats, private chats or email.
- **Handles your own work**: tap the authorization card it sends when Feishu is needed, or send "连接企业微信" (Connect WeCom) in a private chat, to grant tiered access to your messages, calendar, mail, tasks, documents, Bitable and approvals; writes with consequences wait for your confirmation on a card.
- **Acts as your personal assistant (optional)**: provisioned per member on demand, it watches your Feishu messages, tracks follow-ups, curates a personal knowledge base (compatible with Obsidian notes) and sends digests respecting do-not-disturb hours; outgoing writes ask for card confirmation when you are around and approval when you are away.

**Typical team setup**: create dedicated AI employees by business domain or system (such as engineering, operations, BI and SRE), add one dispatcher to route group requests and maintain the team knowledge base, pair them with 1–2 code reviewers on different models, and back them with multiple runtime machines across CLI providers so quota and failover are handled automatically.

## How it works

```mermaid
flowchart LR
    Chat["Feishu / WeCom<br/>group and private chats"] <-->|platform long connection| CM["CoreMan<br/>console, scheduling, permissions"]
    CM <-->|runtime connects out| RT["Runtime<br/>your server or laptop"]
    RT --> CLI["Claude Code / Codex / OpenCode / Antigravity<br/>runs in the AI employee's working directory"]
```

- **CoreMan** is the management service, deployed with Docker Compose. It handles chat messages, queuing, permissions and storage.
- **Runtime** is a daemon installed in a Linux or macOS user environment. It connects out to CoreMan, so its machine needs no inbound ports. One runtime serves every CLI that user has signed in to, and each CLI can hold several account seats.
- **An AI employee** combines a Feishu or WeCom bot, a runtime, a model, a working directory, a prompt and skills.

See the [architecture overview](docs/architecture.md) for how the services fit together and the [glossary](docs/glossary.md) for the English term of each concept. Most other documentation is in Chinese.

## Quick start

You can run everything below on a single computer. There are two paths: the quickstart gets you running in a few minutes; use the production deployment for long-term use.

### Quickstart (try this first)

**You need:** a computer with Docker (with Compose v2), and at least one of Claude Code or Codex installed and signed in on that same computer.

**Before you start, check:**

- **System and Python**: this computer must run macOS or Linux (the runtime does not support Windows) and have Python 3.10 or later; Debian and Ubuntu also need `python3-venv`. Otherwise the install command in step 2 of the guide, connecting a runtime, exits with an error.
- **Git**: installing skills from Git repositories, cloning a repository and dev mode all use it, and they fail without it.
- **Linux**: the runtime is installed as a user-level systemd service. Run `loginctl enable-linger` first, or it stops when you log out; without user-level systemd it runs as a background process that does not start at boot. See the [runtime installation guide](runtime_daemon/README.md#系统要求) (in Chinese) for the full requirements.
- **Account for scanning**: the Feishu account must belong to an organization (you can create one in Feishu for free) and must not be on an international Lark tenant, or no AI employee is created after the scan in step 3. You can scan with WeCom instead. See [Feishu setup](docs/feishu.md#扫码创建与管理飞书应用) (in Chinese).
- **If `--wait` reports an error**: a failing `docker compose up -d --wait` does not always mean startup failed. Some Compose versions report an error because the one-off services `init`, `migrate` and `storage-init` exit once they finish. Run `docker compose up -d` instead, check with `docker compose ps` that the other services are running, then continue with `setup-info`. See [operations](docs/operations.md#快速体验版) (in Chinese).

```bash
mkdir coreman && cd coreman
curl -fsSLO https://github.com/wxkingstar/CoreMan/releases/latest/download/compose.yaml
docker compose up -d --wait
docker compose run --rm setup-info
```

Open the printed address, sign in, and follow the guide through four steps: confirm the address, connect a runtime on this computer, scan to create your first AI employee, and send the first message in chat.

- If port 8080 is taken, or you reach it at another address, create a `.env` file next to `compose.yaml` containing `COREMAN_PORT=9000` (any free port; add `COREMAN_PUBLIC_URL=...` if needed), then run the commands above. Compose reads that file automatically, so `setup-info` later prints the same address.
- The quickstart is for evaluation only and cannot be migrated to a production deployment. To discard it, run `docker compose down -v`, which deletes all its data.
- See [operations](docs/operations.md#快速体验版) (in Chinese) for details and upgrades.

### Production deployment

**You need:**

- A computer or server with Git, Python 3 and Docker (with Compose v2) to run CoreMan.
- A Linux or macOS user environment with at least one of Claude Code, Codex, OpenCode or Antigravity installed and signed in, to run the runtime. For a trial, this can be the same computer.
- A Feishu or WeCom account to scan the QR code that creates the bot.

#### 1. Start CoreMan

```bash
git clone https://github.com/wxkingstar/CoreMan.git
cd CoreMan
cp .env.example .env
./deploy/coreman build
./deploy/coreman up
```

The first build downloads container images plus Python, Node.js and Go dependencies, so it takes a while depending on your network. `up` generates the encryption keys, the database password and the administrator password and writes them back to `.env`. Keep a backup of that file.

Open <http://localhost/> and sign in as `admin`. To see the password:

```bash
./deploy/coreman setup-info
```

If port 80 is taken, set `CADDY_HTTP_PORT=8080`, `CADDY_HTTPS_PORT=8443` and `PUBLIC_BASE_URL=http://localhost:8080` in `.env`, then run `./deploy/coreman up` again.

#### 2. Connect a runtime

Under "Runtime management", click "Install runtime", enter a project root directory (AI employees' working directories are created under it) and generate the install command. Run it in the user environment where those CLIs are signed in. Once it finishes, the machine appears in the list with the sign-in status and quota of each CLI.

<p align="center"><img src="docs/images/readme/en/install-runtime.png" width="620" alt="Install runtime: run one curl command on the target machine"></p>

Linux needs user-level systemd, and Debian or Ubuntu also need `python3-venv`. See the [runtime installation guide](runtime_daemon/README.md) for the full requirements.

#### 3. Create an AI employee

Under "AI employees", click "Create AI employee", enter an identifier and a name, pick the runtime you just connected and click "Scan to create Feishu bot". Confirm in Feishu and the Feishu bot and the AI employee are created together. Scan-to-create does not support international Lark tenants yet.

<p align="center"><img src="docs/images/readme/en/create-employee.png" width="820" alt="Create an AI employee: fill in three fields, then scan with Feishu"></p>

For WeCom, switch the platform to WeCom and click "Scan to create WeCom bot". WeCom creates such bots for personal use only, so switch the bot to multi-user in the WeCom desktop client before colleagues can message it. To use an existing bot, enter its credentials under "More settings". Platform-side preparation and limits are described in [Feishu setup](docs/feishu.md) and [WeCom setup](docs/wecom.md).

#### 4. Chat with it

Find the bot in Feishu or WeCom and message it, or add it to a group and mention it. Every turn shows up under "Conversation logs", and "Platform status" shows connections and task queues. If you get no reply, check those two pages first, then the setup guides above.

## The console

All AI employees live in one list that you can filter by platform, runtime, model and team:

![AI employees](docs/images/readme/en/console-bots.png)

Runtime management shows, for each machine, whether every CLI is signed in and online and how much quota is left:

![Runtime management](docs/images/readme/en/console-runtimes.png)

The console is available in Chinese, Japanese and English. Everything the console does is also available from the `coreman` command line, either on the server or from your own computer after `coreman login`, acting as yourself on a remote CoreMan.

## Features

- **Chat**: long-connection messaging for Feishu and WeCom; streaming rich Feishu cards (buttons, forms, people, images, collapsible panels) with a thinking panel; images, files, voice transcription, forwarded message bundles and quoted messages; separate sessions for group topics; queueing a new message while the previous one runs, with a choice to wait or stop; progress cards and completion reminders for long tasks; suggested follow-up questions; Feishu slash commands (`/new`, `/stop` and more).
- **Group listening and dispatch**: speak up without a mention when it is called for (new Feishu bots default to shadow listening, recording without speaking), with one bot picked when several in a group want to answer; registered alert sources automatically trigger investigation and deduplication on group alerts; a dispatcher records requests as tasks, hands them over and follows up as needed, and can lead multi-employee goals itself; a dispatcher knowledge base compiles team responsibilities and conventions every day from rule documents, tasks, group conversations and system catalogs.
- **Task platform and scheduled tasks**: assign, hand over and accept work between people and AI employees; AI employees can split subtasks for other employees or colleagues and get the results back; due-date reminders and a single ledger, with human escalation folded in; GitHub webhooks and external approval callbacks wake waiting tasks when CI finishes, PRs merge or approvals resolve; supports self-service personal scheduled tasks and precheck scripts (skipping AI runs when nothing changed).
- **AI employees**: scan-to-create bots, prompts, models, reasoning effort, verbosity, working directories, collaborators, usage allowlists and team ownership; rule documents in `AGENTS.md` and `docs/` with a daily Git backup; Feishu app permissions, menus, availability and releases from the console.
- **Runtimes**: four backends (Claude Code, Codex, OpenCode, Antigravity); anyone can register a private or public runtime; multiple account seats with console sign-in and whole-node switching; quota collected and shown per account; automatic switching when quota runs out (another seat, then another machine, then another backend), with the working directory, memory and sessions following; direct LAN transfer between nodes in the same network zone; runtime nodes clean up idle dependency caches, temporary checkouts and expired task directories every 30 minutes.
- **Personal authorization and personal assistant**: members grant AI employees tiered access to their own Feishu and WeCom data, prompted in the flow and resumed automatically; the personal assistant is a dedicated per-member app with message watching, follow-ups, subtasks, capability gaps and a personal knowledge base, encrypted with the member's own key.
- **Business systems**: operation catalog (OpenAPI spec) with layered browsing and search; short-lived tokens issued per speaker, or delivery as MCP; proxied calls with write confirmation cards, approval for high-risk operations, and batch writes with trial runs and a progress page; separate production and test environments; business systems can start tasks on behalf of an employee through the API.
- **Skills and development**: skills synced from Git plugin marketplaces with installation approval, global skills, MCP skills with OAuth, environment presets and memory sync; dev mode with per-session worktrees and PRs, and hot-reloading dev environment previews; per-repository release gates designating merge and deployment approvers; member credentials collected through secure forms, optionally one-time.
- **External interfaces**: member API tokens to drive AI employees (in a private chat or a bound group), OAuth for members' local tools to reach the catalog MCP, and a `/docs` site that serves both web pages and an `llms.txt` for AI.
- **Teams and governance**: teams, roles, a default team for new members, scheduled directory sync and QR sign-in, encrypted credentials, usage and cost statistics (with built-in official model prices), AI employee health reports, audit logs, announcements and a release notes page.
- **Self-hosted operations**: Docker Compose deployment, database migrations, drain-based gateway upgrades and rollback, optional S3-compatible object storage, Prometheus metrics and alerts, and a command line that covers every console page.

## Running in production

- **Domain and HTTPS**: set `CADDY_SITE_ADDRESS` in `.env` to your domain (for example `coreman.example.com`) and `PUBLIC_BASE_URL` to the matching `https://` address; Caddy obtains the certificate. Browsers and every runtime must be able to reach that address.
- **Platform sign-in and directory**: create teams under "Teams and users" and configure directory sync and sign-in under "Platform apps". Once platform sign-in works, turn off bootstrap administrator sign-in under "Settings".
- **Execution boundary**: the AI CLI acts with the permissions of the system user that runs the runtime. Give each runtime a dedicated, least-privilege system user and isolate files and network access as needed; prompt constraints are no substitute for operating-system isolation. See the [security policy](SECURITY.md) for the trust model.
- **Working directory size and machine switching**: when automatic switching or dev mode is enabled, avoid storing large data files or heavy uncommitted changes in working directories so transfers stay within migration limits; runtime nodes run built-in periodic cleanup for idle dependency caches, temporary clones and closed task directories, see [workspace cleanup](docs/features/workspace-cleanup.md) (in Chinese).
- **Upgrades and backups**: build a new version with `./deploy/coreman build` and roll it out with `./deploy/coreman upgrade all <tag>`, see [operations](docs/operations.md) (in Chinese). Back up `.env`, the database and object storage regularly, following [backup and restore](docs/operations.md#备份与恢复) (in Chinese); without `MASTER_KEY`, the credentials encrypted in the database cannot be decrypted.

CoreMan is on the 1.x release line, with daily patch releases (see the Release badge above for the latest version) including images and the quickstart `compose.yaml`; see [GitHub Releases](https://github.com/wxkingstar/CoreMan/releases) for each day and the [CHANGELOG](CHANGELOG.md) for the summary.

## Documentation

Documents are in Chinese unless marked otherwise.

- Concepts and structure: [Glossary](docs/glossary.md) · [Architecture and service topology](docs/architecture.md#service-topology) (English)
- Integrations and features: [Feishu](docs/feishu.md) · [WeCom](docs/wecom.md) · [Skills and approval](docs/skills-management.md) · [Memory](docs/memories.md) · [Scheduled tasks](docs/cron-jobs.md) · [Human escalation](docs/escalations.md) · [Feishu AI employee collaboration](docs/features/feishu-bot-collaboration.md) · [Asking colleagues](docs/features/feishu-human-collaboration.md) · [Personal credentials](docs/features/personal-credentials.md) · [Personal assistant extensions](docs/features/assistant-extensions.md) · [Rule documents and daily backup](docs/features/rules-backup.md) · [Dispatcher knowledge base](docs/features/dispatcher-knowledge-base.md) · [Rich Feishu cards](docs/features/feishu-rich-cards.md) · [Dev mode](docs/features/dev-mode.md) · [GitHub webhook](docs/github-webhook.md) · [Approval callbacks](docs/approval-callback.md) · [Driving AI employees through the API](docs/features/api-tasks.md)
- Runtimes: [Seats](docs/features/runtime-seats.md) · [Automatic switching](docs/features/runtime-auto-switch.md) · [Workspace cleanup](docs/features/workspace-cleanup.md) · [File storage](docs/features/workspace-files.md) · [OpenCode](docs/features/opencode-runtime.md) · [External model providers](docs/features/custom-model-providers.md) · [Antigravity](docs/features/antigravity-runtime.md) · [Runtime observations](docs/runtime-observations.md) (English)
- Operations and integration: [Operations](docs/operations.md) · [Admin commands](docs/admin-cli.md) · [Infrastructure API](docs/infrastructure-api.md) · [Business system catalog](docs/business-system-catalog.md) · [Business system MCP](docs/features/system-mcp.md) · [Business token providers](docs/business-token-providers.md) · [Cloud signing proxy and approval](docs/tower-approval.md) · [Object storage](docs/object-storage.md) · [Statistics and health reports](docs/statistics-and-health.md) · [IM reply deadlines](docs/im-reply-lifecycle.md) · [Docs site](docs/docs-site.md)
- Runtime environments: [Runtime Daemon](runtime_daemon/README.md) · [Linux environment manual](docs/environment-creation/README.md)
- Development: [CONTRIBUTING.md](CONTRIBUTING.md) (English)

## Contributing and security

Issues and pull requests are welcome. When filing an issue, include the version, reproduction steps and redacted logs. When opening a pull request, explain the purpose of the change and how you verified it; local development and checks are described in [CONTRIBUTING.md](CONTRIBUTING.md). Do not upload real `.env` files, platform credentials, install tokens, chat logs, directory data, database backups or screenshots of internal systems.

For leaked credentials or exploitable vulnerabilities, contact the maintainers through the repository's private vulnerability reporting channel (once enabled). Do not disclose sensitive details in public issues. See the [security policy](SECURITY.md) for details.

## License

CoreMan is released under the [MIT License](LICENSE). Third-party code and icons keep their own copyright and licenses, see [third-party notices](THIRD_PARTY_NOTICES.md).
