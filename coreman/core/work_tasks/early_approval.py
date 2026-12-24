"""合并卡还没发，能放行的人已经在 GitHub 上批准了这个提交：当他点了「同意合并」，不再问他。

只认批准的正是卡上这个提交、之后没有人要求修改的；只合并，不接着发布。读不到的照常发卡。
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import GithubWebhookEvent, User, WorkTask
from coreman.core.logging import get_logger
from coreman.core.work_tasks import delivery, execute, github_hooks, merge_ready, merge_review, ship
from coreman.core.work_tasks.service import WorkTaskError, add_event, name_of

log = get_logger(__name__)

# 一页最多这么多条评审：满一页的看不到后面的，不算。
PAGE = 100


async def _head(session: AsyncSession, repo: str, number: int) -> str:
    """卡上没写当前提交（没读到）时再读一次；读不到返回空。"""
    async with merge_ready.connect() as client:
        try:
            token = github_hooks.config().token
            return await github_hooks.current_head(session, repo, number, token, client)
        except github_hooks.Unreadable:
            return ""


async def _reviews(session: AsyncSession, repo: str, number: int) -> list[tuple[str, str, str]]:
    """PR 上的评审，按先后：（谁、什么结论、哪个提交）。读不到返回空。"""
    cfg = github_hooks.config()
    if cfg.token:
        async with merge_ready.connect() as client:
            path = f"/repos/{repo}/pulls/{number}/reviews?per_page={PAGE}"
            rows = await github_hooks._peek(client, cfg.token, path)
        if not isinstance(rows, list) or len(rows) >= PAGE:
            return []
        return [
            (
                github_hooks._login(row.get("user")),
                str(row.get("state") or "").lower(),
                str(row.get("commit_id") or ""),
            )
            for row in rows
        ]
    events = await session.scalars(
        select(GithubWebhookEvent)
        .where(
            GithubWebhookEvent.event == "pull_request_review",
            GithubWebhookEvent.repo == repo,
            GithubWebhookEvent.pr_numbers.contains([number]),
        )
        .order_by(GithubWebhookEvent.id)
    )
    found = [event.payload or {} for event in events]
    return [
        (str(p.get("user") or ""), str(p.get("state") or ""), str(p.get("commit_id") or ""))
        for p in found
    ]


async def _approver(
    session: AsyncSession, top: WorkTask, ask: dict[str, Any], card: dict[str, Any]
) -> tuple[User, str] | None:
    """已经批准了当前提交、能放行的人，和那个提交。"""
    url = str(card.get("pr_url") or "")
    parsed = github_hooks.parse_pr(url)
    if parsed is None or card.get("merged"):
        return None
    head = str(card.get("head") or "") or await _head(session, *parsed)
    if not head:
        return None
    found: User | None = None
    dismissed: set[str] = set()
    for login, state, commit in reversed(await _reviews(session, *parsed)):
        if state == "changes_requested":
            return None  # 之后又有人要求修改
        if state == "dismissed":
            dismissed.add(login.lower())
        if state != "approved" or login.lower() in dismissed:
            continue
        if not github_hooks._same_commit(commit.lower(), head.lower()):
            continue
        user = await github_hooks._user_for(session, login)
        if (
            user is None
            or not ship.permitted(top, ask, user.id)
            or delivery.acceptance_gap(top, user.id, url, head, bool(card.get("light")))
        ):
            continue
        found = found or user
    return (found, head) if found is not None else None


async def take(
    session: AsyncSession, row: WorkTask, top: WorkTask, child: WorkTask, question: str
) -> dict[str, Any] | None:
    """`child` 是要发出去的那张合并卡：能当他点过的，按点了「同意合并」办，返回给员工的话。

    一张卡问几个 PR 的不算，要在卡上点（和卡发出之后在 GitHub 上批准一样）。
    """
    ask = child.ask or {}
    cards = merge_review.each(ask.get("merge") or {})
    if len(cards) != 1:
        return None
    given = await _approver(session, top, ask, cards[0])
    if given is None:
        return None
    user, head, asked = given[0], given[1][:7], child.assignee_user_id
    child.assignee_user_id = user.id
    try:
        async with session.begin_nested():
            await execute.answer(
                session,
                child,
                user,
                ask_id=str(ask.get("id") or ""),
                option=merge_review.APPROVE["key"],
                text=f"在 GitHub 上批准了 PR（提交 {head}）",
                channel="github",
            )
    except WorkTaskError as exc:
        log.warning("work_task_early_approval_failed", code=child.code, reason=exc.message)
        await session.refresh(child)
        child.assignee_user_id = asked
        return None
    said = f"{name_of(user)}在 GitHub 上批准过这个提交（{head}），当作同意合并"
    add_event(
        session,
        row,
        kind="subtask",
        actor_type="system",
        actor_id=None,
        human_text=f"{said}，不再问（{child.code}）：{question}",
        detail={"child": child.code},
    )
    return {
        "skipped": "approved",
        "code": child.code,
        "next": f"{said}：没有再发卡。只合并，不接着发布，要发布的合并之后再问。"
        "调用 wait_for 后结束这一轮，合并的结果会交回你",
    }
