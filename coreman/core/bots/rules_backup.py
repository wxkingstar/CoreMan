"""员工规则文档每日备份：AGENTS.md、CLAUDE.md 与 docs/ 下的文本文件提交到一个共用的 GitHub 仓库。

每个员工一个目录 `bots/<bot_key>/`，根目录的 `INDEX.md` 列出标识与名称；一轮只产生一个提交，内容没变
就不提交。仓库令牌只在平台进程里：节点只经已有的工作区只读操作（Git 状态、列目录、读文件）交出内容，
不需要升级节点，节点也碰不到 GitHub。

每个员工还可以在工作目录的 `.coreman/架构现状.md` 写一份「架构现状」（同目录放内容为 `*` 的
`.gitignore`，不进自己仓库的 Git 状态），备份成 `bots/<bot_key>/架构现状.md`；开头一行
「最后核对：YYYY-MM-DD」超过 ARCH_STALE_DAYS 天或缺失时，本轮结果里记为过期。

根目录自己就是带远端的 Git 仓库，或节点拒绝在其中执行 git 的仓库：规则随那个仓库维护，只备份
架构现状这一个文件（员工删掉草稿时保留仓库里上一次的内容）。不备份的员工：停用、未分配运行时、工作目录不在就绪状态的员工。读取失败（节点离线等）的员工保留仓库里上一次的内容，下一轮再试；
已删除员工的目录也原样保留。提交前把常见格式的令牌、私钥与 `password: ...` 一类赋值
替换成 [REDACTED]。

员工所在的节点断了、换到一份旧目录上接着做时，从这里把工作说明和 docs/ 取回来（`stored`，见
workspace_restore.py）。

个人助理一概不读、不提交：规则只属于本人，备份仓库是共用的。
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import re
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import PurePosixPath
from typing import Any

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from coreman.core.db.models import Bot, RelayServer
from coreman.core.logging import get_logger
from coreman.core.relay.agent_client import AgentError, call_agent
from coreman.core.settings_store import SettingsStore

log = get_logger(__name__)

RULE_FILES = ("AGENTS.md", "CLAUDE.md")
ARCH_DIR = ".coreman"
ARCH_DOC = "架构现状.md"
ARCH_DRAFT = f"{ARCH_DIR}/{ARCH_DOC}"
ARCH_STALE_DAYS = 14
_CHECKED = re.compile(r"最后核对[:：]\s*(\d{4}-\d{2}-\d{2})")
DOCS_DIR = "docs"
TEXT_SUFFIXES = frozenset(
    {".md", ".markdown", ".mdx", ".txt", ".rst", ".yaml", ".yml", ".json", ".toml"}
)
MAX_FILE_BYTES = 512 * 1024
MAX_BOT_BYTES = 8 * 1024 * 1024
MAX_BOT_FILES = 500
# 调度员的 `docs/` 是每晚都在长的知识库，按普通员工的上限会读不全。
DISPATCHER_BYTES = 32 * 1024 * 1024
DISPATCHER_FILES = 2000
MAX_DEPTH = 8
BOT_TIMEOUT_SECONDS = 300
INTERVAL = timedelta(hours=24)
# 整轮失败（GitHub 不可达、令牌失效）时隔一小时再试，不等一整天。
RETRY = timedelta(hours=1)
STATE_KEY = "rules_backup.last_run"
ROOT = "bots"
INDEX = "INDEX.md"
REDACTED = "[REDACTED]"
REPO_RE = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
# 读回一位员工的备份时，同时向 GitHub 取这么多个文件。
READ_PARALLEL = 8

# 不用 `\b` 判断前后边界：它把汉字也算作单词字符，令牌紧挨着中文时会匹配不上。
SECRET_TOKENS = re.compile(
    r"(?<![A-Za-z0-9_])(?:"
    r"gh[pousr]_[A-Za-z0-9]{30,}"
    r"|github_pat_[A-Za-z0-9_]{40,}"
    r"|glpat-[A-Za-z0-9_-]{20,}"
    r"|sk-[A-Za-z0-9_-]{20,}"
    r"|AKIA[0-9A-Z]{16}(?![A-Za-z0-9_])"
    r"|LTAI[A-Za-z0-9]{12,}"
    r"|xox[abprs]-[A-Za-z0-9-]{10,})"
    r"|-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"
)
SECRET_ASSIGNMENTS = re.compile(
    r"(?i)((?<![A-Za-z0-9_])"
    r"(?:password|passwd|pwd|secret|token|api[_-]?key|access[_-]?key)[\w-]*"
    r"[\"']?\s*[:=]\s*[\"']?)([A-Za-z0-9_\-./+=]{12,})"
)


class BackupError(Exception):
    """str() 是可以写进日志和状态的固定文案，不带令牌与文件内容。"""


def redact(text: str) -> tuple[str, int]:
    """把疑似密钥替换成 [REDACTED]，返回替换后的文本与替换处数。"""
    text, tokens = SECRET_TOKENS.subn(REDACTED, text)
    text, assignments = SECRET_ASSIGNMENTS.subn(lambda m: m.group(1) + REDACTED, text)
    return text, tokens + assignments


def checked_on(text: str) -> date | None:
    """架构现状里「最后核对：YYYY-MM-DD」的日期；没有或写错返回 None。"""
    match = _CHECKED.search(text)
    if match is None:
        return None
    try:
        return date.fromisoformat(match.group(1))
    except ValueError:
        return None


def arch_status(text: str, today: date) -> dict[str, Any]:
    checked = checked_on(text)
    stale = checked is None or (today - checked).days > ARCH_STALE_DAYS
    return {"checked": checked.isoformat() if checked else None, "stale": stale}


def blob_sha(text: str) -> str:
    """与 Git 一致的 blob 哈希：和仓库里的现有文件比对，内容没变就不进提交。"""
    data = text.encode()
    return hashlib.sha1(b"blob %d\0" % len(data) + data, usedforsecurity=False).hexdigest()


@dataclass
class Collected:
    files: dict[str, str] = field(default_factory=dict)
    # 有但这次没读到内容的文件（超过上限、没读完整、不是 UTF-8 文本），以及没列全的目录（以 `/`
    # 结尾）。路径写法与 `files` 的键一致：仓库里已有的这些内容要保留，不能当成员工删了。
    skipped: list[str] = field(default_factory=list)
    redacted: int = 0
    # 根目录自己是仓库：除架构现状外不读，规则随那个仓库维护
    own_repo: bool = False


async def collect(
    relay: RelayServer, bot: Bot, *, own_repo: bool = False, redact_secrets: bool = True
) -> Collected:
    """从员工所在节点读出规则文档与架构现状（键为 ARCH_DOC）。

    根目录自己是带远端的 Git 仓库时只读架构现状，结果的 `own_repo` 为真。知识库（core/kb）
    也用它读：`own_repo` 为真时自带仓库的员工照读全部，`redact_secrets` 为假时原样返回
    （编译后检查要按原文定位）。
    """
    base = {"working_dir": bot.working_dir, "bot_id": str(bot.id)}

    async def call(operation: str, **payload: Any) -> dict[str, Any]:
        return await call_agent(relay, None, operation, {**payload, **base})

    if (await call_agent(relay, None, "ping")).get("workspace_protocol") != 1:
        raise BackupError("运行时版本过旧，不支持读取工作目录")
    try:
        status = await call("workspace-git-status")
        is_repo = bool(status.get("initialized") and status.get("remote"))
    except AgentError as exc:
        # 节点只在根目录确有 .git 时才执行 git；拒绝执行（仓库配置了凭证助手、url 改写等）
        # 或执行失败，说明它自己是个仓库，规则随那个仓库维护。
        if not (exc.detail and "Git" in exc.detail):
            raise
        is_repo = True
    out, total = Collected(own_repo=is_repo and not own_repo), 0
    dispatcher = bot.group_role == "dispatcher"
    max_bytes = DISPATCHER_BYTES if dispatcher else MAX_BOT_BYTES
    max_files = DISPATCHER_FILES if dispatcher else MAX_BOT_FILES

    async def read(path: str, size: int, key: str | None = None) -> None:
        nonlocal total
        key = key or path
        if size > MAX_FILE_BYTES or total + size > max_bytes or len(out.files) >= max_files:
            out.skipped.append(key)
            return
        data = await call("workspace-read", path=path, offset=0, length=max(size, 1))
        content = data.get("content")
        if not isinstance(content, str) or not data.get("eof"):
            out.skipped.append(key)
            return
        text, hits = redact(content) if redact_secrets else (content, 0)
        out.files[key], out.redacted, total = text, out.redacted + hits, total + size

    root = await call("workspace-list", path="")
    entries = root.get("entries", [])
    if root.get("truncated"):
        # 根目录没列全：没列到的规则文件和目录可能还在。
        listed = {e.get("name") for e in entries}
        unseen = {
            **{name: name for name in RULE_FILES},
            ARCH_DIR: ARCH_DOC,
            DOCS_DIR: f"{DOCS_DIR}/",
        }
        out.skipped += [key for name, key in unseen.items() if name not in listed]
    if any(e.get("name") == ARCH_DIR and e.get("type") == "directory" for e in entries):
        drafts = await call("workspace-list", path=ARCH_DIR)
        found = [e for e in drafts.get("entries", []) if e.get("name") == ARCH_DOC]
        for entry in found:
            if entry.get("type") == "file":
                await read(ARCH_DRAFT, int(entry.get("size") or 0), ARCH_DOC)
        if drafts.get("truncated") and not found:
            out.skipped.append(ARCH_DOC)
    if out.own_repo:
        return out
    # AGENTS.md 与 CLAUDE.md 是一份正本加一个链接：链接不备份，只备份正本（两份都是文件就都备份）。
    for entry in entries:
        if entry.get("name") in RULE_FILES and entry.get("type") == "file":
            await read(entry["path"], int(entry.get("size") or 0))
    if not any(e.get("name") == DOCS_DIR and e.get("type") == "directory" for e in entries):
        return out
    queue = [(DOCS_DIR, 1)]
    while queue:
        directory, depth = queue.pop(0)
        listing = await call("workspace-list", path=directory)
        if listing.get("truncated"):
            out.skipped.append(f"{directory}/")
        for entry in listing.get("entries", []):
            path, kind = entry.get("path", ""), entry.get("type")
            if kind == "directory":
                if depth < MAX_DEPTH:
                    queue.append((path, depth + 1))
                else:
                    out.skipped.append(f"{path}/")
            elif kind == "file":
                if PurePosixPath(path).suffix.lower() in TEXT_SUFFIXES:
                    await read(path, int(entry.get("size") or 0))
                else:
                    out.skipped.append(path)
    return out


class GitHub:
    """经 Git Data API 在默认分支上追加一个提交；不克隆仓库，只列一次目录树。"""

    def __init__(self, repo: str, token: str, http: httpx.AsyncClient) -> None:
        self.repo, self.token, self.http = repo, token, http

    async def request(self, method: str, path: str, **kwargs: Any) -> Any:
        try:
            response = await self.http.request(
                method,
                f"https://api.github.com/repos/{self.repo}{path}",
                headers={
                    "Authorization": f"Bearer {self.token}",
                    "Accept": "application/vnd.github+json",
                    "X-GitHub-Api-Version": "2022-11-28",
                },
                timeout=60,
                **kwargs,
            )
        except httpx.HTTPError as exc:
            raise BackupError(f"连接 GitHub 失败（{type(exc).__name__}）") from exc
        if response.status_code == 409 and path.startswith("/git/ref/"):
            raise BackupError("备份仓库还没有任何提交，请先在仓库里创建一个初始提交")
        if response.status_code in (401, 403, 404):
            raise BackupError(
                f"GitHub 拒绝访问（HTTP {response.status_code}），"
                "请检查仓库名与令牌的 Contents 写权限"
            )
        if response.status_code >= 400:
            raise BackupError(f"GitHub 请求失败（HTTP {response.status_code}）")
        return response.json()

    async def head(self) -> tuple[str, str, str]:
        """默认分支名、它的最新提交与目录树。"""
        branch = (await self.request("GET", ""))["default_branch"]
        commit = (await self.request("GET", f"/git/ref/heads/{branch}"))["object"]["sha"]
        tree = (await self.request("GET", f"/git/commits/{commit}"))["tree"]["sha"]
        return branch, commit, tree

    async def blobs(self, tree: str) -> dict[str, str]:
        data = await self.request("GET", f"/git/trees/{tree}", params={"recursive": "1"})
        if data.get("truncated"):
            raise BackupError("备份仓库文件过多，GitHub 无法列出完整目录树")
        return {e["path"]: e["sha"] for e in data.get("tree", []) if e.get("type") == "blob"}

    async def commit(
        self, branch: str, parent: str, base_tree: str, entries: list[dict[str, Any]], message: str
    ) -> str:
        tree = await self.request(
            "POST", "/git/trees", json={"base_tree": base_tree, "tree": entries}
        )
        commit = await self.request(
            "POST",
            "/git/commits",
            json={"message": message, "tree": tree["sha"], "parents": [parent]},
        )
        # 不强推：别人同时往这个分支推过，这一轮就失败，一小时后基于新提交重来。
        await self.request(
            "PATCH", f"/git/refs/heads/{branch}", json={"sha": commit["sha"], "force": False}
        )
        return str(commit["sha"])


def upsert(path: str, text: str) -> dict[str, Any]:
    return {"path": path, "mode": "100644", "type": "blob", "content": text}


def plan(
    existing: dict[str, str],
    desired: dict[str, dict[str, str]],
    skipped: dict[str, list[str]] | None = None,
) -> list[dict[str, Any]]:
    """只改 desired 里各员工目录下的文件：新增、修改，以及员工那边已经删掉的文件。

    `skipped` 是各员工这次没读到的文件与没列全的目录（见 Collected）：保留仓库里上一次的内容。
    """
    entries: list[dict[str, Any]] = []
    for key, files in sorted(desired.items()):
        prefix = f"{ROOT}/{key}/"
        wanted = {prefix + path: text for path, text in files.items()}
        unread = [prefix + path for path in (skipped or {}).get(key, [])]
        unlisted = tuple(path for path in unread if path.endswith("/"))
        for path, text in sorted(wanted.items()):
            if existing.get(path) != blob_sha(text):
                entries.append(upsert(path, text))
        for path in sorted(existing):
            if not path.startswith(prefix) or path in wanted:
                continue
            if path not in unread and not path.startswith(unlisted):
                entries.append({"path": path, "mode": "100644", "type": "blob", "sha": None})
    return entries


def _knowledge(existing: dict[str, str], files: dict[str, str]) -> list[dict[str, Any]]:
    """知识库目录和库里对齐：没了的页也从备份里删掉。"""
    entries = [
        upsert(path, text) for path, text in files.items() if existing.get(path) != blob_sha(text)
    ]
    entries += [
        {"path": path, "mode": "100644", "type": "blob", "sha": None}
        for path in sorted(existing)
        if path.startswith("knowledge/") and path not in files
    ]
    return entries


def index(keys: set[str], names: dict[str, str]) -> str:
    rows = [
        f"| `{key}` | {names.get(key, '（已删除）').replace('|', '/')} |" for key in sorted(keys)
    ]
    return "\n".join(
        [
            "# AI 员工规则文档备份",
            "",
            "CoreMan 每天自动提交，请勿手动修改。每个员工一个目录：`bots/<标识>/`。",
            "",
            "| 标识 | 名称 |",
            "| --- | --- |",
            *rows,
            "",
        ]
    )


@dataclass(frozen=True)
class Stored:
    """备份仓库里一位员工的规则文档（不含架构现状）：路径（相对工作目录）→ 文本，以及其中在问的
    那个时间之后改过、新加的。"""

    files: dict[str, str]
    changed: frozenset[str] = frozenset()


async def stored(
    repo: str,
    token: str,
    bot_key: str,
    since: datetime | None = None,
    *,
    http: httpx.AsyncClient | None = None,
) -> Stored:
    """读回这位员工最近一次备份的工作说明与 docs/（不含架构现状）；没有备份时 `files` 为空。
    给了 `since` 就与那时的备份比，看哪些后来变过。"""
    client = http or httpx.AsyncClient()
    try:
        github = GitHub(repo, token, client)
        prefix = f"{ROOT}/{bot_key}/"

        async def listed(tree: str) -> dict[str, str]:
            return {
                path.removeprefix(prefix): sha
                for path, sha in (await github.blobs(tree)).items()
                if path.startswith(prefix) and path != prefix + ARCH_DOC
            }

        _, _, tree = await github.head()
        shas = await listed(tree)
        if not shas:
            return Stored({})
        slots = asyncio.Semaphore(READ_PARALLEL)

        async def read(path: str, sha: str) -> tuple[str, str]:
            async with slots:
                blob = await github.request("GET", f"/git/blobs/{sha}")
            return path, base64.b64decode(blob["content"]).decode()

        files = dict(await asyncio.gather(*(read(*item) for item in sorted(shas.items()))))
        if since is None:
            return Stored(files)
        until = f"{since.astimezone(UTC):%Y-%m-%dT%H:%M:%SZ}"
        then = await github.request("GET", "/commits", params={"until": until, "per_page": 1})
        # 那时还没有备份过：都是后来的。
        before = await listed(then[0]["commit"]["tree"]["sha"]) if then else {}
        return Stored(files, frozenset(p for p, sha in shas.items() if before.get(p) != sha))
    finally:
        if http is None:
            await client.aclose()


async def run(
    factory: async_sessionmaker[AsyncSession],
    repo: str,
    token: str,
    now: datetime,
    *,
    apply: bool = True,
    http: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    """备份一轮，返回可以写进状态与日志的摘要（不含文件内容）。apply=False 只读不提交。"""
    if not REPO_RE.fullmatch(repo):
        raise BackupError("RULES_BACKUP_REPO 必须是 owner/name 格式")
    async with factory() as session:
        rows = (
            await session.execute(
                select(Bot, RelayServer)
                .outerjoin(RelayServer, RelayServer.id == Bot.relay_server_id)
                # 备份仓库是共用的：个人助理的规则一概不读、不提交，名字也不进索引。
                .where(Bot.kind == "standard")
                .order_by(Bot.bot_key)
            )
        ).all()
        session.expunge_all()
        from coreman.core.kb import export

        # 正本在平台时，知识库也每天备一份；还在工作目录里的，跟着承接员工的 docs/ 备份。
        knowledge = await export.files(session)
    names = {bot.bot_key: bot.name for bot, _ in rows}
    bots: dict[str, dict[str, Any]] = {}
    desired: dict[str, dict[str, str]] = {}
    skipped: dict[str, list[str]] = {}
    # 自带仓库的员工只备份架构现状：bot_key → 文本
    arch_only: dict[str, str] = {}
    inactive = 0
    for bot, relay in rows:
        if not (
            bot.enabled
            and bot.working_dir
            and bot.workspace_state == "ready"
            and relay is not None
            and relay.is_active
            and relay.runtime_node_id is not None
        ):
            inactive += 1
            continue
        try:
            async with asyncio.timeout(BOT_TIMEOUT_SECONDS):
                collected = await collect(relay, bot)
        except (AgentError, BackupError, TimeoutError) as exc:
            reason = str(exc) or "读取超时"
            if isinstance(exc, AgentError) and exc.detail:
                reason = f"{reason}：{exc.detail}"
            bots[bot.bot_key] = {"status": "failed", "reason": reason}
            log.warning("rules_backup_bot_failed", bot_key=bot.bot_key, reason=reason)
            continue
        arch = collected.files.get(ARCH_DOC)
        if collected.own_repo:
            bots[bot.bot_key] = {"status": "own_repo"}
            if arch is not None:
                arch_only[bot.bot_key] = arch
        else:
            desired[bot.bot_key] = collected.files
            skipped[bot.bot_key] = collected.skipped
            bots[bot.bot_key] = {
                "status": "unchanged",
                "files": len(collected.files),
                "skipped": collected.skipped[:20],
                "redacted": collected.redacted,
            }
        if arch is not None:
            bots[bot.bot_key]["arch_doc"] = arch_status(arch, now.date())
    own_http = http is None
    client = http or httpx.AsyncClient()
    try:
        github = GitHub(repo, token, client)
        branch, parent, base_tree = await github.head()
        existing = await github.blobs(base_tree)
        entries = plan(existing, desired, skipped)
        for key, text in sorted(arch_only.items()):
            path = f"{ROOT}/{key}/{ARCH_DOC}"
            if existing.get(path) != blob_sha(text):
                entries.append(upsert(path, text))
        if knowledge is not None:
            entries += _knowledge(existing, knowledge)
        final = set(existing)
        for entry in entries:
            if "content" in entry:
                final.add(entry["path"])
            else:
                final.discard(entry["path"])
        keys = {p.split("/")[1] for p in final if p.startswith(f"{ROOT}/") and p.count("/") > 1}
        text = index(keys, names)
        if existing.get(INDEX) != blob_sha(text):
            entries.append(upsert(INDEX, text))
        for entry in entries:
            parts = entry["path"].split("/")
            if parts[0] == ROOT and parts[1] in bots:
                bots[parts[1]]["status"] = "updated"
                bots[parts[1]]["changed"] = bots[parts[1]].get("changed", 0) + 1
        commit = None
        if entries and apply:
            updated = sum(1 for b in bots.values() if b["status"] == "updated")
            message = f"备份 {updated} 个 AI 员工的规则文档（{now.date().isoformat()}）"
            commit = await github.commit(branch, parent, base_tree, entries, message)
    finally:
        if own_http:
            await client.aclose()
    return {
        "at": now.isoformat(),
        "repo": repo,
        "commit": commit,
        "changed_files": len(entries),
        "inactive": inactive,
        "bots": bots,
    }


async def run_due(
    factory: async_sessionmaker[AsyncSession],
    store: SettingsStore,
    repo: str,
    token: str,
    now: datetime,
) -> dict[str, Any] | None:
    """距上一轮满一天（上一轮整体失败则满一小时）就备份一轮并记下结果；没到期返回 None。"""
    last = await store.get(STATE_KEY) or {}
    if last.get("at"):
        wait = RETRY if last.get("error") else INTERVAL
        if now - datetime.fromisoformat(last["at"]) < wait:
            return None
    try:
        report = await run(factory, repo, token, now)
    except BackupError as exc:
        report = {"at": now.isoformat(), "repo": repo, "error": str(exc)}
    await store.set(STATE_KEY, report)
    return report
