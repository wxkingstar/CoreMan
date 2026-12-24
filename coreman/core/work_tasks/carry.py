"""重新问合并、发布时，没有要他再看的变化就沿用上次的同意：不发卡，平台直接接着做。

合并、发布没做成（冲突、检查没过、测试环境还没发完）处理好以后，调度员照常重新问；以前每次都要
放行人再点一次，他看到的和上次一样。现在平台先找他上次的同意，下面几条都满足就沿用：

- 三天内最近一次对它的答复是同意，那张卡后来也没有被取消；他也没有在发布服务那边拒绝、
  或者一直不去确认（见 `ship.void`）。
- 合并：同一个 PR，他同意之后只同步了主干、解决冲突、改了测试和文档（见 `merge_review.delta` 的
  people；轻量通道看 diff 变没变）。评审报告、需求方验收照常要管到当前提交。上次选了「只合并」的，
  沿用时也只合并。
- 发布：同一个仓库、同一个环境，要发的是同一个版本（没指定版本的，是同一次合并），一起上线的改动
  没有变多，也不会变成回滚。各个环境各算各的：同意发 sand 不能用来发 prod。
- 他现在还在职、还能放行，平台能替他做；同一次同意最多沿用 `CARRY_MAX` 次，再做不成就请他看看。

他在群里说过先不合、先不发的平台看不出来：调度员带 `recheck` 照常发卡。
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import timedelta
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import User, WorkTask, WorkTaskEvent
from coreman.core.work_tasks import delivery, gate, merge_review, ship
from coreman.core.work_tasks.service import add_event, name_of, now

CARRY_MAX = 3
KEEP = timedelta(days=3)


@dataclass(frozen=True)
class Given:
    """他上次的同意：谁、在哪张卡上（问题的编号）、选的哪一项、当时卡上的内容。"""

    event_id: int
    code: str
    user: User
    option: str
    card: dict[str, Any]
    # 在合并卡上一起同意发布的：那张合并卡的 PR。
    pr_url: str
    # 从那以后有什么变化，写进经过。
    since: str = ""
    # 那次是在哪张卡上、什么时候、从哪里点的（见 `ship.queue`）。
    agreed: dict[str, str] = field(default_factory=dict)


async def find(session: AsyncSession, root: WorkTask, ask: dict[str, Any]) -> Given | None:
    """这张合并卡、发布卡要问的，他上次同意过、现在还算数的那一次；没有就照常发卡。"""
    action = "merge" if ask.get("merge") else "release"
    card = ask[action]
    if action == "merge":
        given = await _last(
            session,
            root,
            action,
            lambda old: merge_review.same_pr(str(old.get("pr_url") or ""), str(card["pr_url"])),
        )
        since = await _same_change(given.card, card) if given else ""
    else:
        repo = gate.normalize(str(card["repo_url"]))
        given = await _last(
            session,
            root,
            action,
            lambda old: (
                gate.normalize(str(old.get("repo_url") or "")) == repo
                and old.get("env") == card["env"]
            ),
        )
        since = "要发的版本没变" if given and _same_release(root, repo, given, card) else ""
    if given is None or not since:
        return None
    user = given.user
    if user.status != "active" or not ship.permitted(root, ask, user.id):
        return None
    if not await ship.able(session, ask, action, user):
        return None
    if action == "merge" and delivery.acceptance_gap(
        root, user.id, str(card["pr_url"]), str(card.get("head") or ""), bool(card.get("light"))
    ):
        return None
    used = await session.scalar(
        select(func.count())
        .select_from(WorkTaskEvent)
        .where(
            WorkTaskEvent.kind == "ship",
            WorkTaskEvent.agent_detail["carried"].astext == str(given.event_id),
        )
    )
    if int(used or 0) >= CARRY_MAX:
        return None
    return replace(given, since=since)


async def _last(
    session: AsyncSession,
    root: WorkTask,
    action: str,
    same: Callable[[dict[str, Any]], bool],
) -> Given | None:
    """最近一次对它的答复；那次没同意、已经太久、那张卡后来取消了、或他后来在发布服务那边
    拒绝了，就是 None。"""
    rows = await session.execute(
        select(WorkTaskEvent, WorkTask.code, WorkTask.status)
        .join(WorkTask, WorkTask.id == WorkTaskEvent.work_task_id)
        .where(
            or_(WorkTask.root_id == root.id, WorkTask.parent_id == root.id),
            WorkTaskEvent.kind == "answer",
            or_(
                WorkTaskEvent.agent_detail.has_key("merge"),
                WorkTaskEvent.agent_detail.has_key("release"),
            ),
        )
        .order_by(WorkTaskEvent.id.desc())
    )
    for event, code, status in rows:
        detail = event.agent_detail
        for did, card, agreed in ship.answered(detail):
            if did != action or not same(card):
                continue
            if not agreed or status == "cancelled" or now() - event.created_at > KEEP:
                return None
            if await ship.void(session, event):
                return None
            user = await session.get(User, uuid.UUID(str(event.actor_id)))
            if user is None:
                return None
            pr_url = str((detail.get("merge") or {}).get("pr_url") or "")
            clicked = {
                "code": code,
                "at": event.created_at.isoformat(),
                "channel": str(detail.get("channel") or ""),
            }
            return Given(event.id, code, user, str(detail["chosen"]), card, pr_url, agreed=clicked)
    return None


async def _same_change(old: dict[str, Any], card: dict[str, Any]) -> str:
    """他同意之后这个 PR 没有要他再看的变化：返回写进经过的一句；有、或看不出来返回空。"""
    if bool(old.get("light")) != bool(card.get("light")):
        return ""
    if old.get("into") != card.get("into"):
        return ""  # 改了目标分支
    # 一起同意发布的，合并后要发的还得是那个环境。
    if (old.get("release") or {}).get("env") != (card.get("release") or {}).get("env"):
        return ""
    if card.get("light"):
        return "改动没变" if old.get("digest") == card.get("digest") else ""
    before, head = str(old.get("head") or ""), str(card.get("head") or "")
    if not before or not head:
        return ""
    if before == head:
        return "之后没有新提交"
    moved = await merge_review.delta(
        str(card["pr_url"]), before, head, base=str(card.get("base") or ""), people=True
    )
    return f"之后{moved.note}" if moved.ok else ""


def _same_release(root: WorkTask, repo: str, given: Given, card: dict[str, Any]) -> bool:
    """要发的和他同意时一样：同一个版本（没指定版本的，同一次合并），一起上线的改动没有变多。"""
    old = given.card
    if str(old.get("tag") or "") != str(card.get("tag") or ""):
        return False
    if not card.get("tag"):
        merged = ((root.delivery or {}).get("merges") or {}).get(repo) or {}
        same = (
            merge_review.same_pr(given.pr_url, str(merged.get("pr_url") or ""))
            if given.pr_url
            else bool(card.get("merge_sha")) and old.get("merge_sha") == card["merge_sha"]
        )
        if not same:
            return False
    if "rolled_back" in (card.get("plan") or {}):
        return False  # 现在发是回滚：每次都请他看过再定
    seen = _scope(old.get("plan"))
    if seen is None:
        return True  # 他同意时就没列出来
    going = _scope(card.get("plan"))
    return going is not None and going <= seen


def _scope(plan: dict[str, Any] | None) -> set[int] | None:
    """卡上列的一起上线的 PR；没查到、列不全的返回 None。"""
    if not plan or plan.get("error") or plan.get("unknown") or "prs" not in plan:
        return None
    numbers = {int(pr["number"]) for pr in plan["prs"]}
    return numbers if len(numbers) >= int(plan.get("count") or 0) else None


async def proceed(
    session: AsyncSession, row: WorkTask, root: WorkTask, ask: dict[str, Any], given: Given
) -> dict[str, Any]:
    """不发卡，问题子任务直接停在「平台正在做」；返回给调度员的话。"""
    action = "merge" if ask.get("merge") else "release"
    who, basis = name_of(given.user), f"在 {given.code} 上同意过，{given.since}"
    row.ask, row.assignee_user_id = None, given.user.id
    row.summary = f"沿用 {given.code} 的同意"
    await ship.approve(session, root, given.user, ask, action, carried=basis)
    doing = ship.queue(row, given.user, action, {**ask, "id": None}, given.option, given.agreed)
    add_event(
        session,
        row,
        kind="ship",
        actor_type="system",
        actor_id=None,
        human_text=f"{who}{basis}：不用再点，{doing}",
        detail={"carried": given.event_id, action: ask[action]},
    )
    return {
        "skipped": "approved",
        "code": row.code,
        "next": f"{who}{basis}：没有再发卡，{doing}。调用 wait_for 后结束这一轮，"
        "做完会把结果交回你",
    }
