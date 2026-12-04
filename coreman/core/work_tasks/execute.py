"""让 AI 员工开工：人派给它的任务等人叫它或定时领取（spec §5.1），验收退回后自动重跑。

开工那一轮写一条合成的入站事件（消息 id `work:<任务 id>:<序号>`，飞书上没有这条消息），
在代表人和这位员工的私聊里说一句开工了，再按任务会话 `work:<编号>` 入队一个 chat 任务。
这一轮以代表人的身份做，worker 里 `work.resolve` 会再核对一遍。
"""

from __future__ import annotations

from typing import Any, Literal

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.api_tasks import WORK_SYNTHETIC_PREFIX
from coreman.core.api_tasks.service import feishu_user_id
from coreman.core.assistants import sealed
from coreman.core.bus import outbox, tasks
from coreman.core.chat.dispatch import work_session_key
from coreman.core.db.models import (
    Bot,
    InboundEvent,
    User,
    UserReached,
    WorkTask,
    WorkTaskRun,
)
from coreman.core.wecom.messages import InboundMessage, Sender, TextPart
from coreman.core.work_tasks import service
from coreman.core.work_tasks.service import WorkTaskError, add_event, clip, name_of, now, usable_bot

# chat：人在对话里叫它；web：人在任务页上点开工（新建、指派时选了现在开工也算）；cron：定时领取；
# rerun：验收退回；comment：停下后人补了话；subtask：上级 AI 员工派的子任务；
# resume：等的子任务都有结果了；handoff：别的员工整件转交过来；
# patrol：平台巡检发现停了（或到了检查的时候），叫牵头的调度员复盘，或调度员叫停了的子任务接着做。
# quota / retry / runtime / credential：外部条件解开后自动接着做（额度恢复、中断后重试、运行节点
# 恢复或升级、人存好了凭证），见 wakeups。
TRIGGERS = (
    "chat",
    "web",
    "cron",
    "rerun",
    "comment",
    "subtask",
    "resume",
    "handoff",
    "patrol",
    "quota",
    "retry",
    "runtime",
    "credential",
)
# 不需要「待领取」状态就能开工的触发方式。
_RESTART = ("rerun", "remark", "resume", "patrol", "quota", "retry", "runtime")


async def start(
    session: AsyncSession,
    row: WorkTask,
    *,
    bot: Bot,
    trigger: str,
    triggered_by: dict[str, Any],
    note: str = "",
    silent: bool = False,
    as_user: User | None = None,
) -> None:
    """排一轮执行员工的对话。`silent`：子任务这样没人在看的一轮，回复不发到任何会话。

    `as_user`：这一轮以他的身份做，不以代表人（问的人答复后交回、以答复人身份推进时用，
    见 flow.resume_parent）；代表人不变。

    回复发到哪：不出声的一轮不发；调度员交来的任务回到原群；其余发到代表人和它的私聊。
    代表人还没和它私聊过时也不出声：结果记在任务上，要他验收、回答时平台照常发卡片给他，
    不用为了开工先去私聊一次。
    """
    if row.origin_ref:
        raise WorkTaskError(409, f"{row.code} 是自动记下的记录，不能领取")
    if row.assignee_bot_id != bot.id:
        raise WorkTaskError(403, f"{row.code} 不是派给「{bot.name}」的任务")
    if trigger in _RESTART:
        if row.status in ("shadow", "done", "cancelled"):
            raise WorkTaskError(409, f"{row.code} 已结束")
    elif not ((row.status == "todo" and row.claimed_at is None) or service.restartable(row)):
        raise WorkTaskError(409, f"{row.code} 已经开工或已结束，不用再领取")
    if row.principal_user_id is None:
        raise WorkTaskError(409, f"{row.code} 没有代表人，没法以谁的身份去做")
    principal = await session.get(User, row.principal_user_id)
    if principal is None or principal.status != "active":
        raise WorkTaskError(409, f"{row.code} 的代表人已停用")
    actor = as_user or principal
    await usable_bot(session, bot.id, actor.id)
    pid = await feishu_user_id(session, actor.id)
    if not pid:
        raise WorkTaskError(409, f"{name_of(actor)}没有飞书身份，没法以他的身份去做")
    if as_user is not None:
        triggered_by = {**triggered_by, "act_as": str(as_user.id), "act_as_name": name_of(as_user)}
    chat_type = "single"
    unreached = False
    if silent:
        chat_id = f"work:{row.code}"
    elif row.dispatcher_bot_id and row.platform == "feishu" and row.chat_id:
        chat_id, chat_type = row.chat_id, "group"
    else:
        reached = await session.get(UserReached, (bot.id, principal.id))
        if reached is None or not reached.platform_chat_id:
            # 没有私聊可回：这一轮不出声，结果只记在任务上（任务页看得到，验收、提问照常发卡片）。
            silent, unreached = True, True
            chat_id = f"work:{row.code}"
        else:
            chat_id = reached.platform_chat_id
    seq = int(
        await session.scalar(
            select(func.count()).select_from(WorkTaskRun).where(WorkTaskRun.work_task_id == row.id)
        )
        or 0
    )
    message_id = f"{WORK_SYNTHETIC_PREFIX}{row.id}:{seq + 1}:{trigger}"
    text = f"开始处理任务 {row.code}：{row.title}" + (f"\n补充：{note}" if note else "")
    message = InboundMessage(
        platform="feishu",
        bot_id=bot.id,
        kind="message",
        chat_type=chat_type,
        chat_id=chat_id,
        sender=Sender(platform_user_id=pid),
        message_id=message_id,
        mentions_bot=True,
        parts=[TextPart(text=text)],
        reply_context={"chat_id": chat_id, "chat_type": chat_type},
    )
    sealed_values = await sealed.seal_values(
        session,
        InboundEvent,
        bot.id,
        {"payload": message.model_dump(mode="json"), "reply_context": message.reply_context},
    )
    event_id = await session.scalar(
        insert(InboundEvent)
        .values(
            bot_id=bot.id,
            platform="feishu",
            platform_msg_id=message_id,
            kind="message",
            chat_type=chat_type,
            chat_id=chat_id,
            sender_platform_user_id=pid,
            sender_open_id=None,
            payload=sealed_values["payload"],
            reply_context=sealed_values["reply_context"],
        )
        .returning(InboundEvent.id)
    )
    if not silent and (row.platform is None or row.chat_id is None):
        row.platform, row.chat_id = "feishu", chat_id
    if row.claimed_at is None:
        row.claimed_at = now()
    row.status, row.ask, row.closed_at = "waiting", None, None
    row.waiting_on = {"kind": "queue", "human_text": f"排队等{bot.name}开始"}
    who = str(triggered_by.get("name") or "")
    line = {
        "chat": f"{who}叫{bot.name}开工，以{who}的身份做",
        "web": f"{who}在任务页叫{bot.name}开工，以{who}的身份做",
        "cron": f"{bot.name}按定时任务领取",
        "rerun": f"交回{bot.name}重做",
        "comment": f"{who}补充后交回{bot.name}接着做",
        "subtask": f"{bot.name}接手",
        "resume": f"等的事都有结果了，{bot.name}接着做",
        "patrol": f"巡检：{bot.name}复盘进度、接着推",
        "quota": f"额度恢复，{bot.name}自动接着做",
        "retry": f"上一轮中断，{bot.name}自动接着做",
        "runtime": f"运行节点可用了，{bot.name}自动接着做",
        "credential": f"{who}存好了凭证，{bot.name}接着做",
        "handoff": f"转交给{bot.name}",
    }.get(trigger, f"{bot.name}开工")
    if as_user is not None:
        line += f"，以{name_of(as_user)}的身份做"
    add_event(
        session,
        row,
        kind="claimed" if trigger != "rerun" else "rerun",
        actor_type="system",
        actor_id=None,
        human_text=line,
        detail={
            "trigger": trigger,
            "triggered_by": triggered_by,
            "note": note,
            # 他还没和这位员工私聊过：回复不发到任何会话，结果看任务页。
            **({"reply": "task_page"} if unreached else {}),
        },
    )
    if chat_type == "single" and not silent:
        await _announce(session, row, bot, chat_id, principal, pid, event_id, line)
    await tasks.enqueue(
        session,
        tasks.NewTask(
            bot_id=bot.id,
            kind="chat",
            user_id=actor.id,
            inbound_event_id=event_id,
            session_key=work_session_key(row.code),
            dedupe_key=f"work:{row.id}:{event_id}",
            payload={
                "work_task_id": row.id,
                "work_note": note,
                "work_trigger": trigger,
                "work_silent": silent,
                "work_triggered_by": triggered_by,
                "bot_key": bot.bot_key,
                "platform_user_id": pid,
                "serialize_session": True,
            },
        ),
    )


async def drive_start(session: AsyncSession, row: WorkTask, user: User) -> None:
    """人在任务页上叫 AI 员工开工或接着做：和在对话里叫它一样，以叫的人的身份做。

    开不了工时抛 `WorkTaskError`（例如他没私聊过这位员工、结果没处回报），任务原样不动。
    """
    bot = await session.get(Bot, row.assignee_bot_id) if row.assignee_bot_id else None
    if bot is None:
        raise WorkTaskError(409, f"{row.code} 没有派给 AI 员工")
    refusal = service.start_refusal(row, user, bot)
    if refusal is not None:
        raise WorkTaskError(403, refusal)
    # 改在保存点外面、失败时自己改回：保存点回滚会让改过的行过期，之后再读要重新加载。
    before = row.principal_user_id
    service.drive(row, user.id)
    try:
        async with session.begin_nested():
            await start(
                session,
                row,
                bot=bot,
                trigger="web",
                triggered_by={"user_id": str(user.id), "name": name_of(user)},
            )
    except WorkTaskError:
        row.principal_user_id = before
        raise


async def start_now(session: AsyncSession, row: WorkTask, user: User) -> str:
    """新建或指派给 AI 员工时选了「现在开工」：能开就开，开不了任务照样留着等人叫。

    返回没开成的原因（开成了是空字符串），并在「经过」里记一笔，人知道为什么还没动。
    """
    if row.assignee_bot_id is None:
        return ""
    try:
        await drive_start(session, row, user)
    except WorkTaskError as exc:
        add_event(
            session,
            row,
            kind="start_failed",
            actor_type="system",
            actor_id=None,
            human_text=f"没能直接开工：{exc.message}",
            detail={"reason": exc.message},
        )
        return exc.message
    return ""


async def _announce(
    session: AsyncSession,
    row: WorkTask,
    bot: Bot,
    chat_id: str,
    principal: User,
    pid: str,
    event_id: int | None,
    line: str,
) -> None:
    """代表人的私聊里说一句开工了：私聊里冒出来的回复要让人知道是哪件事。"""
    await outbox.add(
        session,
        bot_id=bot.id,
        platform="feishu",
        kind="send",
        dedupe_key=f"work-task:{row.id}:{event_id}:trigger",
        target={
            "chat_id": chat_id,
            "recipient_user_id": str(principal.id),
            "recipient_platform_user_id": pid,
        },
        payload={"markdown": clip(f"**{row.code}** {line}：{row.title}", 200)},
    )


async def answer(
    session: AsyncSession,
    row: WorkTask,
    user: User,
    *,
    ask_id: str,
    option: str,
    text: str,
    channel: Literal["web", "feishu"],
) -> None:
    """网页和飞书卡片共用：回答。验收退回、验收时写了自己的话，立刻交回 AI 员工排一轮。"""
    result = await service.answer(
        session, row, user, ask_id=ask_id, option=option, text=text, channel=channel
    )
    # 退回重做，或验收时写了自己的话：都交回 AI 员工接着做（后者按补充的话处理）。
    note = result.rerun_note if result.rerun_note is not None else result.remark_note
    trigger = "rerun" if result.rerun_note is not None else "remark"
    if note is not None and row.assignee_bot_id:
        bot = await session.get(Bot, row.assignee_bot_id)
        if bot is None:
            return
        # 退回重做是人工触发：以退回的人的身份做。改在保存点外面、失败时自己改回：保存点回滚
        # 会让改过的行过期，下面记失败时再读它就要重新加载。
        before = row.principal_user_id
        service.drive(row, user.id)
        try:
            async with session.begin_nested():
                await start(
                    session,
                    row,
                    bot=bot,
                    trigger=trigger,
                    triggered_by={"user_id": str(user.id), "name": name_of(user)},
                    note=note,
                )
        except WorkTaskError as exc:
            # 交不回去（例如代表人没私聊过它）：退回照样生效，改成等人叫它开工。
            row.principal_user_id = before
            row.status, row.claimed_at, row.start_mode = "todo", None, "manual"
            add_event(
                session,
                row,
                kind="rerun_failed",
                actor_type="system",
                actor_id=None,
                human_text=f"没能自动交回{bot.name}重做：{exc.message}",
                detail={"reason": exc.message, "note": note},
            )
    if result.resume_note is not None:
        await resume(session, row, user, result.resume_note)


async def resume(session: AsyncSession, row: WorkTask, user: User, note: str) -> None:
    """AI 员工卡住了等人：人处理好、补了话（评论、回答卡片），交回它接着做，以这个人的身份做。

    交不回去（例如没私聊过它）：话照样记下，任务仍等人，页面提示怎么叫它接着做。
    """
    if row.assignee_bot_id is None or not service.restartable(row):
        return
    bot = await session.get(Bot, row.assignee_bot_id)
    if bot is None:
        return
    # 改在保存点外面、失败时自己改回：保存点回滚会让改过的行过期，之后再读要重新加载。
    before = row.principal_user_id
    service.drive(row, user.id)
    try:
        async with session.begin_nested():
            await start(
                session,
                row,
                bot=bot,
                trigger="comment",
                triggered_by={"user_id": str(user.id), "name": name_of(user)},
                note=note,
                silent=row.requester_bot_id is not None,
            )
    except WorkTaskError:
        row.principal_user_id = before
