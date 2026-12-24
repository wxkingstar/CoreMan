"""合并卡还没发，能放行的人已经在 GitHub 上批准了这个提交：当他点了「同意合并」，不再问他。

只认批准的正是卡上这个提交、之后没有人要求修改的；只合并，不接着发布。读不到的、平台不能替他合并的
照常发卡。卡还没发，没有人在卡上看过，所以比卡发出之后的批准多核对两样：

- 是他本人点的：AI 员工常用真人的 GitHub 令牌评审，批准那一刻正有以他的身份在跑的一轮的不算；
- 批准之后，这个 PR 没有在卡上答过：他后来说先不合的不能拿更早的批准顶，同意过的由 carry 看能不能
  沿用。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import GithubWebhookEvent, User, WorkTask, WorkTaskEvent
from coreman.core.logging import get_logger
from coreman.core.work_tasks import (
    delivery,
    execute,
    github_hooks,
    merge_ready,
    merge_review,
    pr_talk,
    ship,
)
from coreman.core.work_tasks.service import WorkTaskError, add_event, name_of
from coreman.core.work_tasks.ship_steps import parse_time

log = get_logger(__name__)

# 一页最多这么多条评审：满一页的看不到后面的，不算。
PAGE = 100


@dataclass(frozen=True)
class Review:
    login: str
    state: str
    commit: str
    at: datetime | None
    robot: bool = False


async def _head(session: AsyncSession, repo: str, number: int) -> str:
    """卡上没写当前提交（没读到）时再读一次；读不到返回空。"""
    async with merge_ready.connect() as client:
        try:
            token = github_hooks.config().token
            return await github_hooks.current_head(session, repo, number, token, client)
        except github_hooks.Unreadable:
            return ""


async def _reviews(session: AsyncSession, repo: str, number: int) -> list[Review]:
    """PR 上的评审，按先后。读不到返回空。"""
    cfg = github_hooks.config()
    if cfg.token:
        async with merge_ready.connect() as client:
            path = f"/repos/{repo}/pulls/{number}/reviews?per_page={PAGE}"
            rows = await github_hooks._peek(client, cfg.token, path)
        if not isinstance(rows, list) or len(rows) >= PAGE:
            return []
        return [
            Review(
                login := github_hooks._login(row.get("user")),
                str(row.get("state") or "").lower(),
                str(row.get("commit_id") or ""),
                parse_time(row.get("submitted_at")),
                pr_talk.robot(login, (row.get("user") or {}).get("type")),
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
    return [
        Review(
            login := str((p := event.payload or {}).get("user") or ""),
            str(p.get("state") or ""),
            str(p.get("commit_id") or ""),
            parse_time(p.get("at")) or event.received_at,
            pr_talk.robot(login, p.get("user_type")),
        )
        for event in events
    ]


async def _answered_since(session: AsyncSession, top: WorkTask, url: str, at: datetime) -> bool:
    """批准（`at`）之后，这个 PR 在卡上又答过；或最近一次点了同意、后来在发布服务那边拒绝了。"""
    events = await session.scalars(
        select(WorkTaskEvent)
        .join(WorkTask, WorkTask.id == WorkTaskEvent.work_task_id)
        .where(
            delivery.under(top),
            WorkTaskEvent.kind == "answer",
            WorkTaskEvent.agent_detail.has_key("merge"),
        )
        .order_by(WorkTaskEvent.id.desc())
    )
    for event in events:
        for did, card, _ in ship.answered(event.agent_detail):
            if did == "merge" and merge_review.same_pr(str(card.get("pr_url") or ""), url):
                return event.created_at >= at or await ship.void(session, event)
    return False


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
    for review in reversed(await _reviews(session, *parsed)):
        if review.state == "changes_requested":
            return None  # 之后又有人要求修改
        if review.state == "dismissed":
            dismissed.add(review.login.lower())
        if review.state != "approved" or review.login.lower() in dismissed or review.robot:
            continue
        if not github_hooks._same_commit(review.commit.lower(), head.lower()):
            continue
        user = await github_hooks._user_for(session, review.login)
        if (
            user is None
            or review.at is None
            or not ship.permitted(top, ask, user.id)
            or delivery.acceptance_gap(top, user.id, url, head, bool(card.get("light")))
            or not await ship.able(session, ask, "merge", user)
            or await pr_talk.acting(session, top, user.id, review.at)
            or await _answered_since(session, top, url, review.at)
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
