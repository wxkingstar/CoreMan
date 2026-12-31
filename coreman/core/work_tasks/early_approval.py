"""合并卡还没发，能放行的人已经在 GitHub 上批准了这个提交：当他点了「同意合并」，不再问他。

只认批准的正是卡上这个提交、现在没有人还在要求修改的（每个人以他最后的表态为准）；只合并，不接着
发布。读不到的、平台不能替他合并的照常发卡。卡还没发，没有人在卡上看过，所以比卡发出之后的批准多
核对几样：

- 他是仓库登记的放行人；没登记的仓库一律发卡（问谁由员工填，不能凭一次批准当成放行）；
- 是他本人点的：AI 员工常用真人的 GitHub 令牌评审，批准那一刻正有以他的身份在跑的一轮，或这件事里
  有哪一轮、哪一轮的后台任务在跑（令牌可能是固定配给员工的）的不算；
- 批准时没有写别的话（只写了 LGTM 这类的算没写）；批准之后，他没有在这件事里说过话，也没有人在 PR 上
  说过话、有话还没人看过：平台不判断说的是不是「先别合」，请他看着卡再点一次；
- 批准之后，这个 PR 没有改过合到哪个分支；
- 批准之后，这个 PR 没有在卡上答过，也没有为它发过卡、没人点就收掉的：他后来说先不合的不能拿更早
  的批准顶，同意过的由 carry 看能不能沿用；
- 他点得了这张卡：验收、有人说的问题都了结了（见 `ship.unready`）；这个提交还没验收过的也不算，
  他就是需求负责人也一样：在 GitHub 上批准的是代码，不是验收；
- 卡上没有专门写给他看的，之前为它发的卡也没写过涉及钱（见 `cards.notices`、`money_before`；没能
  核对的也写在卡上）：在 GitHub 上批准的人没看过这些，请他看着卡点。

他批准的只是那一个提交，记在卡上（`exact`）：之后又推了新提交的，没合成的这次停下，重新问照常发卡。
还是那个提交、上次没合成的，重新问时上面几样从头核对一遍，动手合并之前也再看一眼有没有人要求
修改、他撤回了没有（见 `taken_back`）：他只在 GitHub 上同意过，别处看不出来。
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import (
    BackgroundRun,
    GithubWebhookEvent,
    User,
    WorkTask,
    WorkTaskEvent,
    WorkTaskRun,
)
from coreman.core.logging import get_logger
from coreman.core.work_tasks import (
    cards,
    carry,
    delivery,
    execute,
    gate,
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
# 算表态的几种；只写意见的（commented）不算。
DECIDED = ("approved", "changes_requested", "dismissed")
# 改了目标分支：有人改的，和原来的目标分支删掉后 GitHub 自己换的。
MOVED = ("base_ref_changed", "automatic_base_change_succeeded")


@dataclass(frozen=True)
class Review:
    login: str
    state: str
    commit: str
    at: datetime | None
    robot: bool = False
    association: Any = None
    body: str = ""


async def _head(session: AsyncSession, repo: str, number: int) -> str:
    """卡上没写当前提交（没读到）时再读一次；读不到返回空。"""
    async with merge_ready.connect() as client:
        try:
            token = github_hooks.config().token
            return await github_hooks.current_head(session, repo, number, token, client)
        except github_hooks.Unreadable:
            return ""


async def _reviews(session: AsyncSession, repo: str, number: int) -> list[Review] | None:
    """PR 上的评审，按先后。读不到返回 None。"""
    cfg = github_hooks.config()
    if cfg.token:
        async with merge_ready.connect() as client:
            path = f"/repos/{repo}/pulls/{number}/reviews?per_page={PAGE}"
            rows = await github_hooks._peek(client, cfg.token, path)
        if not isinstance(rows, list) or len(rows) >= PAGE:
            return None
        return [
            Review(
                login := github_hooks._login(row.get("user")),
                str(row.get("state") or "").lower(),
                str(row.get("commit_id") or ""),
                parse_time(row.get("submitted_at")),
                pr_talk.robot(login, (row.get("user") or {}).get("type")),
                row.get("author_association"),
                str(row.get("body") or ""),
            )
            for row in rows
        ]
    return await _received(session, repo, number)


async def _received(session: AsyncSession, repo: str, number: int) -> list[Review]:
    """GitHub 通知过平台的评审。"""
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
            p.get("association"),
            str(p.get("body") or ""),
        )
        for event in events
    ]


def _latest(reviews: list[Review]) -> dict[str, Review]:
    """每个人最后的表态，按先后；只写了意见的不改变之前的。"""
    latest: dict[str, Review] = {}
    for review in reviews:
        if review.state in DECIDED:
            latest.pop(review.login.lower(), None)
            latest[review.login.lower()] = review
    return latest


def _objects(latest: dict[str, Review]) -> str:
    """现在还在要求修改的人，没有返回空：不管是谁，有一个就不能合。"""
    return "、".join(r.login for r in latest.values() if r.state == "changes_requested")


async def taken_back(
    session: AsyncSession, card: dict[str, Any], user_id: uuid.UUID, at: datetime
) -> str:
    """平台动手合并之前：他同意（`at`）之后有人要求修改，或他收回了批准，返回写给人看的一句。
    读不到 GitHub 的，看它通知过的。"""
    parsed = github_hooks.parse_pr(str(card.get("pr_url") or ""))
    user = await session.get(User, user_id)
    if parsed is None or user is None:
        return ""
    reviews = await _reviews(session, *parsed)
    if reviews is None:
        reviews = await _received(session, *parsed)
    # 只在 GitHub 上批准过这个提交的（`exact`）：不管什么时候说的，有人还在要求修改就停。
    return _back(reviews, user, None if card.get("exact") else at, card)


def _back(reviews: list[Review], user: User, at: datetime | None, agreed: dict[str, Any]) -> str:
    """`at`：只看这之后要求修改的；不填看所有还没了结的。`agreed`：他同意时的那张卡，是用正式批准
    同意的（`exact`、`reviewed`）才看他收回了没有；评论 `/merge` 的没有批准可收回。"""
    latest = _latest(reviews)
    mine = latest.get((user.github_login or "").lower())
    formal = agreed.get("exact") or agreed.get("reviewed")
    if formal and mine is not None and mine.state != "approved":
        if mine.state == "dismissed":
            # 分不清是他收回的，还是推了新提交、仓库自动作废的。
            return f"{name_of(user)}在 GitHub 上的批准已经作废（他收回了，或推了新提交后自动作废）"
        return f"{name_of(user)}在 GitHub 上收回了批准"
    who = _objects({k: r for k, r in latest.items() if at is None or r.at is None or r.at > at})
    return f"{who} 在 GitHub 上要求修改" if who else ""


async def _answered_since(
    session: AsyncSession, top: WorkTask, card: dict[str, Any], at: datetime
) -> bool:
    """批准（`at`）之后，这个 PR 在卡上又答过，或发过卡、没人点就收掉了；或最近一次点了同意、后来在
    发布服务那边拒绝了。平台按这次批准自己记的不是他答的，不算；那件取消了、改了目标分支、办了几次
    都没成的，请他看着卡点。"""
    url = str(card.get("pr_url") or "")

    def same(old: dict[str, Any]) -> bool:
        return merge_review.same_pr(str(old.get("pr_url") or ""), url)

    if await ship.unclicked(session, top, "merge", same, WorkTaskEvent.created_at >= at):
        return True
    events = await session.execute(
        select(WorkTaskEvent, WorkTask.status)
        .join(WorkTask, WorkTask.id == WorkTaskEvent.work_task_id)
        .where(
            delivery.under(top),
            WorkTaskEvent.kind == "answer",
            WorkTaskEvent.agent_detail.has_key("merge"),
        )
        .order_by(WorkTaskEvent.id.desc())
    )
    tried = 0
    for event, status in events:
        for did, old, _ in ship.answered(event.agent_detail):
            if did != "merge" or not same(old):
                continue
            if status == "cancelled":
                return True
            if not old.get("exact"):
                return event.created_at >= at or await ship.void(session, event)
            tried += 1
            if (
                old.get("into") != card.get("into")
                or tried > carry.CARRY_MAX
                or await ship.void(session, event)
            ):
                return True
    return False


def _wrote(state: str, body: str) -> str:
    """这条评审里写给人看的话：只写意见的一定有（可能是行内的）；要求修改的另看 `_objects`。"""
    if state == "commented":
        return body.strip() or "（行内意见）"
    return body if state == "approved" else ""


async def _spoke_since(
    session: AsyncSession,
    root: WorkTask,
    repo: str,
    number: int,
    reviews: list[Review],
    login: str,
    at: datetime,
    *,
    read: bool = True,
) -> bool:
    """同意（`at`）之后有没有人在 PR 上说过话：留了言，写了评审意见，批准时还写了话。读不到的当
    说过；机器人、不是成员的人说的，和只说了同意的（见 `github_hooks.just_yes`）不算。

    `login`：同意的人。他的账号说的都算；别人的账号，那一刻正有以他的身份在跑的一轮的，是 AI 员工
    代发的，不算。`read`：再读一次 GitHub，不填只看它通知过的。"""

    async def counts(name: str, kind: Any, association: Any, body: Any, when: datetime) -> bool:
        if github_hooks.just_yes(body):
            return False
        if name.lower() == login.lower():
            return True
        if pr_talk.robot(name, kind) or not await pr_talk.member(session, name, association):
            return False
        user = await github_hooks._user_for(session, name)
        return user is None or not await pr_talk.acting(session, root, user.id, when)

    for r in reviews:
        if r.at is not None and r.at <= at:
            continue
        kind, body = ("Bot" if r.robot else None), _wrote(r.state, r.body)
        if await counts(r.login, kind, r.association, body, r.at or at):
            return True
    events = await session.scalars(
        select(GithubWebhookEvent).where(
            GithubWebhookEvent.event.in_(("issue_comment", "pull_request_review")),
            GithubWebhookEvent.repo == repo,
            GithubWebhookEvent.pr_numbers.contains([number]),
            GithubWebhookEvent.received_at >= at,
        )
    )
    for event in events:
        p = event.payload or {}
        when, name = parse_time(p.get("at")) or event.received_at, str(p.get("user") or "")
        body = str(p.get("body") or "")
        if when <= at:
            continue  # 同意之前说的，通知到得晚
        if event.event == "pull_request_review":
            body = _wrote(str(p.get("state") or ""), body)
        if await counts(name, p.get("user_type"), p.get("association"), body, when):
            return True
    cfg = github_hooks.config()
    if not cfg.token or not read:
        return False
    # 事件可能没送到，再读一次。
    since = at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    async with merge_ready.connect() as client:
        path = f"/repos/{repo}/issues/{number}/comments?since={since}&per_page={PAGE}"
        rows = await github_hooks._peek(client, cfg.token, path)
    if not isinstance(rows, list) or len(rows) >= PAGE:
        return True
    for row in rows:
        user = row.get("user") or {}
        if await counts(
            github_hooks._login(user),
            user.get("type"),
            row.get("author_association"),
            row.get("body"),
            parse_time(row.get("created_at")) or at,
        ):
            return True
    return False


async def doubted(
    session: AsyncSession,
    root: WorkTask,
    agreed: dict[str, Any],
    user: User,
    at: datetime,
    *,
    read: bool = True,
) -> bool:
    """他同意（`at`）之后，有人在这个 PR 上说过话、要求修改，或他收回了批准：平台不判断说的是不是
    「先别合」，不沿用那次同意，请他看着卡再点一次。读不到的也是。`agreed`：他同意时的那张卡；
    `read`：读 GitHub，不填只看它通知过的（一轮开始这类不能等的地方）。"""
    parsed = github_hooks.parse_pr(str(agreed.get("pr_url") or ""))
    if parsed is None:
        return True
    reviews = await (_reviews if read else _received)(session, *parsed)
    if reviews is None or _back(reviews, user, at, agreed):
        return True
    login = user.github_login or ""
    return await _spoke_since(session, root, *parsed, reviews, login, at, read=read)


async def must_click(session: AsyncSession, root: WorkTask, card: dict[str, Any]) -> str:
    """这个 PR 为什么只能在卡上点同意；可以不点的返回空。"""
    if why := merge_review.must_click(card):
        return why
    if await money_before(session, root, str(card.get("pr_url") or "")):
        return "之前为这个 PR 发的卡上写着涉及钱、价格"
    return ""


async def money_before(session: AsyncSession, root: WorkTask, url: str) -> bool:
    """这件事为这个 PR 发过的合并卡，有没有写过涉及钱的：这一项是员工每次自己填的，前后可能不一样，
    说过一次就只认在卡上点。"""
    details = await session.scalars(
        select(WorkTaskEvent.agent_detail)
        .join(WorkTask, WorkTask.id == WorkTaskEvent.work_task_id)
        .where(
            delivery.under(root),
            WorkTaskEvent.kind == "asked",
            WorkTaskEvent.agent_detail.has_key("merge"),
        )
    )
    return any(
        card.get("money") and merge_review.same_pr(str(card.get("pr_url") or ""), url)
        for detail in details
        for card in merge_review.each(detail["merge"])
    )


async def _behind(session: AsyncSession, top: WorkTask, at: datetime) -> bool:
    """那一刻这件事里有没有哪一轮的后台任务在跑：一轮说完了，它叫起的还在做。"""
    found = (
        select(BackgroundRun.id)
        .join(WorkTaskRun, WorkTaskRun.chat_task_id == BackgroundRun.origin_task_id)
        .join(WorkTask, WorkTask.id == WorkTaskRun.work_task_id)
        .where(
            or_(WorkTask.id == top.id, delivery.under(top)),
            BackgroundRun.created_at <= at + pr_talk.SLACK,
            or_(BackgroundRun.ended_at.is_(None), BackgroundRun.ended_at >= at - pr_talk.SLACK),
        )
    )
    return await session.scalar(found.limit(1)) is not None


async def _moved_since(session: AsyncSession, repo: str, number: int, at: datetime) -> bool:
    """批准（`at`）之后这个 PR 改过合到哪个分支：他批准的是合进原来那个。读不到的当改过。"""
    edited = select(GithubWebhookEvent.id).where(
        GithubWebhookEvent.event == "pull_request",
        GithubWebhookEvent.repo == repo,
        GithubWebhookEvent.pr_numbers.contains([number]),
        GithubWebhookEvent.payload["base_from"].astext.is_not(None),
        GithubWebhookEvent.received_at >= at,
    )
    if await session.scalar(edited.limit(1)) is not None:
        return True
    cfg = github_hooks.config()
    if not cfg.token:
        return False
    # 事件可能没送到，再读一次。
    async with merge_ready.connect() as client:
        path = f"/repos/{repo}/issues/{number}/events?per_page={PAGE}"
        rows = await github_hooks._peek(client, cfg.token, path)
    if not isinstance(rows, list) or len(rows) >= PAGE:
        return True
    return any(
        row.get("event") in MOVED
        and ((when := parse_time(row.get("created_at"))) is None or when >= at)
        for row in rows
    )


async def _approver(
    session: AsyncSession, top: WorkTask, ask: dict[str, Any], card: dict[str, Any]
) -> tuple[User, str] | None:
    """已经批准了当前提交、能放行的人，和那个提交。"""
    url = str(card.get("pr_url") or "")
    parsed = github_hooks.parse_pr(url)
    if parsed is None or card.get("merged") or cards.notices(card):
        return None
    head = str(card.get("head") or "") or await _head(session, *parsed)
    if not head:
        return None
    if merge_review.pr_key(url) in pr_talk.unheard(top):
        return None
    if await money_before(session, top, url):
        return None
    if (
        top.goal_kind == "development"
        and not card.get("light")
        and delivery.needs_acceptance(top, url, head)
    ):
        return None
    reviews = await _reviews(session, *parsed)
    if reviews is None:
        return None
    latest = _latest(reviews)
    if _objects(latest):
        return None
    found: User | None = None
    for review in reversed(latest.values()):
        if review.state != "approved" or review.robot:
            continue
        if not github_hooks.just_yes(review.body):
            continue  # 批准时还写了话
        if not github_hooks._same_commit(review.commit.lower(), head.lower()):
            continue
        user = await github_hooks._user_for(session, review.login)
        if (
            user is None
            or review.at is None
            or not gate.may_approve(ask, user.id)
            or await ship.unready(session, top, user.id, {"merge": {**card, "head": head}})
            or not await ship.able(session, ask, "merge", user)
            or await pr_talk.acting(session, top, user.id, review.at)
            or await pr_talk.acting(session, top, None, review.at)
            or await _behind(session, top, review.at)
            or await pr_talk.said_in_task(session, top, review.at, user)
            or await _answered_since(session, top, card, review.at)
            or await _spoke_since(session, top, *parsed, reviews, review.login, review.at)
            or await _moved_since(session, *parsed, review.at)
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
    merges = merge_review.each(ask.get("merge") or {})
    if len(merges) != 1:
        return None
    given = await _approver(session, top, ask, merges[0])
    if given is None:
        return None
    user, commit, asked = *given, child.assignee_user_id
    head = commit[:7]
    child.assignee_user_id = user.id
    child.ask = {**ask, "merge": {**merges[0], "head": commit, "exact": True}}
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
        child.assignee_user_id, child.ask = asked, ask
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
        "next": f"{said}：没有再发卡。只合并，不接着发布："
        "要发布的，合并好之后用发布卡问（照样写 touches_money）。"
        "调用 wait_for 后结束这一轮，合并的结果会交回你",
    }
