"""项目员工的「架构现状」文档：员工写草稿，平台每天同步进它负责的仓库。

员工只在工作目录里写 `.coreman/架构现状.md`（同目录放一个内容为 `*` 的 `.gitignore`，草稿不进
员工自己的 Git 状态），不碰 Git。平台每天读草稿，和仓库默认分支上的 `docs/架构现状.md` 比对，
有变化就以 GitHub App 的身份开一个只改这一个文件的 PR 并合并。员工因此不会和自己手上的开发分支
冲突，也不需要合并权限。

护栏全在平台代码里，不靠模型：
- 只同步配置里登记了仓库的员工，员工和仓库一一对应，草稿路径和目标路径都是写死的；
- 合并前再列一遍 PR 的改动文件，不是恰好这一个文件就不合并；按刚提交的那个 SHA 合并；
- 草稿疑似含密钥、超过大小上限、不是 UTF-8 文本时不同步；
- 申请的 App 令牌只覆盖这一个仓库、只要 Contents 与 Pull requests 写权限。

草稿开头要有一行「最后核对：YYYY-MM-DD」，超过 STALE_DAYS 天没更新或没有这一行的记为过期，写进
本轮结果，供管理员和知识库看。
"""

from __future__ import annotations

import asyncio
import re
import time
from datetime import date, datetime, timedelta
from typing import Any
from urllib.parse import quote

import httpx
import jwt
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from coreman.core.bots import rules_backup
from coreman.core.db.models import Bot, RelayServer
from coreman.core.logging import get_logger
from coreman.core.relay.agent_client import AgentError, call_agent
from coreman.core.settings_store import SettingsStore

log = get_logger(__name__)

DRAFT_DIR = ".coreman"
DRAFT_NAME = "架构现状.md"
DRAFT = f"{DRAFT_DIR}/{DRAFT_NAME}"
TARGET_DIR = "docs"
TARGET = f"{TARGET_DIR}/{DRAFT_NAME}"
BRANCH = "coreman/architecture-doc"
MAX_BYTES = 200 * 1024
STALE_DAYS = 14
INTERVAL = timedelta(hours=24)
RETRY = timedelta(hours=1)
STATE_KEY = "arch_doc.last_run"
BOT_TIMEOUT_SECONDS = 120
API = "https://api.github.com"
_CHECKED = re.compile(r"最后核对[:：]\s*(\d{4}-\d{2}-\d{2})")


class SyncError(Exception):
    """str() 是可以写进日志和状态的固定文案，不带令牌与文件内容。"""


def checked_on(text: str) -> date | None:
    """草稿里「最后核对：YYYY-MM-DD」的日期；没有或写错返回 None。"""
    match = _CHECKED.search(text)
    if match is None:
        return None
    try:
        return date.fromisoformat(match.group(1))
    except ValueError:
        return None


def is_stale(text: str, today: date) -> bool:
    checked = checked_on(text)
    return checked is None or (today - checked).days > STALE_DAYS


async def read_draft(relay: RelayServer, bot: Bot) -> str | None:
    """读员工工作目录里的草稿；没有草稿返回 None，超限或不是文本抛 SyncError。

    知识库（core/kb/sources.py）也用它：草稿比员工本地签出的仓库更新。
    """
    base = {"working_dir": bot.working_dir, "bot_id": str(bot.id)}

    async def call(operation: str, **payload: Any) -> dict[str, Any]:
        return await call_agent(relay, None, operation, {**payload, **base})

    root = (await call("workspace-list", path="")).get("entries", [])
    if not any(e.get("name") == DRAFT_DIR and e.get("type") == "directory" for e in root):
        return None
    entries = (await call("workspace-list", path=DRAFT_DIR)).get("entries", [])
    entry = next(
        (e for e in entries if e.get("name") == DRAFT_NAME and e.get("type") == "file"), None
    )
    if entry is None:
        return None
    size = int(entry.get("size") or 0)
    if size > MAX_BYTES:
        raise SyncError(f"草稿超过 {MAX_BYTES // 1024} KB")
    data = await call("workspace-read", path=DRAFT, offset=0, length=max(size, 1))
    text = data.get("content")
    if not isinstance(text, str) or not data.get("eof"):
        raise SyncError("草稿不是 UTF-8 文本或没读完整")
    return text


class AppAuth:
    """GitHub App 换取只覆盖一个仓库的安装令牌。"""

    def __init__(self, app_id: str, private_key: str) -> None:
        self.app_id, self.private_key = app_id, private_key

    def _jwt(self) -> str:
        now = int(time.time())
        payload = {"iat": now - 60, "exp": now + 540, "iss": self.app_id}
        return jwt.encode(payload, self.private_key, algorithm="RS256")

    async def token(self, http: httpx.AsyncClient, repo: str) -> str:
        headers = {
            "Authorization": f"Bearer {self._jwt()}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        try:
            found = await http.get(f"{API}/repos/{repo}/installation", headers=headers, timeout=30)
            if found.status_code != 200:
                raise SyncError(f"GitHub App 没有安装到这个仓库（HTTP {found.status_code}）")
            issued = await http.post(
                f"{API}/app/installations/{found.json()['id']}/access_tokens",
                headers=headers,
                json={
                    "repositories": [repo.split("/", 1)[1]],
                    "permissions": {"contents": "write", "pull_requests": "write"},
                },
                timeout=30,
            )
        except httpx.HTTPError as exc:
            raise SyncError(f"连接 GitHub 失败（{type(exc).__name__}）") from exc
        if issued.status_code != 201:
            raise SyncError(f"申请 GitHub App 令牌失败（HTTP {issued.status_code}）")
        return str(issued.json()["token"])


class Repo:
    """一个仓库的 REST 调用；返回状态码与响应，由调用方决定哪些状态算失败。"""

    def __init__(self, repo: str, token: str, http: httpx.AsyncClient) -> None:
        self.repo, self.token, self.http = repo, token, http

    async def call(self, method: str, path: str, **kwargs: Any) -> tuple[int, Any]:
        try:
            response = await self.http.request(
                method,
                f"{API}/repos/{self.repo}{path}",
                headers={
                    "Authorization": f"Bearer {self.token}",
                    "Accept": "application/vnd.github+json",
                    "X-GitHub-Api-Version": "2022-11-28",
                },
                timeout=60,
                **kwargs,
            )
        except httpx.HTTPError as exc:
            raise SyncError(f"连接 GitHub 失败（{type(exc).__name__}）") from exc
        body = response.json() if response.content else None
        return response.status_code, body

    async def ok(self, method: str, path: str, **kwargs: Any) -> Any:
        status, body = await self.call(method, path, **kwargs)
        if status >= 400:
            raise SyncError(f"GitHub 请求失败（{method} HTTP {status}）")
        return body

    async def blob_in(self, tree: str, path: str) -> str | None:
        """沿目录树找文件的 blob SHA，不递归列整个仓库。"""
        for part in path.split("/"):
            listing = await self.ok("GET", f"/git/trees/{tree}")
            entry = next((e for e in listing.get("tree", []) if e.get("path") == part), None)
            if entry is None:
                return None
            tree = entry["sha"]
        return tree


async def publish(repo: Repo, text: str, bot_name: str, today: date) -> dict[str, Any]:
    """把草稿同步成仓库默认分支上的 TARGET；内容相同不动。"""
    branch = (await repo.ok("GET", ""))["default_branch"]
    head = (await repo.ok("GET", f"/git/ref/heads/{quote(branch)}"))["object"]["sha"]
    base_tree = (await repo.ok("GET", f"/git/commits/{head}"))["tree"]["sha"]
    if await repo.blob_in(base_tree, TARGET) == rules_backup.blob_sha(text):
        return {"status": "unchanged"}
    tree = await repo.ok(
        "POST",
        "/git/trees",
        json={"base_tree": base_tree, "tree": [rules_backup.upsert(TARGET, text)]},
    )
    title = f"docs: 更新架构现状（{bot_name}，{today.isoformat()}）"
    commit = (
        await repo.ok(
            "POST",
            "/git/commits",
            json={"message": title, "tree": tree["sha"], "parents": [head]},
        )
    )["sha"]
    # 固定分支名：上一轮没合并成的 PR 直接复用，分支强制指到这次的提交（只有平台写这个分支）。
    status, _ = await repo.call(
        "POST", "/git/refs", json={"ref": f"refs/heads/{BRANCH}", "sha": commit}
    )
    if status == 422:
        await repo.ok("PATCH", f"/git/refs/heads/{BRANCH}", json={"sha": commit, "force": True})
    elif status >= 400:
        raise SyncError(f"创建分支失败（HTTP {status}）")
    owner = repo.repo.split("/", 1)[0]
    opened = await repo.ok(
        "GET", "/pulls", params={"head": f"{owner}:{BRANCH}", "base": branch, "state": "open"}
    )
    if opened:
        number = opened[0]["number"]
    else:
        body = f"由 CoreMan 从 AI 员工「{bot_name}」维护的草稿同步，只改 `{TARGET}` 这一个文件。"
        number = (
            await repo.ok(
                "POST",
                "/pulls",
                json={"title": title, "head": BRANCH, "base": branch, "body": body},
            )
        )["number"]
    files = await repo.ok("GET", f"/pulls/{number}/files", params={"per_page": 10})
    names = sorted(f.get("filename") for f in files)
    if names != [TARGET]:
        return {"status": "refused", "pr": number, "reason": "PR 改动的不只是架构现状文档"}
    status, body = await repo.call(
        "PUT",
        f"/pulls/{number}/merge",
        json={"sha": commit, "merge_method": "squash", "commit_title": title},
    )
    if status != 200:
        reason = (body or {}).get("message") if isinstance(body, dict) else None
        return {"status": "merge_refused", "pr": number, "reason": f"HTTP {status} {reason or ''}"}
    await repo.call("DELETE", f"/git/refs/heads/{BRANCH}")
    return {"status": "merged", "pr": number, "commit": (body or {}).get("sha")}


async def run(
    factory: async_sessionmaker[AsyncSession],
    repos: dict[str, str],
    auth: AppAuth,
    now: datetime,
    *,
    apply: bool = True,
    http: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    """同步一轮，返回可以写进状态与日志的摘要（不含文件内容）。apply=False 只读不写。"""
    for repo in repos.values():
        if not rules_backup.REPO_RE.fullmatch(repo):
            raise SyncError("ARCH_DOC_REPOS 的仓库必须是 owner/name 格式")
    async with factory() as session:
        rows = (
            await session.execute(
                select(Bot, RelayServer)
                .outerjoin(RelayServer, RelayServer.id == Bot.relay_server_id)
                .where(Bot.kind == "standard", Bot.bot_key.in_(list(repos)))
            )
        ).all()
        session.expunge_all()
    found = {bot.bot_key: (bot, relay) for bot, relay in rows}
    today = now.date()
    bots: dict[str, dict[str, Any]] = {}
    own_http = http is None
    client = http or httpx.AsyncClient()
    try:
        for key, repo_name in sorted(repos.items()):
            bot, relay = found.get(key, (None, None))
            result: dict[str, Any] = {"repo": repo_name}
            bots[key] = result
            if not (
                bot is not None
                and bot.enabled
                and bot.working_dir
                and bot.workspace_state == "ready"
                and relay is not None
                and relay.is_active
                and relay.runtime_node_id is not None
            ):
                result["status"] = "inactive"
                continue
            try:
                async with asyncio.timeout(BOT_TIMEOUT_SECONDS):
                    text = await read_draft(relay, bot)
                if text is None:
                    result["status"] = "no_draft"
                    continue
                result["checked"] = c.isoformat() if (c := checked_on(text)) else None
                result["stale"] = is_stale(text, today)
                if rules_backup.redact(text)[1]:
                    result.update(status="refused", reason="草稿疑似含密钥，没有同步")
                    continue
                if not apply:
                    result["status"] = "dry_run"
                    continue
                token = await auth.token(client, repo_name)
                result.update(await publish(Repo(repo_name, token, client), text, bot.name, today))
            except (AgentError, SyncError, TimeoutError) as exc:
                reason = str(exc) or "超时"
                if isinstance(exc, AgentError) and exc.detail:
                    reason = f"{reason}：{exc.detail}"
                result.update(status="failed", reason=reason)
                log.warning("arch_doc_bot_failed", bot_key=key, reason=reason)
    finally:
        if own_http:
            await client.aclose()
    return {"at": now.isoformat(), "bots": bots}


async def run_due(
    factory: async_sessionmaker[AsyncSession],
    store: SettingsStore,
    repos: dict[str, str],
    auth: AppAuth,
    now: datetime,
) -> dict[str, Any] | None:
    """距上一轮满一天（上一轮整体失败则满一小时）就同步一轮并记下结果；没到期返回 None。"""
    last = await store.get(STATE_KEY) or {}
    if last.get("at"):
        wait = RETRY if last.get("error") else INTERVAL
        if now - datetime.fromisoformat(last["at"]) < wait:
            return None
    try:
        report = await run(factory, repos, auth, now)
    except SyncError as exc:
        report = {"at": now.isoformat(), "error": str(exc)}
    await store.set(STATE_KEY, report)
    return report
