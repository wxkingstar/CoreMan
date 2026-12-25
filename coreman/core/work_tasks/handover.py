"""AI 员工牵头的事转交给人：只换个人点这张卡，或者整件事由他负责、AI 停下。

默认只换点卡的人（`CARD`）：改的是当前待答的那张卡问谁，AI 员工继续牵头。选整件事由他负责
（`WHOLE`）的，还没结束的子任务和没答的问题要选停掉还是继续；继续的有了结果私聊告诉他（见
`tell_holder`），他随时可以点「交给 AI 接着做」。

合并卡、发布卡只能换给放行名单里的人；问人的问题不能交给 AI 员工，也不能当成一件事派给别人。
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.api_tasks.service import feishu_user_id
from coreman.core.bus import outbox
from coreman.core.bus import tasks as bus
from coreman.core.chat import background_runs
from coreman.core.chat.dispatch import work_session_key
from coreman.core.db.models import WORK_TASK_OPEN, Bot, Task, User, WorkTask
from coreman.core.work_tasks import (
    cards,
    cascade,
    delivery,
    flow,
    gate,
    progress,
    reach,
    service,
    ship,
    turns,
    view,
)
from coreman.core.work_tasks.service import Assignee, WorkTaskError, clip, human_event, name_of

CARD = "card"
WHOLE = "whole"
STOP = "stop"
KEEP = "keep"
LISTED_MAX = 8


@dataclass
class Below:
    """AI 员工牵头的一件事现在的样子：在等人点的卡（含它自己的），和下面没结束的子任务。"""

    cards: list[WorkTask] = field(default_factory=list)
    questions: list[WorkTask] = field(default_factory=list)
    steps: list[WorkTask] = field(default_factory=list)


async def below(session: AsyncSession, row: WorkTask) -> Below:
    found = Below()
    tree = await view.subtree(session, row)
    found.cards = view.open_asks(tree)
    for child in tree[1:]:
        if child.status in WORK_TASK_OPEN:
            (found.questions if service.asks_him(child) else found.steps).append(child)
    return found


def out(found: Below, names: dict[str, str]) -> dict[str, Any]:
    """给任务页转交时选：有哪几张卡能换人、停下时下面有哪些没结束。"""
    return {
        "cards": [
            {
                "code": row.code,
                "question": service.question_of(row.ask or {}),
                "to": view.actor_out(None, service.ask_to(row), names),
                # 合并卡、发布卡只能换给这些人；None 是没有限制。
                "only": gate.approvers(row.ask) if _ships(row.ask or {}) else None,
            }
            for row in found.cards
        ],
        "steps": [_brief(row, names) for row in found.steps],
        "questions": [_brief(row, names) for row in found.questions],
    }


def _brief(row: WorkTask, names: dict[str, str]) -> dict[str, Any]:
    who = names.get(str(row.assignee_bot_id or row.assignee_user_id or ""), "")
    return {"code": row.code, "title": row.title, "status": row.status, "who": who}


def _listed(rows: list[WorkTask]) -> str:
    shown = "、".join(f"{r.code}「{clip(r.title, 20)}」" for r in rows[:LISTED_MAX])
    return shown + (f" 等 {len(rows)} 件" if len(rows) > LISTED_MAX else "")


def _ships(ask: dict[str, Any]) -> bool:
    return bool(ask.get("merge") or ask.get("release"))


async def lock_below(session: AsyncSession, code: str) -> None:
    """换卡、停掉下面的都会改子任务：先锁它们、再锁这件事（调用方接着锁），和点卡、子任务收尾一样
    由下往上，正好有人在点同一张卡时不会互相等死。"""
    top = await session.scalar(select(WorkTask.id).where(WorkTask.code == code))
    if top is None:
        return
    # 子任务的 id 总比上级大。
    root = select(func.coalesce(WorkTask.root_id, WorkTask.id)).where(WorkTask.id == top)
    await session.execute(
        select(WorkTask.id)
        .where(
            WorkTask.root_id == root.scalar_subquery(),
            WorkTask.id > top,
            WorkTask.status.in_(WORK_TASK_OPEN),
        )
        .order_by(WorkTask.id.desc())
        .with_for_update()
    )


async def hand_over(
    session: AsyncSession,
    row: WorkTask,
    user: User,
    target: Assignee,
    *,
    note: str = "",
    review_required: bool | None = None,
    mode: str | None = None,
    children: str | None = None,
    card: str = "",
    base_url: str = "",
) -> None:
    """任务页、命令行上的「指派 / 转交」。调用方先 `lock_below` 再锁 `row`，在外面收尾 `row`；
    换的是下面子任务的卡时，那一件在这里收尾。

    `mode`：不给时，有待答的卡就只换点卡的人，没有就是整件事。`children`：整件事由他负责时，
    没结束的子任务停掉（stop）还是继续（keep）。`card`：有几张卡在等人时换哪张（任务编号）。
    """
    question = service.asks_him(row)
    if target.kind == "bot":
        if question:
            raise WorkTaskError(409, "这是在问人的问题，不能交给 AI 员工：换个人点，或直接回答")
        await service.assign(session, row, user, target, note=note, review_required=review_required)
        return
    if row.assignee_bot_id is None and not question:
        await service.assign(session, row, user, target, note=note, review_required=review_required)
        return
    service.check_manage(row, user)
    person = await service.active_user(session, target.id)
    found = await below(session, row)
    if question or mode == CARD or (mode is None and found.cards):
        await _pass_card(session, row, user, person, found.cards, card, note, base_url)
        return
    await _take_over(
        session, row, user, target, person, found, children, note, review_required, base_url
    )


def _pick(row: WorkTask, user: User, asked: list[WorkTask], code: str) -> WorkTask:
    if not asked:
        raise WorkTaskError(
            409, "现在没有在等人点的卡：要把整件事交给他，选「整件事由他负责，AI 停下」"
        )
    if code:
        one = next((item for item in asked if item.code == code), None)
        if one is None:
            raise WorkTaskError(422, f"{code} 上没有在等人点的卡，请刷新")
        return one
    if len(asked) == 1:
        return asked[0]
    mine = [item for item in asked if service.ask_to(item) == user.id]
    if len(mine) == 1:
        return mine[0]
    raise WorkTaskError(422, f"有 {len(asked)} 张卡在等人，请选换哪一张：{_listed(asked)}")


async def _pass_card(
    session: AsyncSession,
    row: WorkTask,
    user: User,
    person: User,
    asked: list[WorkTask],
    code: str,
    note: str,
    base_url: str,
) -> None:
    """只换个人点这张卡：问的内容不变，AI 员工继续牵头。"""
    at = _pick(row, user, asked, code)
    picked = (at.ask or {}).get("id")
    # 他可能正好在卡上点了：锁住再看还是不是那个问题，答过的不能又翻出来换人问。
    await session.refresh(at, with_for_update=True)
    ask = at.ask or {}
    if ask.get("id") != picked or at.status not in WORK_TASK_OPEN:
        raise WorkTaskError(409, "这张卡刚刚有人答了或已经变了，请刷新")
    before = service.ask_to(at)
    if before == person.id:
        raise WorkTaskError(409, f"这张卡现在问的就是{name_of(person)}")
    if _ships(ask) and not gate.may_approve(ask, person.id):
        names = [name_of(await session.get(User, uuid.UUID(uid))) for uid in gate.approvers(ask)]
        raise WorkTaskError(
            422,
            "合并卡、发布卡只能换给放行名单里的人"
            + (f"：{'、'.join(names)}" if names else "；这张卡没有登记放行名单，不能换人"),
        )
    if ask.get("merge") and (
        why := await ship.unready(session, await delivery.root_of(session, at), person.id, ask)
    ):
        # 问的是需求负责人时，他点同意同时算验收；换成别人就不算了，那个人点不了。
        raise WorkTaskError(422, f"不能换成{name_of(person)}：他点了也还不能合并，{why}")
    if ask.get("kind") == service.ACCEPT:
        # 派给别人做的那件：换个人做，照平常的转交。
        before_status = at.status
        # 能管整件事就能换（上面核对过）：AI 员工派出去的那件，他多半不是它的发起人、代表人。
        await service.assign(
            session, at, user, Assignee("human", person.id), note=note, managed=True
        )
    else:
        if ask.get("kind") == "approve" and at.assignee_bot_id is not None:
            # 他点了同意，这位员工就以他的身份做：他要用得了。
            await service.usable_bot(session, at.assignee_bot_id, person.id)
        note = clip(note, service.ANSWER_MAX)
        old = name_of(await session.get(User, before)) if before else ""
        before_status = at.status
        at.ask = {
            **ask,
            "id": uuid.uuid4().hex,
            "created_at": datetime.now(UTC).isoformat(),
            "to_user_id": str(person.id),
            "said": f"原来问的是{old}，{name_of(user)}换成请你来点" + (f"：{note}" if note else ""),
        }
        if service.asks_him(at):
            at.assignee_user_id = person.id
        if ask.get("kind") == "review":
            at.reviewer_user_id = person.id
            if at.assignee_bot_id is not None:
                # 换了验收人：自动通过的日子从现在重新算。
                at.ask = {**at.ask, **service.review_times(), "held": ""}
            # 「先放着」是原来那位点的，不跟着换过来。
            at.ask = {k: v for k, v in at.ask.items() if k != "parked"}
        if (at.waiting_on or {}).get("user_id"):
            at.waiting_on = {**(at.waiting_on or {}), "user_id": str(person.id)}
        human_event(
            session,
            at,
            user,
            "card_passed",
            f"{name_of(user)}：这张卡换成{name_of(person)}点" + (f"：{note}" if note else ""),
            {"from": str(before or ""), "to": str(person.id), "note": note},
        )
    if at.id != row.id:
        await session.flush()
        await flow.settle(
            session,
            at,
            before_ask=ask,
            before_status=before_status,
            actor_id=user.id,
            base_url=base_url,
        )


async def _take_over(
    session: AsyncSession,
    row: WorkTask,
    user: User,
    target: Assignee,
    person: User,
    found: Below,
    children: str | None,
    note: str,
    review_required: bool | None,
    base_url: str,
) -> None:
    """整件事由他负责：停掉 AI 员工正在跑的那一轮，下面没结束的照选的停掉或继续。"""
    left = [*found.steps, *found.questions]
    if left and children not in (STOP, KEEP):
        parts = []
        if found.steps:
            parts.append(f"没结束的子任务 {_listed(found.steps)}")
        if found.questions:
            parts.append(f"没答的问题 {_listed(found.questions)}")
        raise WorkTaskError(422, f"{'；'.join(parts)}：先选停掉还是继续")
    lead = await session.get(Bot, row.assignee_bot_id)
    assert lead is not None
    # 停下的几轮没做完，说明留着：他之后交给 AI 接着做时一起交出去。
    await turns.keep_open(session, row, turns.parked(row))
    live = await session.scalars(
        select(Task.id).where(
            Task.bot_id == lead.id,
            Task.session_key == work_session_key(row.code),
            Task.status.in_(bus.OPEN),
        )
    )
    for turn_id in live:
        await bus.request_cancel(session, turn_id, f"整件事转交给{name_of(person)}负责")
    await background_runs.close_for_session(session, lead.id, work_session_key(row.code), "user")
    await service.assign(
        session, row, user, target, note=note, review_required=review_required, resume_by=lead
    )
    if children == STOP:
        await cascade.close_descendants(
            session,
            row,
            actor_type="human",
            actor_id=str(user.id),
            base_url=base_url,
            because=f"{row.code} 改由{name_of(person)}负责，{name_of(user)}选了停掉没结束的",
        )
        # 下面已经停了：卡上不再写「会一并取消」。
        ask = row.ask or {}
        why = service.why_of(ask).replace(service.LEFT_WHY, "").replace(service.LEFT_ON, "")
        row.ask = {**ask, "why": why}


async def tell_holder(
    session: AsyncSession, parent: WorkTask, child: WorkTask, base_url: str
) -> None:
    """整件事已经由人负责、还在继续的子任务有了结果：私聊告诉他，能交回 AI 员工的
    带「交给 AI 接着做」。他自己答的、自己做完的不用再告诉他；他点了同意、平台去合并发布的，
    做没做成他不知道，照样告诉他。"""
    if (
        not base_url
        or parent.assignee_user_id is None
        or parent.status not in service.HELD
        # 合并问题下面的复测：结论由平台接着用，不用告诉放行人每一步。
        or progress.shipping(parent)
    ):
        return
    if parent.assignee_user_id == child.assignee_user_id and not await ship.ended(session, child):
        return
    bot = await cards.sender(session, parent, to=parent.assignee_user_id)
    pid = await feishu_user_id(session, parent.assignee_user_id)
    if bot is None or not pid:
        return
    if child.status in cascade.CLOSED:
        said = await cards.outcome_line(session, child)
    else:
        said = str((child.waiting_on or {}).get("human_text") or "停下来等人")
    mark = child.closed_at or child.updated_at
    await outbox.add(
        session,
        bot_id=bot.id,
        platform="feishu",
        kind="send",
        dedupe_key=f"work-task:{parent.id}:child:{child.id}:{child.status}:{mark.isoformat()}",
        target={"user_id": pid},
        payload={
            "card": cards.child_card(parent, child, said, base_url),
            **reach.mark([parent], parent.assignee_user_id),
        },
    )


async def tell_news(
    session: AsyncSession, row: WorkTask, said: str, key: str, base_url: str
) -> None:
    """由人负责的事上出了要有人处理的情况，没有 AI 员工可叫：私聊告诉他。同一个 `key` 只说一次。"""
    if not base_url or row.assignee_bot_id is not None or row.assignee_user_id is None:
        return
    bot = await cards.sender(session, row, to=row.assignee_user_id)
    pid = await feishu_user_id(session, row.assignee_user_id)
    if bot is None or not pid:
        return
    await outbox.add(
        session,
        bot_id=bot.id,
        platform="feishu",
        kind="send",
        dedupe_key=f"work-task:{row.id}:news:{key}",
        target={"user_id": pid},
        payload={
            "card": cards.result_card(row, said, base_url),
            **reach.mark([row], row.assignee_user_id),
        },
    )
