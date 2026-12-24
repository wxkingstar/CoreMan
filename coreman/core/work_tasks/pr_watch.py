"""开发类任务的 PR 由平台盯着：PR 合并了自动记「已合并」，被关掉没合并就在经过里记一笔。

只看 `work_tasks.delivery.pr_url` 是 GitHub PR 链接、阶段还没到「已合并」的事；每件事最多每 5
分钟查一次。要配 `WORK_TASK_GITHUB_TOKEN`（只读 Pull requests 即可），没配不查。
发布与线上版本号仍由做发布的 AI 员工交回证据（`record_stage released`）。
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta
from typing import Any

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import WORK_TASK_OPEN, WorkTask
from coreman.core.logging import get_logger
from coreman.core.work_tasks import delivery, group_manage, merge_review
from coreman.core.work_tasks.service import add_event

log = get_logger(__name__)

PR_URL = re.compile(r"^https://github\.com/([\w.-]+)/([\w.-]+)/pull/(\d+)")
CHECK_EVERY = timedelta(minutes=5)
# 收 webhook 时（见 github_hooks）合并当场就记，轮询只防事件丢了。
FALLBACK_EVERY = timedelta(minutes=30)
WATCHED = ("pr_open", "testing", "accepted", "merge_approved")
TIMEOUT = 10.0


def _due(data: dict[str, Any], now: datetime, every: timedelta) -> bool:
    raw = data.get("pr_checked_at")
    try:
        last = datetime.fromisoformat(raw) if isinstance(raw, str) else None
    except ValueError:
        last = None
    return last is None or now - last >= every


async def tick(
    session: AsyncSession,
    now: datetime,
    token: str | None,
    http: httpx.AsyncClient | None = None,
    every: timedelta = CHECK_EVERY,
) -> int:
    """查一遍该查的 PR，返回记了几个变化。收 GitHub webhook 时 `every` 放长，轮询只作兜底。"""
    if not token:
        return 0
    rows = [
        row
        for row in await session.scalars(
            select(WorkTask)
            .where(
                WorkTask.parent_id.is_(None),
                WorkTask.goal_kind == "development",
                WorkTask.status.in_(WORK_TASK_OPEN),
                WorkTask.delivery.is_not(None),
            )
            .order_by(WorkTask.id)
        )
        if watched(row) and _due(row.delivery or {}, now, every)
    ]
    if not rows:
        return 0
    own = http is None
    client = http or httpx.AsyncClient(timeout=TIMEOUT)
    read = []
    try:
        for row in rows:
            url = str((row.delivery or {}).get("pr_url"))
            read.append((row, url, await _read(row, url, token, client)))
    finally:
        if own:
            await client.aclose()
    # 先把 PR 都读回来再锁行改：等 GitHub 时平台可能刚合并完，拿旧的写回去会把它盖掉。
    changed = 0
    for row, url, pr in read:
        await session.refresh(row, attribute_names=["delivery"], with_for_update=True)
        data = dict(row.delivery or {})
        if data.get("pr_url") != url:
            continue
        row.delivery = {**data, "pr_checked_at": now.isoformat()}
        if pr is not None and await apply(session, row, pr):
            changed += 1
    return changed


async def _read(
    row: WorkTask, url: str, token: str, client: httpx.AsyncClient
) -> dict[str, Any] | None:
    match = PR_URL.match(url)
    if match is None:
        return None
    owner, repo, number = match.groups()
    try:
        response = await client.get(
            f"https://api.github.com/repos/{owner}/{repo}/pulls/{number}",
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            },
        )
    except httpx.HTTPError as exc:
        log.warning("work_task_pr_watch_failed", code_task=row.code, error=type(exc).__name__)
        return None
    if response.status_code != 200:
        log.warning("work_task_pr_watch_failed", code_task=row.code, status=response.status_code)
        return None
    data = response.json()
    return data if isinstance(data, dict) else None


def watched(row: WorkTask) -> bool:
    """还在等合并的 PR：阶段在开 PR 到批准合并之间、没记过合并也没被关掉。"""
    data = row.delivery or {}
    url = str(data.get("pr_url") or "")
    return (
        data.get("stage") in WATCHED
        and PR_URL.match(url) is not None
        and merge_review.pr_key(url) in delivery.open_prs(row)
    )


async def apply(session: AsyncSession, row: WorkTask, pr: dict[str, Any]) -> bool:
    """按 PR 的状态（GitHub 接口或 webhook 里的 pull_request）记阶段：合并了记「已合并」，
    关掉没合并记一笔。返回记没记。轮询和 webhook 共用。"""
    if not watched(row):
        return False
    data = dict(row.delivery or {})
    if pr.get("merged"):
        delivery.set_merge(
            row,
            data["pr_url"],
            str(pr.get("merge_commit_sha") or ""),
            str(pr.get("merged_at") or ""),
        )
        approved = any(h.get("stage") == "merge_approved" for h in data.get("history") or [])
        delivery.record_system(
            session,
            row,
            "merged",
            url=str(pr.get("html_url") or data["pr_url"]),
            note="" if approved else "合并前没有记录到有人批准合并",
        )
        await group_manage.sync_name(session, row)
        return True
    if pr.get("state") == "closed":
        data["pr_closed"] = True
        row.delivery = data
        add_event(
            session,
            row,
            kind="comment",
            actor_type="system",
            actor_id=None,
            human_text="PR 被关掉了，没有合并",
            detail={"pr_url": data["pr_url"]},
        )
        return True
    return False
