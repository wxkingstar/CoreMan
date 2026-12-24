"""任务回合里的业务系统写操作：谁能确认、确认卡发到哪、发不到时怎么办。

确认卡先走老路：回复在群里的那一轮发到那个群，其余发到他和执行员工的私聊。没和执行员工私聊过、
或私聊发不出去时换个地方（`elsewhere`）：

- 这件事有任务群、他也在群里：由群里的调度员发一张 @ 他的卡，只写摘要（哪个系统、几项、为什么），
  具体内容不在群里说，他在任务页上看全文（`full_text`，只给本人）。
- 否则由发得到他的调度员私聊发完整的卡。

都不行就作废这一批，在经过里写明没送到的真实原因，并原样告诉暂存它的 AI 员工（`undelivered`）。

换地方之后，暂存批次上记着 `card_bot_id`（谁发的这张卡：更新卡片、通知都用它）、`via`（group 或
dm）、`brief`（只写摘要）。权限和执行照旧用执行员工（`InteractionState.bot_id`）的授权。没有这些
键的旧批次按原来的走。
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.api_tasks.service import feishu_user_id
from coreman.core.config import get_settings
from coreman.core.crypto import Cipher
from coreman.core.db.models import (
    WORK_TASK_OPEN,
    Bot,
    InboundEvent,
    InteractionState,
    Task,
    User,
    UserReached,
    WorkTask,
    WorkTaskEvent,
)

GROUP, DM = "group", "dm"
# 经过里记着谁是靠一句补充成为代表人的、他原本没有权限推进这件事。
BORROWED = "borrowed_by"
NOT_HIS = (
    "没有加入确认列表，也没有执行：这一轮以{name}的身份做，但他不是这件事的发起人、代表人、验收人"
    "或负责人，只是在这件事上补了话，不能借这件事改业务系统。告诉他这一步要由有权限推进这件事的人"
    "来说；这些人在群里或任务页说一句，平台就以那个人的身份接着做，再提交这个写操作。"
)
NOWHERE = (
    "没有加入确认列表，也没有执行：确认卡没有地方可以发给{name}（没和你私聊过，不在任务群里，"
    "也没有调度员能私聊到他）。如实说明这个原因，请他先私聊你一句话，再重新提交。"
)
ONLY_HIM = "具体内容不在群里显示，只有本人能在任务页看全文。只有本人能确认，60 分钟内有效。"


async def _root(session: AsyncSession, row: WorkTask) -> WorkTask:
    root = await session.get(WorkTask, row.root_id) if row.root_id else None
    return root or row


async def refused(
    session: AsyncSession, row: WorkTask, user_id: uuid.UUID, payload: dict[str, Any]
) -> bool:
    """他是靠一句补充成为代表人的、原本没有权限推进这件事：不能借它写业务系统。

    查整件事（连同子任务）的经过：他成了代表人之后派出去的子任务、自动接着做的轮次也算。"""
    from coreman.core.work_tasks import gate
    from coreman.core.work_tasks.service import MANAGER_ROLES

    by = payload.get("work_triggered_by") or {}
    asked = payload.get("work_trigger") in ("approved", "try_ai")
    approved = by.get("user_id") if asked else None
    if str(user_id) in (by.get("act_as"), approved):
        # 平台问了他、他答了、点了同意或「交给 AI 试试」，这一轮才以他的身份做：答的时候已经核对过。
        return False
    root = await _root(session, row)
    detail = WorkTaskEvent.agent_detail
    found = await session.scalar(
        select(WorkTaskEvent.id)
        .where(
            WorkTaskEvent.work_task_id.in_(
                select(WorkTask.id).where(or_(WorkTask.id == root.id, WorkTask.root_id == root.id))
            ),
            or_(
                detail[BORROWED].astext == str(user_id),
                detail["triggered_by"][BORROWED].astext == str(user_id),
            ),
        )
        .limit(1)
    )
    if found is None:
        return False
    user = await session.get(User, user_id)
    if user is not None and user.role in MANAGER_ROLES:
        return False
    # 不看代表人：他就是靠补充当上的。
    own = {root.requester_user_id, root.assignee_user_id, root.reviewer_user_id}
    return user_id not in own and str(user_id) not in gate.deciders(root)


async def _acting(
    session: AsyncSession, task: Task, user_id: uuid.UUID
) -> tuple[Bot, InboundEvent, WorkTask | None] | None:
    """这一轮真的以他的身份做事：不是讨论汇总，不是只读排查，也没有换成别人。"""
    payload = task.payload or {}
    if (
        payload.get("work_mode") == "discussion"
        or payload.get("work_readonly")
        or str(task.user_id) != str(user_id)
    ):
        return None
    bot = await session.get(Bot, task.bot_id)
    event = await session.get(InboundEvent, task.inbound_event_id)
    if bot is None or bot.platform != "feishu" or event is None or event.platform != "feishu":
        return None
    return bot, event, await session.get(WorkTask, int(payload["work_task_id"]))


async def may_confirm(session: AsyncSession, task: Task, user_id: uuid.UUID) -> bool:
    """点确认卡的人算不算数：暂存之后这一轮的身份、他的权限没有变。"""
    acting = await _acting(session, task, user_id)
    if acting is None:
        return False
    row = acting[2]
    return row is None or not await refused(session, row, user_id, task.payload or {})


async def where(session: AsyncSession, task: Task, user_id: uuid.UUID) -> dict[str, Any] | None:
    """确认卡发到哪（记在暂存批次上的那几个键）；没有人能确认时返回 None。"""
    acting = await _acting(session, task, user_id)
    if acting is None:
        return None
    bot, event, row = acting
    if row is not None and await refused(session, row, user_id, task.payload or {}):
        return None
    if event.chat_type == "group" and event.chat_id and not event.chat_id.startswith("work:"):
        return {"chat_id": event.chat_id, "chat_type": "group"}
    reached = await session.get(UserReached, (bot.id, user_id), populate_existing=True)
    if reached is not None and reached.platform_chat_id:
        return {"chat_id": reached.platform_chat_id, "chat_type": "single"}
    return await elsewhere(session, row, bot, user_id) if row is not None else None


async def why_not(session: AsyncSession, task: Task, user_id: uuid.UUID) -> str | None:
    """`where` 说不行时给 AI 员工的真实原因；说不出更具体的返回 None。"""
    from coreman.core.work_tasks.service import name_of

    acting = await _acting(session, task, user_id)
    if acting is None or acting[2] is None:
        return None
    name = name_of(await session.get(User, user_id))
    if await refused(session, acting[2], user_id, task.payload or {}):
        return NOT_HIS.format(name=name)
    return NOWHERE.format(name=name)


async def elsewhere(
    session: AsyncSession, row: WorkTask, bot: Bot, user_id: uuid.UUID, *, after: str = ""
) -> dict[str, Any] | None:
    """老路走不通时换哪里：任务群里 @ 他，再是调度员私聊他。`after`：已经试过哪一步。"""
    from coreman.core.work_tasks import cards, progress, reach

    pid = await feishu_user_id(session, user_id)
    if not pid or after == DM:
        return None
    root = await _root(session, row)
    base = {"platform_user_id": pid, "work_code": row.code}
    sent_by = progress.sender_id(root)
    if after != GROUP and progress.group_root(root) and sent_by is not None:
        speaker = await session.get(Bot, sent_by)
        found = (
            await cards.group_mention(session, root, sent_by, user_id)
            if speaker is not None and speaker.enabled
            else None
        )
        if found is not None:
            why = f"做「{row.title}」（{row.code}）时需要"
            if root.id != row.id:
                why += f"，属于「{root.title}」"
            return {
                **base,
                "chat_id": root.chat_id,
                "chat_type": "group",
                "via": GROUP,
                "brief": True,
                "card_bot_id": str(sent_by),
                "mention": found[0],
                "why": why,
                "by": bot.name,
            }
    async for one in reach.dispatchers(session, row):
        # 执行员工自己的私聊已经试过、发不出去；还没试过的，它就是调度员时也能直接发。
        if (after and one.id == bot.id) or await reach.unreached(session, one.id, pid):
            continue
        return {
            **base,
            "chat_type": "single",
            "via": DM,
            "card_bot_id": str(one.id),
            "by": bot.name,
            "preface": f"{bot.name}在做「{row.title}」（{row.code}），下面的操作等你确认。",
        }
    return None


def page_url(meta: dict[str, Any]) -> str:
    from coreman.core.work_tasks.cards import task_url

    return task_url(get_settings().public_base_url, str(meta["work_code"]))


def brief_card(
    state: InteractionState, systems: str, *, warn: bool, trial: int = 0
) -> dict[str, Any]:
    """发在任务群里的确认卡：哪个系统、几项、为什么；不写具体改什么。"""
    from coreman.core.systems_catalog import confirm

    meta = state.state
    count, ref = int(meta["count"]), confirm.card_ref(state)

    def button(label: str, verb: str, kind: str) -> dict[str, Any]:
        value = {"task_id": ref, "event_key": state.kind, "level": f"{verb}:{state.id}"}
        return {
            "tag": "column",
            "width": "auto",
            "elements": [
                {
                    "tag": "button",
                    "text": {"tag": "plain_text", "content": label},
                    "type": kind,
                    "behaviors": [{"type": "callback", "value": value}],
                }
            ],
        }

    lines = [
        f"系统：{confirm._plain(systems)}",
        f"数量：{count} 项写操作",
        f"为什么：{confirm._plain(meta.get('why'), 200)}",
    ]
    if warn:
        lines.append("⚠️ 其中有删除后无法恢复或涉及资金的操作，请先看全文再确认。")
    if trial:
        lines.append(f"确认后先执行前 {trial} 项并暂停，核对无误后再继续其余各项。")
    return {
        "schema": "2.0",
        "task_id": ref,
        "header": {
            "template": "red" if warn else "orange",
            "title": {"tag": "plain_text", "content": f"有 {count} 项写操作等你确认"},
            "subtitle": {
                "tag": "plain_text",
                "content": confirm._plain(f"{meta.get('by')}提交 · {systems}"),
            },
        },
        "body": {
            "elements": [
                {"tag": "markdown", "content": str(meta.get("mention") or "")},
                {"tag": "div", "text": {"tag": "plain_text", "content": "\n".join(lines)}},
                {"tag": "markdown", "content": f"[在任务页看全文]({page_url(meta)})"},
                {
                    "tag": "column_set",
                    "columns": [
                        button("确认", "confirm", "danger" if warn else "primary"),
                        button("取消", "cancel", "default"),
                    ],
                },
                {
                    "tag": "markdown",
                    "content": f"<font color='grey'>{ONLY_HIM}</font>",
                    "text_size": "notation",
                },
            ]
        },
    }


def brief_outcome(progress: list[str]) -> list[str]:
    """摘要卡点过之后写什么：每种结果几项，不写具体是哪些操作。"""
    from coreman.core.systems_catalog.confirm import MARKS, settled

    done = settled(progress)
    return [f"{MARKS[s][0]} {done.count(s)} 项：{MARKS[s][1]}" for s in MARKS if s in done]


async def body(
    session: AsyncSession, cipher: Cipher, state: InteractionState
) -> dict[str, Any] | None:
    """这一批的确认卡：群里的只写摘要，私聊的写全。批量的明细文件没生成时返回 None。"""
    from coreman.core.systems_catalog import batch, confirm

    if state.kind == batch.KIND:
        return await batch.card(session, cipher, state)
    origin = int(state.state["origin_task_id"])
    items = confirm.unseal(cipher, origin, state.state)
    if state.state.get("brief"):
        names = "、".join(dict.fromkeys(str(item["system_name"]) for item in items))
        warn = any(item["risk"] in confirm.WARNINGS for item in items)
        return brief_card(state, names, warn=warn)
    return confirm.card(origin, state.id, items, preface=state.state.get("preface"))


async def _origin(
    session: AsyncSession, state: InteractionState
) -> tuple[Task, WorkTask, Bot, User] | None:
    """暂存这一批的任务回合；不是任务回合返回 None。"""
    origin = await session.get(Task, int(state.state.get("origin_task_id") or 0))
    code = (origin.payload or {}).get("work_task_id") if origin is not None else None
    if origin is None or not code:
        return None
    row = await session.get(WorkTask, int(code), with_for_update=True)
    bot = await session.get(Bot, state.bot_id)
    user = await session.get(User, uuid.UUID(str(state.state["user_id"])))
    if row is None or bot is None or user is None:
        return None
    return origin, row, bot, user


async def undelivered(
    session: AsyncSession, state: InteractionState, reason: str, now: datetime
) -> bool:
    """任务回合的确认卡没送到：换个地方再发；换不了就作废，把真实原因写进经过、告诉 AI 员工。
    不是任务回合的返回 False，按原来的办法处理。`state` 已由调用方锁住。"""
    from coreman.core.systems_catalog import confirm
    from coreman.core.work_tasks.service import add_event, clip, name_of

    found = await _origin(session, state)
    if found is None:
        return False
    origin, row, bot, user = found
    staged = dict(state.state)
    # 老路没送到的，任务群和调度员私聊都还没试过。
    tried = str(staged.get("via") or "worker")
    place = await elsewhere(session, row, bot, user.id, after=tried)
    if place is not None:
        kept = {
            k: v
            for k, v in staged.items()
            if k not in ("chat_id", "brief", "mention", "why", "preface")
        }
        state.state = {**kept, **place}
        card = await body(session, get_settings().build_cipher(), state)
        if card is not None:
            await confirm.send_card(session, state, card, now=now)
            spot = "改到任务群里 @ 他" if place["via"] == GROUP else "改由调度员私聊他"
            line = clip(f"写操作的确认卡没送到{name_of(user)}（{reason}），{spot}")
            add_event(
                session, row, kind="write_card", actor_type="system", actor_id=None, human_text=line
            )
            if (row.waiting_on or {}).get("write_card"):
                row.waiting_on = {
                    **(row.waiting_on or {}),
                    "human_text": f"等{name_of(user)}在确认卡上确认写操作（{spot}），点了才执行",
                }
            return True
    await give_up(session, state, reason, now, found=found)
    return True


async def give_up(
    session: AsyncSession,
    state: InteractionState,
    reason: str,
    now: datetime,
    *,
    found: tuple[Task, WorkTask, Bot, User] | None = None,
) -> bool:
    """确认卡最终没能送到：作废这一批，告诉派活的人，把真实原因交回 AI 员工。"""
    from coreman.core.systems_catalog import confirm
    from coreman.core.work_tasks import progress, reach
    from coreman.core.work_tasks.service import name_of

    found = found or await _origin(session, state)
    if found is None:
        return False
    origin, row, _, user = found
    state.state = {**state.state, "undelivered": True}
    state.status = "cancelled"
    state.expires_at = confirm.keep_until(state) or now
    count, name = state.state.get("count"), name_of(user)
    if (row.waiting_on or {}).get("write_card"):
        # 不再等那张卡：暂停着不叫它的，等它接着推时看到的也是真实情况。
        row.waiting_on = {
            **(row.waiting_on or {}),
            "human_text": f"写操作的确认卡没送到{name}，没有执行",
        }
    await reach.record(
        session,
        row,
        user,
        f"{name}没收到写操作的确认卡：{reason}，{count} 项都没有执行",
        get_settings().public_base_url,
        always=True,
    )
    root = await _root(session, row)
    if (
        row.status not in WORK_TASK_OPEN
        or root.status not in WORK_TASK_OPEN
        or progress.is_paused(row)
        or progress.is_paused(root)
    ):
        return True
    note = (
        f"写操作的确认卡没有送到{name}：{reason}。这 {count} 个写操作没有执行，以后也不会执行，"
        "不要说已经发给他了，也不要说已经完成。如实说明这个原因；"
    ) + (
        "要接着做，先让他能收到（他私聊你一句话，或请管理员把他加进应用的可用范围），再重新提交。"
        if reason == confirm.OUT_OF_SCOPE
        else "要接着做就重新提交，内容太多的分几次。"
    )
    await confirm.resume(session, origin, state, note)
    return True


async def never_sent(session: AsyncSession, state: InteractionState, now: datetime) -> bool:
    """那一轮收尾时进程没了、或发卡出错：卡一直没发出，任务却停在等这张卡。按没送到处理。"""
    found = await _origin(session, state)
    if found is None or not (found[1].waiting_on or {}).get("write_card"):
        return False
    waiting_since = await session.scalar(
        select(WorkTaskEvent.chat_task_id)
        .where(WorkTaskEvent.work_task_id == found[1].id, WorkTaskEvent.kind == "need_confirm")
        .order_by(WorkTaskEvent.id.desc())
        .limit(1)
    )
    if waiting_since != found[0].id:
        return False
    return await give_up(session, state, "平台中途出错，卡没有发出", now, found=found)


async def full_text(
    session: AsyncSession, cipher: Cipher, row: WorkTask, user: User, now: datetime
) -> list[dict[str, Any]]:
    """任务页上给本人看的写操作全文：群里那张卡只有摘要。别人看不到，过了保留期也不再给。"""
    from coreman.core.systems_catalog import batch, confirm

    states = await session.scalars(
        select(InteractionState)
        .where(
            InteractionState.kind.in_((confirm.KIND, batch.KIND)),
            InteractionState.state["work_code"].astext == row.code,
            InteractionState.state["user_id"].astext == str(user.id),
        )
        .order_by(InteractionState.created_at.desc())
    )
    out: list[dict[str, Any]] = []
    for state in states:
        meta, until = state.state, confirm.keep_until(state)
        if until is None or until <= now:
            continue
        if state.kind == batch.KIND:
            names = str(meta["system_name"])
            text = await batch.full_text(session, cipher, state)
        else:
            items = confirm.unseal(cipher, int(meta["origin_task_id"]), meta)
            names = "、".join(dict.fromkeys(str(item["system_name"]) for item in items))
            text = confirm.full_text(items)
        waiting = state.status == "open" and not confirm.lapsed(state, now)
        out.append(
            {
                "id": str(state.id),
                "systems": names,
                "count": int(meta["count"]),
                # 等确认、已处理（确认或取消）、过期。
                "status": "open"
                if waiting
                else "expired"
                if state.status in ("open", "expired")
                else state.status,
                "text": text,
            }
        )
    return out
