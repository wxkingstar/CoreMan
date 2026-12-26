"""任务卡片私聊发不出去、因为发卡的员工对这个人不可见：换调度员补发，再不行就说出来。

飞书的应用有可用范围，执行员工、调度员的范围常常不一样：同一个人这个员工发不到，另一个能发到。
发卡时在出站记录里带一个记号（`MARK`），网关拒收后由调度循环捡起来（`tick`）：

- 用这件事牵头的调度员、没有就用默认的调度员，把同一张卡补发一次。按钮回调和之后更新卡片都按
  发出它的员工走，不用另外处理。
- 补发也不行：在经过里记一条谁没收到、为什么，并告诉派活的人；AI 员工派的交给它的上级 AI，
  整件事已经由人负责的告诉那个人。
  同一件事同一个人只说一次。

只认「对他不可见」这一种原因；网络、限流照旧由出站箱自己重试。没有记号的旧记录不管。
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Iterable
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.api_tasks.service import feishu_user_id
from coreman.core.assistants.records import is_assistant
from coreman.core.bus import outbox
from coreman.core.db.models import (
    WORK_TASK_OPEN,
    Bot,
    OutboxItem,
    Setting,
    User,
    WorkTask,
    WorkTaskEvent,
)
from coreman.core.logging import failure_fields, get_logger
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks.service import (
    WorkTaskError,
    add_event,
    bot_subtask,
    clip,
    name_of,
    owner_of,
)

NOTIFIER_SETTING = "work_task_notifier_bot_id"
# 出站记录里的记号：{tasks, user_id, ask_id, tell, remind}；补发的那条带 resent，处理过的带 done。
MARK = "_reach"
# 补发那条的幂等键后缀：同一张卡只补一次。
RESENT = ":resent"
EVENT = "card_unreached"
# 飞书 230013：应用对这个用户不可用（不在可用范围里）。`last_error` 是 `Feishu <码>: …`。
NOT_VISIBLE = "Feishu 230013"
# 只看最近的：再早的事情多半已经过去了，翻出来重发反而打扰。
WINDOW = timedelta(days=3)
BATCH = 50
# 给他发卡先用谁，只看这几天的成败：发成功的出站记录只留 7 天，看得更早会只剩失败的那一半。
RECENT = timedelta(days=7)
log = get_logger(__name__)


class _Busy(Exception):
    """上级 AI 这一轮还没停，说了它也听不到；或停着等人点卡、等额度：等能叫它的时候再说。"""


def mark(
    rows: Iterable[WorkTask],
    user_id: uuid.UUID,
    *,
    ask_id: str = "",
    tell: bool = True,
    remind: bool = False,
) -> dict[str, Any]:
    """发任务卡时放进出站内容里的记号。`ask_id`：这张卡问的是哪个问题，答过了就不再补发。
    `tell`：补发也不行时要不要告诉派活的人（完成、取消这类只是知会的不用）。
    `remind`：只是催一下的（每日汇总、截止提醒），群里的进展卡上看得到的那几件没送到也不要紧。"""
    return {
        MARK: {
            "tasks": [row.id for row in rows],
            "user_id": str(user_id),
            **({"ask_id": ask_id} if ask_id else {}),
            **({"tell": True} if tell else {}),
            **({"remind": True} if remind else {}),
        }
    }


def _invisible() -> Any:
    return OutboxItem.last_error.startswith(NOT_VISIBLE)


async def unreached(session: AsyncSession, bot_id: uuid.UUID, pid: str) -> bool:
    """这个员工最近一次私聊他，是不是因为对他不可见没发出去（之后又发成过的不算）。"""
    to_him = (
        OutboxItem.bot_id == bot_id,
        OutboxItem.target["user_id"].astext == pid,
        OutboxItem.created_at >= utcnow() - RECENT,
    )
    failed = await session.scalar(
        select(func.max(OutboxItem.id)).where(*to_him, OutboxItem.status == "failed", _invisible())
    )
    if failed is None:
        return False
    since = await session.scalar(
        select(func.count())
        .select_from(OutboxItem)
        .where(*to_him, OutboxItem.status == "sent", OutboxItem.id > failed)
    )
    return not since


async def dispatchers(session: AsyncSession, row: WorkTask) -> AsyncIterator[Bot]:
    """补发找谁，按先后：这件事牵头的调度员、系统设置里的任务通知员工、别的在用的调度员。"""
    root = await session.get(WorkTask, row.root_id) if row.root_id else row
    ids = [one.dispatcher_bot_id for one in (row, root) if one is not None]
    setting = await session.get(Setting, NOTIFIER_SETTING)
    if setting is not None and setting.value:
        try:
            ids.append(uuid.UUID(str(setting.value)))
        except ValueError:
            pass
    ids += await session.scalars(
        select(Bot.id)
        .where(Bot.enabled, Bot.platform == "feishu", Bot.group_role == "dispatcher")
        .order_by(Bot.created_at)
    )
    for bot_id in dict.fromkeys(ids):
        bot = await session.get(Bot, bot_id) if bot_id else None
        if bot is not None and bot.enabled and bot.platform == "feishu" and not is_assistant(bot):
            yield bot


async def pick(session: AsyncSession, row: WorkTask, found: list[Bot], pid: str) -> Bot:
    """给他发卡用谁：原来的候选里第一个发得到他的，都发不到就看调度员。

    谁都发不到时还用原来那个：发出去失败了，才走得到「说一声他没收到」那一步。"""
    for bot in found:
        if not await unreached(session, bot.id, pid):
            return bot
    async for bot in dispatchers(session, row):
        if not await unreached(session, bot.id, pid):
            return bot
    return found[0]


async def tick(session: AsyncSession, now: datetime, base_url: str) -> int:
    """处理没送到的任务卡，返回处理了几张。"""
    marker = OutboxItem.payload[MARK]
    items = list(
        await session.scalars(
            select(OutboxItem)
            .where(
                OutboxItem.status == "failed",
                OutboxItem.kind == "send",
                OutboxItem.created_at >= now - WINDOW,
                OutboxItem.payload.has_key(MARK),
                ~marker.has_key("done"),
                # 补发的那条不管什么原因没成，都算没送到。
                or_(_invisible(), marker.has_key("resent")),
            )
            .order_by(OutboxItem.id)
            .limit(BATCH)
            .with_for_update(skip_locked=True)
        )
    )
    done = 0
    for item in items:
        item_id = item.id
        try:
            async with session.begin_nested():
                await _settle(session, item, base_url)
            done += 1
        except _Busy:
            continue
        except Exception as exc:  # noqa: BLE001 一张出错不拖累别的；下一轮再来
            log.warning("work_task_card_unreached_failed", item_id=item_id, **failure_fields(exc))
    return done


async def _settle(session: AsyncSession, item: OutboxItem, base_url: str) -> None:
    from coreman.core.work_tasks import progress

    marker = dict(item.payload[MARK])
    item.payload = {**item.payload, MARK: {**marker, "done": True}}
    user = await session.get(User, uuid.UUID(str(marker["user_id"])))
    rows = []
    for task_id in marker["tasks"]:
        row = await session.get(WorkTask, int(task_id), with_for_update=True)
        if row is not None and _current(row, marker):
            rows.append(row)
    if user is None or not rows:
        return
    tried = await session.get(Bot, item.bot_id)
    if not marker.get("resent"):
        pid = str(item.target["user_id"])
        async for bot in dispatchers(session, rows[0]):
            if bot.id == item.bot_id or await unreached(session, bot.id, pid):
                continue
            await outbox.add(
                session,
                bot_id=bot.id,
                platform="feishu",
                kind="send",
                dedupe_key=item.dedupe_key + RESENT,
                target=dict(item.target),
                payload={
                    **{k: item.payload[k] for k in ("card", "_fallback") if k in item.payload},
                    MARK: {**marker, "resent": tried.name if tried else ""},
                },
            )
            return
    names = [str(marker.get("resent") or ""), tried.name if tried else ""]
    line = clip(f"{name_of(user)}没收到这张卡：{_reason([n for n in names if n])}")
    for row in rows:
        if marker.get("remind") and await progress.shows_ask(session, row, user.id):
            # 他在群里看得到、点得了：说他没收到，牵头的 AI 员工会白白换人。
            continue
        await record(session, row, user, line, base_url, tell=bool(marker.get("tell")))


def _current(row: WorkTask, marker: dict[str, Any]) -> bool:
    """这张卡还有没有用：问的问题没变、事情没结束。知会完成、取消的总要发到。"""
    if marker.get("ask_id"):
        return bool((row.ask or {}).get("id") == marker["ask_id"])
    return not marker.get("tell") or row.status in WORK_TASK_OPEN


def _reason(names: list[str]) -> str:
    them = "、".join(dict.fromkeys(names)) or "发卡的员工"
    return f"{them}没法私聊他，他不在应用的可用范围里"


async def record(
    session: AsyncSession,
    row: WorkTask,
    user: User,
    line: str,
    base_url: str,
    *,
    tell: bool = True,
    always: bool = False,
) -> None:
    """在经过里记谁没收到、为什么，并告诉派活的人。同一件事同一个人只说一次：提出人按整件事算
    （连同子任务），上级 AI 按它派出去的每一件算——不说它就一直等一个不会来的回答。

    `always`：写操作的确认卡没送到，那几项已经作废：每次都要记；上级 AI 等的是这件事的结果，
    由做这件事的员工交代，不单独叫醒它。
    """
    about = (
        WorkTaskEvent.kind == EVENT,
        WorkTaskEvent.agent_detail["user_id"].astext == str(user.id),
    )
    seen = await session.scalar(
        select(WorkTaskEvent.id).where(WorkTaskEvent.work_task_id == row.id, *about).limit(1)
    )
    parent = await session.get(WorkTask, row.parent_id) if bot_subtask(row) else None
    whom, owner = "owner", None
    if parent is None:
        owner = await owner_of(session, row)
    elif parent.assignee_bot_id is not None:
        whom = "ai"
    else:
        # 整件事已经转交给人负责：没有上级 AI 可以换人，告诉负责的人；没收到的就是他时找提出人。
        whom, owner = "holder", await _holder(session, parent, user)
    top = row.root_id or row.id
    family = select(WorkTask.id).where(or_(WorkTask.id == top, WorkTask.root_id == top))
    told = await session.scalar(
        select(WorkTaskEvent.id)
        .where(
            WorkTaskEvent.work_task_id.in_([row.id] if whom == "ai" else family),
            *about,
            WorkTaskEvent.agent_detail["told"].astext == whom,
        )
        .limit(1)
    )
    tell = tell and told is None and not (always and whom == "ai")
    if tell and whom == "ai":
        tell = await _tell_ai(session, row, line)
    elif tell:
        tell = await _tell_owner(session, row, user, owner, line, base_url)
    # 没有真的告诉到人的不能记成说过了：下次还要再说。
    if seen is not None and not tell and not always:
        return
    add_event(
        session,
        row,
        kind=EVENT,
        actor_type="system",
        actor_id=None,
        human_text=line,
        detail={"user_id": str(user.id), "told": whom if tell else ""},
    )


async def _holder(session: AsyncSession, parent: WorkTask, user: User) -> User | None:
    held = (
        await session.get(User, parent.assignee_user_id)
        if parent.assignee_user_id and parent.assignee_user_id != user.id
        else None
    )
    if held is not None and held.status == "active":
        return held
    return await owner_of(session, parent)


async def _tell_owner(
    session: AsyncSession, row: WorkTask, user: User, owner: User | None, line: str, base_url: str
) -> bool:
    """私聊告诉派活的人（整件事由人负责的，是负责的人）；没有人可告诉返回 False。"""
    from coreman.core.work_tasks import cards

    pid = await feishu_user_id(session, owner.id) if owner is not None else None
    if owner is None or owner.id == user.id or not pid:
        return False
    bot = await cards.sender(session, row, origin_first=True, to=owner.id)
    if bot is None:
        return False
    text = f"{line}。请换个人做，或请管理员把他加进这几个员工的飞书可用范围后再发一次。"
    # 这一条不带记号：发不到就算了，不再为它补发、再告诉别人。
    await outbox.add(
        session,
        bot_id=bot.id,
        platform="feishu",
        kind="send",
        dedupe_key=f"work-task:{row.id}:unreached:{user.id}",
        target={"user_id": pid},
        payload={"card": cards.result_card(row, text, base_url)},
    )
    return True


async def _tell_ai(session: AsyncSession, row: WorkTask, line: str) -> bool:
    """AI 员工派出去的：交回在等它的上级 AI，由它换人或另想办法；没有上级可说的返回 False。

    它暂停着、自己的卡让它叫不起来（见 waits.closed_to_others）、或交不回去时不叫醒，只记进它的
    经过，下一轮看得到。"""
    from coreman.core.work_tasks import execute, progress, results, waits

    # 前面没加锁读过它：锁住重读，人刚点了暂停、取消的以他为准。重读会丢掉没写回的改动，先写回。
    await session.flush()
    parent = await session.get(
        WorkTask, row.parent_id, with_for_update=True, populate_existing=True
    )
    root = (
        await session.get(WorkTask, row.root_id, populate_existing=True) if row.root_id else parent
    )
    if parent is None or parent.assignee_bot_id is None or parent.status not in WORK_TASK_OPEN:
        return False
    paused = progress.is_paused(parent) or (root is not None and progress.is_paused(root))
    if not paused and (
        results.on_hold(parent)
        or (
            not execute.busy_lead(parent)
            and (parent.status == "in_progress" or (parent.waiting_on or {}).get("kind") == "queue")
        )
    ):
        raise _Busy
    bot = await session.get(Bot, parent.assignee_bot_id)
    if bot is None:
        return False
    asked = str((row.ask or {}).get("question") or row.title)
    note = (
        f"子任务 {row.code}「{row.title}」：{line}。卡上写的是：{clip(asked, 200)}\n"
        "他看不到这件事，也不会回答，不要当作已经通知到他。能换人就换个合适的人；只能是他的，"
        "请提出人转告他，或请管理员把他加进应用的可用范围。"
    )
    if not paused and not waits.closed_to_others(parent):
        try:
            async with session.begin_nested():
                await execute.start(
                    session,
                    parent,
                    bot=bot,
                    trigger="child_comment",
                    triggered_by={"child": row.code},
                    note=note,
                    silent=parent.requester_bot_id is not None or progress.group_root(parent),
                    wake=True,
                )
            return True
        except WorkTaskError as exc:
            log.info("work_task_card_unreached_not_woken", code=parent.code, reason=exc.message)
    add_event(
        session,
        parent,
        kind=EVENT,
        actor_type="system",
        actor_id=None,
        human_text=f"{row.code}：{line}",
        detail={"note": note},
    )
    return True
