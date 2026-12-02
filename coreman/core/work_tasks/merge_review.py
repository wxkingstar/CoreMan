"""合并 PR 前要人审：问的时候必须给 PR 的 GitHub 链接和分支测试环境的 URL，卡片上两个按钮
直接打开；平台自己读 PR 的标题和当前提交，人在哪个提交上点的「同意合并」就只认哪个提交。

- 问（`ask_human` 带 `pr_url` 和 `preview_url`）：PR 已合并或已关闭的不能问；选项由平台定。
- 记「批准合并」（`record_stage merge_approved`）：拍板人必须在这样一张卡上点了同意，
  卡上的 PR 就是这件事的 PR；平台读得到 PR 时，当前提交要和他确认时一样，有新提交要重新问。

读 PR 用 `WORK_TASK_GITHUB_TOKEN`（只读 Pull requests 即可）；没配时不读，照样要两个链接。
见 docs/superpowers/specs/2026-12-01-dispatcher-drives-to-done-design.md。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

import httpx
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import WorkTask, WorkTaskEvent
from coreman.core.logging import get_logger

log = get_logger(__name__)

APPROVE = {"key": "merge_ok", "label": "看过了，同意合并"}
# 与 pr_watch 同一个口径（不从那里导入：它依赖 delivery，会循环导入）。
PR_URL = re.compile(r"^https://github\.com/([\w.-]+)/([\w.-]+)/pull/(\d+)")
TIMEOUT = 10.0
URL_MAX = 2000


@dataclass(frozen=True)
class PullRequest:
    title: str
    head: str
    state: str
    merged: bool


def token() -> str | None:
    try:
        from coreman.core.config import get_settings

        secret = get_settings().work_task_github_token
    except Exception:  # noqa: BLE001 拿不到配置（如测试环境）就不读 PR
        return None
    return secret.get_secret_value() if secret else None


async def read(url: str, *, http: httpx.AsyncClient | None = None) -> PullRequest | None:
    """读 PR 的标题、当前提交和状态；没配令牌、读不到都返回 None。"""
    match = PR_URL.match(url)
    secret = token()
    if match is None or not secret:
        return None
    owner, repo, number = match.groups()
    client = http or httpx.AsyncClient(timeout=TIMEOUT)
    try:
        response = await client.get(
            f"https://api.github.com/repos/{owner}/{repo}/pulls/{number}",
            headers={
                "Authorization": f"Bearer {secret}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            },
        )
    except httpx.HTTPError as exc:
        log.warning("merge_review_read_failed", error=type(exc).__name__)
        return None
    finally:
        if http is None:
            await client.aclose()
    if response.status_code != 200:
        log.warning("merge_review_read_failed", status=response.status_code)
        return None
    pr = response.json()
    return PullRequest(
        title=str(pr.get("title") or "")[:200],
        head=str((pr.get("head") or {}).get("sha") or ""),
        state=str(pr.get("state") or ""),
        merged=bool(pr.get("merged")),
    )


def links(args: dict[str, Any]) -> tuple[str, str] | None:
    """`ask_human` 是不是在问合并：给了 pr_url 或 preview_url 就是，两个都要合格。

    不合格抛 ValueError（原因写给员工看）。
    """
    pr_url = str(args.get("pr_url") or "").strip()
    preview_url = str(args.get("preview_url") or "").strip()
    if not pr_url and not preview_url:
        return None
    if not PR_URL.match(pr_url):
        raise ValueError(
            "pr_url 要是 GitHub PR 链接，如 https://github.com/<组织>/<仓库>/pull/<编号>"
        )
    if not preview_url.startswith(("https://", "http://")):
        raise ValueError(
            "合并前要给分支测试环境的 URL（preview_url，人点开就能验证这个分支）；"
            "拿不到就不要问合并，用 report_stuck 说明缺什么、要谁解决"
        )
    return pr_url[:URL_MAX], preview_url[:URL_MAX]


async def facts(pr_url: str, preview_url: str) -> dict[str, Any]:
    """卡片上的合并信息；PR 已合并或已关闭抛 ValueError。"""
    pr = await read(pr_url)
    if pr is not None and (pr.merged or pr.state == "closed"):
        raise ValueError("这个 PR 已经合并或关闭了，不用再问合并")
    return {
        "pr_url": pr_url,
        "preview_url": preview_url,
        "title": pr.title if pr else "",
        "head": pr.head if pr else "",
    }


async def approval(
    session: AsyncSession, root: WorkTask, user_id: str, pr_url: str
) -> dict[str, Any] | None:
    """这位同事在这件事里、在这个 PR 的合并卡上点过「同意合并」：返回那张卡的合并信息。"""
    tree = select(WorkTask.id).where(
        or_(WorkTask.root_id == root.id, WorkTask.parent_id == root.id)
    )
    rows = await session.scalars(
        select(WorkTaskEvent)
        .where(
            WorkTaskEvent.work_task_id.in_(tree),
            WorkTaskEvent.kind == "answer",
            WorkTaskEvent.actor_id == user_id,
        )
        .order_by(WorkTaskEvent.id.desc())
    )
    for event in rows:
        detail = event.agent_detail or {}
        merge = detail.get("merge") or {}
        if detail.get("chosen") == APPROVE["key"] and merge.get("pr_url") == pr_url:
            return dict(merge)
    return None


async def check_head(merge: dict[str, Any]) -> str | None:
    """确认之后 PR 有没有新提交：有就返回一句原因，没有或读不到返回 None。"""
    pr = await read(str(merge.get("pr_url") or ""))
    seen = str(merge.get("head") or "")
    if pr is None or not seen:
        return None
    if pr.merged:
        return None
    if pr.head != seen:
        return f"PR 在确认之后有新提交（{seen[:7]} → {pr.head[:7]}），要重新给人看过再确认"
    return None
