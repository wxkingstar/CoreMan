"""开发类任务的 PR 由平台盯着：PR 合并了自动记「已合并」，被关掉没合并就在经过里记一笔，都叫
牵头的 AI 员工接着推进。

只看 `work_tasks.delivery.pr_url` 是 GitHub PR 链接、还没记过合并或关掉的事；每件事最多每 5
分钟查一次；GitHub 没答上来（限流、不通）的，这一轮就此打住，都歇几分钟再查。要配
平台的只读令牌（只要 Pull requests，见 github_token），没配不查。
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
from coreman.core.work_tasks import delivery, group_manage, merge_review, one_by_one
from coreman.core.work_tasks.github_token import Token
from coreman.core.work_tasks.service import add_event, name_of

PR_URL = re.compile(r"^https://github\.com/([\w.-]+)/([\w.-]+)/pull/(\d+)")
CHECK_EVERY = timedelta(minutes=5)
# 收 webhook 时（见 github_hooks）合并当场就记，轮询只防事件丢了。
FALLBACK_EVERY = timedelta(minutes=30)
# GitHub 没答上来，隔这么久再查。
UNREAD_WAIT = timedelta(minutes=5)


def _passed(data: dict[str, Any], key: str, now: datetime, wait: timedelta) -> bool:
    """`key` 记的时间过去 `wait` 了；没记过也算。"""
    raw = data.get(key)
    try:
        last = datetime.fromisoformat(raw) if isinstance(raw, str) else None
    except ValueError:
        last = None
    return last is None or now - last >= wait


async def tick(
    session: AsyncSession,
    now: datetime,
    token: Token | None,
    http: httpx.AsyncClient | None = None,
    every: timedelta = CHECK_EVERY,
) -> int:
    """查一遍该查的 PR，返回记了几个变化。收 GitHub webhook 时 `every` 放长，轮询只作兜底。

    变化和 webhook 一样记阶段、排上要告诉牵头员工的话（由 github_hooks 叫醒）。每件任务各自提交。
    """
    from coreman.core.work_tasks import github_hooks  # 它引用本模块

    if not token:
        return 0
    open_dev = (
        WorkTask.parent_id.is_(None),
        WorkTask.goal_kind == "development",
        WorkTask.status.in_(WORK_TASK_OPEN),
        WorkTask.delivery.is_not(None),
    )
    rows = [
        row
        for row in await session.scalars(
            select(WorkTask)
            .where(*open_dev)
            .order_by(WorkTask.id)
            .execution_options(populate_existing=True)
        )
        if watched(row)
    ]
    resting = any(not _passed(row.delivery or {}, "pr_unread_at", now, UNREAD_WAIT) for row in rows)
    # 上次没读出来的排在最后：只有它读不出时，不挡别的。
    rows.sort(key=lambda row: "pr_unread_at" in (row.delivery or {}))
    urls = {
        row.id: str((row.delivery or {}).get("pr_url"))
        for row in rows
        if not resting and _passed(row.delivery or {}, "pr_checked_at", now, every)
    }
    await session.commit()
    if not urls:
        return 0
    client = http or httpx.AsyncClient(timeout=github_hooks.TIMEOUT)
    refused = False

    async def one(row_id: int) -> int:
        nonlocal refused
        if refused:
            return 0
        # 先读 PR 再锁行改：等 GitHub 时平台可能刚合并完，拿旧的写回去会把它盖掉。
        url = urls[row_id]
        repo, number = github_hooks.parse_pr(url) or ("", 0)
        try:
            pr = await github_hooks._get(client, token, f"/repos/{repo}/pulls/{number}")
        except github_hooks.Unreadable:
            # 多半是限流、不通，接着读别的也一样：这一轮打住。没答上来不算查过。
            pr, refused = None, True
        row = await one_by_one.lock(session, row_id, *open_dev)
        if row is None or (row.delivery or {}).get("pr_url") != url:
            return 0
        data = dict(row.delivery or {})
        data.pop("pr_unread_at", None)
        data["pr_unread_at" if refused else "pr_checked_at"] = now.isoformat()
        row.delivery = data
        if not isinstance(pr, dict):
            return 0
        link = str(pr.get("html_url") or url)
        delivery.set_branch(row, url, str((pr.get("head") or {}).get("ref") or ""))
        return int(await github_hooks.on_closed(session, row, pr, link, now))

    try:
        return await one_by_one.each(session, urls, "pr_watch", one)
    finally:
        if http is None:
            await client.aclose()


def watched(row: WorkTask) -> bool:
    """在跟的 PR 还在等合并：没记过合并也没被关掉。不看阶段：一件事有几个 PR 时，别的先合并了，
    阶段已经是「已合并」，它还得接着盯。"""
    url = str((row.delivery or {}).get("pr_url") or "")
    return PR_URL.match(url) is not None and merge_review.pr_key(url) in delivery.open_prs(row)


async def apply(session: AsyncSession, row: WorkTask, pr: dict[str, Any], url: str) -> bool:
    """按 PR 的状态（GitHub 接口或 webhook 里的 pull_request）记阶段：合并了记「已合并」，
    关掉没合并记一笔。返回记没记：不是这件事还在等合并的 PR 不记。"""
    from coreman.core.work_tasks import github_hooks  # 它引用本模块

    if merge_review.pr_key(url) not in delivery.open_prs(row):
        return False
    if pr.get("merged"):
        delivery.set_merge(
            row, url, str(pr.get("merge_commit_sha") or ""), str(pr.get("merged_at") or "")
        )
        history = (row.delivery or {}).get("history") or []
        approved = any(h.get("stage") == "merge_approved" for h in history)
        note = "" if approved else "合并前没有记录到有人批准合并"
        by = pr.get("merged_by")
        login = str((by.get("login") if isinstance(by, dict) else by) or "")
        if note and (user := await github_hooks._user_for(session, login)) is not None:
            note = f"{name_of(user)}本人在 GitHub 上合并"
        delivery.record_system(
            session,
            row,
            "merged",
            url=url,
            note=note,
        )
        await group_manage.sync_name(session, row)
        return True
    if pr.get("state") == "closed":
        delivery.set_closed(row, url, True)
        add_event(
            session,
            row,
            kind="comment",
            actor_type="system",
            actor_id=None,
            human_text="PR 被关掉了，没有合并",
            detail={"pr_url": url},
        )
        return True
    return False
