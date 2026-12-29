"""`InboundMessage` → `inbound_events` + `tasks`：与平台无关的入站落库与入队。

各平台网关只负责把回调归一化成 `InboundMessage`（企微 `normalize_frame`、飞书
`normalize_event`），落库与建任务都走这里。去重靠 `inbound_events (bot_id, platform_msg_id)`
唯一键——平台会重推，重推的那一条连任务都不建。
"""

from __future__ import annotations

import math
import uuid
from typing import Any, Protocol

from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.assistants import sealed
from coreman.core.bus import outbox
from coreman.core.bus.tasks import NewTask, enqueue
from coreman.core.chat import steering, topics
from coreman.core.chat.commands import (
    GATEWAY_COMMANDS,
    asks_progress,
    classify_command,
    is_cancel_word,
)
from coreman.core.db.models import InboundEvent, OutboxItem, Task
from coreman.core.i18n.messages import msg
from coreman.core.logging import get_logger
from coreman.core.timeutils import utcnow
from coreman.core.wecom.messages import InboundMessage, text_of

__all__ = ["InboundBot", "InboundMessage", "enqueue_inbound"]

log = get_logger(__name__)


class InboundBot(Protocol):
    """入队只需要 bot 的这几个字段（企微 runner / 飞书子进程 / 开发注入各有各的快照）。"""

    id: uuid.UUID
    bot_key: str
    welcome_message: str | None
    # 飞书子进程的快照另带 `observe`（群聊旁听开关），其余快照没有，按关闭处理。


def _obj(container: dict[str, Any], key: str) -> dict[str, Any]:
    value = container.get(key)
    return dict(value) if isinstance(value, dict) else {}


async def enqueue_inbound(
    session: AsyncSession, bot: InboundBot, message: InboundMessage, *, lease_generation: int
) -> Task | None:
    """写 `inbound_events`（去重）并按 kind 建任务 / 入欢迎语；重复投递返回 None。

    调用方负责提交；提交之后 `tasks_queued` / `outbox_added` 通知才会发出。
    """
    task = await _ingest(session, bot, message, lease_generation=lease_generation)
    if task is not None:
        # 排障时从平台消息 id 找到入站事件和任务号靠这一行：各平台网关都走这里，只打这一次。
        # 只记 id，不记消息内容和发送人。打在调用方提交之前。
        log.info(
            "inbound_enqueued",
            bot_id=str(bot.id),
            bot_key=bot.bot_key,
            platform=message.platform,
            platform_msg_id=message.message_id,
            inbound_event_id=task.inbound_event_id,
            task_id=task.id,
            kind=task.kind,
            chat_type=message.chat_type,
        )
    return task


async def _ingest(
    session: AsyncSession, bot: InboundBot, message: InboundMessage, *, lease_generation: int
) -> Task | None:
    """`enqueue_inbound` 的落库与分流；建了任务就返回它。"""
    payload = message.model_dump(mode="json")
    stored = await sealed.seal_values(
        session,
        InboundEvent,
        bot.id,
        {"payload": payload, "reply_context": message.reply_context},
    )
    stmt = (
        insert(InboundEvent)
        .values(
            bot_id=bot.id,
            platform=message.platform,
            platform_msg_id=message.message_id,
            kind=message.kind,
            chat_type=message.chat_type,
            chat_id=message.chat_id,
            sender_platform_user_id=message.sender.platform_user_id or None,
            sender_open_id=message.sender.open_id,
            payload=stored["payload"],
            reply_context=stored["reply_context"],
        )
        .on_conflict_do_nothing(index_elements=[InboundEvent.bot_id, InboundEvent.platform_msg_id])
        .returning(InboundEvent.id)
    )
    row = (await session.execute(stmt)).first()
    if row is None:
        # 平台重推：事件、任务、出站都不能再来一遍。
        log.debug("inbound_duplicate", bot_key=bot.bot_key, platform_msg_id=message.message_id)
        return None
    event_id = int(row[0])
    # 群聊旁听（只有飞书子进程的快照带 observe）：每条群消息都记账；没 @ 的到此为止，
    # 由延后的判断任务决定要不要开口。
    if (
        getattr(bot, "observe", False)
        and message.kind == "message"
        and message.chat_type == "group"
    ):
        from coreman.core.chat import group_observe

        routed = await group_observe.note(
            session,
            bot.id,
            message,
            event_id,
            request=await _plain_request(session, bot, message),
        )
        from coreman.core.chat import alert_sources

        source = await alert_sources.match(session, bot.id, message)
        if source is not None:
            return await alert_sources.trigger(
                session, bot.bot_key, source, message, payload, event_id
            )
        if not message.mentions_bot or routed:
            return None
    # Bot receipts are retained for collaboration reconciliation, never human intake.
    if message.sender.sender_type == "bot":
        return None
    if message.kind == "message":
        return await _enqueue_task(session, bot, message, payload, event_id)
    if message.kind == "card_action" and message.card_action:
        # 卡片点击要在平台的回调窗口内更新卡片，所以走快车道，不排在长对话后面。
        return await enqueue(
            session,
            NewTask(
                bot_id=bot.id,
                kind="card_action",
                lane="fast",
                payload={
                    "card_action": message.card_action,
                    "bot_key": bot.bot_key,
                    "platform_user_id": message.sender.platform_user_id,
                    "chat_type": message.chat_type,
                    "chat_id": message.chat_id,
                },
                session_key=message.chat_id,
                inbound_event_id=event_id,
                dedupe_key=f"inbound:{event_id}",
            ),
        )
    if message.kind == "feedback":
        # 点赞/点踩本期只留一条日志：没有任务要建，但运营要能数出来（目前只有企微会回调它）。
        fb = _obj(_obj(_obj(message.raw, "body"), "event"), "feedback_event")
        log.info(
            "wecom_feedback",
            bot_key=bot.bot_key,
            feedback_type=fb.get("type"),
            feedback_id=fb.get("id"),
        )
    if message.kind == "enter_chat" and bot.welcome_message:
        await outbox.add(
            session,
            bot_id=bot.id,
            platform=message.platform,
            kind="welcome",
            dedupe_key=f"welcome:{message.message_id}",
            target={
                "req_id": message.reply_context.get("req_id", ""),
                "chat_id": message.chat_id,
                "message_id": message.reply_context.get("message_id"),
            },
            payload={"text": bot.welcome_message},
            lease_generation=lease_generation,
        )
    return None


async def _plain_request(session: AsyncSession, bot: InboundBot, message: InboundMessage) -> bool:
    """@ 它的这条是不是在交代事情：不是命令或「停止」，也不是同事在回答它的求助。"""
    if not message.mentions_bot or message.sender.sender_type == "bot":
        return False
    text = text_of(message)
    if classify_command(text) is not None or is_cancel_word(text):
        return False
    from coreman.core.chat.human_collaboration import is_helper_reply

    return not await is_helper_reply(
        session, bot.id, message.reply_context, message.sender.platform_user_id
    )


async def _migrating(session: AsyncSession, bot_id: uuid.UUID) -> uuid.UUID | None:
    """员工正在换运行时：返回这次迁移的操作号（提示按它去重），不在迁移中返回 None。"""
    from sqlalchemy import select

    from coreman.core.db.models import Bot

    row = (
        await session.execute(
            select(Bot.workspace_state, Bot.workspace_operation_id).where(Bot.id == bot_id)
        )
    ).one_or_none()
    if row is None or row.workspace_state != "migrating":
        return None
    return row.workspace_operation_id or uuid.UUID(int=0)


async def _switch_seconds(session: AsyncSession, bot_id: uuid.UUID) -> int | None:
    """这次换运行时估计还要多少秒（按 5 秒向上取整）；没有估计、或估的时间已经到了返回 None。"""
    from sqlalchemy import select

    from coreman.core.db.models import Bot

    eta = await session.scalar(
        select(Bot.workspace_eta).where(Bot.id == bot_id, Bot.workspace_state == "migrating")
    )
    if eta is None:
        return None
    left = (eta - utcnow()).total_seconds()
    return None if left <= 0 else max(5, math.ceil(left / 5) * 5)


async def _notice_migrating(
    session: AsyncSession,
    bot: InboundBot,
    message: InboundMessage,
    session_key: str | None,
    migration: uuid.UUID,
) -> None:
    """换运行时期间来的消息：每个会话每次迁移只说一次「换好后自动处理」。估得出还要多久时
    （增量同步的第二遍开始之后）说「预计还要大约 N 秒」：是估计，不是保证。"""
    seconds = await _switch_seconds(session, bot.id)
    text = (
        msg("switch_in_progress")
        if seconds is None
        else msg("switch_in_progress_eta", seconds=seconds)
    )
    target: dict[str, Any] = {"chat_id": message.chat_id}
    payload: dict[str, Any] = {"markdown": text}
    message_id = message.reply_context.get("message_id")
    if message.platform == "feishu" and message_id:
        # 飞书引用回复读的是 text，不读 markdown。
        target["message_id"] = message_id
        payload = {"text": text, "_reply": True}
    await outbox.add(
        session,
        bot_id=bot.id,
        platform=message.platform,
        kind="send",
        dedupe_key=f"migrating:{bot.id}:{migration}:{session_key}",
        target=target,
        payload=payload,
    )


async def _enqueue_task(
    session: AsyncSession,
    bot: InboundBot,
    message: InboundMessage,
    payload: dict[str, Any],
    event_id: int,
) -> Task | None:
    """纯命令走 fast 车道的 command 任务，其余一律 chat。"""
    base: dict[str, Any] = {
        "bot_key": bot.bot_key,
        "platform_user_id": message.sender.platform_user_id,
    }
    command = classify_command(text_of(message))
    # 飞书群话题里的消息归话题自己的会话（命令也是：话题里 /new 只清这个话题）。
    key = topics.key_for(
        message.platform, message.chat_type, message.chat_id, message.reply_context
    )
    if (
        message.platform == "feishu"
        and message.chat_type == "group"
        and message.sender.platform_user_id
        and is_cancel_word(text_of(message))
    ):
        from sqlalchemy import or_, select

        from coreman.core.chat.bot_collaboration import ACTIVE
        from coreman.core.db.models import BotCollaboration, BotCollaborationRoute

        active = await session.scalar(
            select(BotCollaboration.id)
            .join(BotCollaborationRoute)
            .where(
                or_(
                    BotCollaborationRoute.source_bot_id == bot.id,
                    BotCollaborationRoute.target_bot_id == bot.id,
                ),
                BotCollaborationRoute.chat_id == message.chat_id,
                BotCollaboration.origin_platform_user_id == message.sender.platform_user_id,
                BotCollaboration.status.in_(ACTIVE),
            )
            .limit(1)
        )
        if active:
            command = "stop"
    if (
        message.platform == "feishu"
        and message.sender.platform_user_id
        and command is None
        and is_cancel_word(text_of(message))
    ):
        from coreman.core.chat.human_collaboration import active_for_origin

        if await active_for_origin(
            session, bot.id, message.chat_id, message.sender.platform_user_id
        ):
            command = "stop"
    if command in GATEWAY_COMMANDS:
        new = NewTask(
            bot_id=bot.id,
            kind="command",
            lane="fast",
            payload={"command": command, **base},
            session_key=key,
            inbound_event_id=event_id,
            dedupe_key=f"inbound:{event_id}",
        )
    else:
        new = NewTask(
            bot_id=bot.id,
            kind="chat",
            payload={"message": payload, **base},
            session_key=key,
            inbound_event_id=event_id,
            dedupe_key=f"inbound:{event_id}",
        )
    helper_reply = False
    if message.platform == "feishu" and message.chat_type == "group" and new.kind == "chat":
        from coreman.core.chat.human_collaboration import is_helper_reply

        # A colleague answering a platform ask is feedback, not a new request for this group.
        helper_reply = await is_helper_reply(
            session, bot.id, message.reply_context, message.sender.platform_user_id
        )
    if (
        new.kind == "chat"
        and not helper_reply
        and await _told_progress(session, bot, message, str(key), event_id)
    ):
        return None
    if message.platform == "feishu" and message.chat_type == "group" and not helper_reply:
        from coreman.core.chat.bot_collaboration import admit_human

        admission = await admit_human(
            session,
            bot.id,
            message.chat_id,
            message.sender.platform_user_id,
            command=str(new.payload["command"]) if new.kind == "command" else None,
            session_key=key,
        )
        if admission is not None:
            new.payload["serialize_session"] = True
            new.payload["interrupted_previous_task"] = admission.interrupted
    topic_offer = False
    if new.kind == "chat" and not helper_reply and topics.is_topic(key):
        if await topics.release_pending(session, bot.id, key):
            # 卡片没人选，话题里又来了消息：按独立处理，这条排在挂起的那条后面一起做。
            new.payload["serialize_session"] = True
        elif await topics.should_offer(session, bot.id, key):
            # 话题里第一次找它：先挂起，问要不要接着群里的上下文。
            new.payload["topic_hold"] = True
            new.run_after = topics.hold_until()
            topic_offer = True
    migration = (
        await _migrating(session, bot.id) if new.kind == "chat" and not helper_reply else None
    )
    if migration is not None:
        # 等的是换运行时：收尾时不按「等太久」再问一次要不要处理。
        new.payload["queued_migrating"] = True
    background_offer = (
        new.kind == "chat"
        and not helper_reply
        and await _hold_for_background(session, bot, message, new)
    )
    steer = (
        migration is None
        and not topic_offer
        and not new.payload.get("serialize_session")
        and not helper_reply
        and await _steers(session, bot, message, new)
    )
    if steer:
        # 正在做的就是这个人交代的事：选择卡上多给一个「现在就告诉它」，不点就等上一条做完。
        new.payload[steering.STEERABLE_KEY] = True
    if (
        message.chat_type == "group"
        and new.kind == "chat"
        and not helper_reply
        and not background_offer
        and not steer
    ):
        await _queue_behind_others(
            session, bot, message, new, event_id, quiet=migration is not None
        )
    offer = (
        new.kind == "chat"
        and not helper_reply
        and not new.payload.get("serialize_session")
        and await _queue_behind_own(session, bot, message, new)
    )
    if migration is not None and offer:
        # 换运行时期间不发「上一条还在处理」的卡（上一条要么还没开始，要么切换正等它跑完），
        # 也不占发卡的名额；这期间另有一句「换好后自动处理」的提示。
        new.payload.pop("busy_offer", None)
        offer = False
    task = await enqueue(session, new)
    if task is not None and migration is not None:
        await _notice_migrating(session, bot, message, new.session_key, migration)
    if task is not None and offer:
        await _offer_busy_choice(session, bot, message, task.id, event_id, steer=steer)
    elif (
        task is not None
        and migration is None
        and message.platform == "feishu"
        and new.kind == "chat"
        and new.payload.get("serialize_session")
    ):
        await _refresh_busy_choice(session, bot, message, task, event_id)
    if task is not None and background_offer:
        await _offer_background_choice(session, bot, message, task.id, event_id, new)
    if task is not None and topic_offer:
        await outbox.add(
            session,
            bot_id=bot.id,
            platform=message.platform,
            kind="send",
            dedupe_key=f"inbound:{event_id}:topic",
            # 引用这条消息发卡：卡片落在话题里。
            target={"chat_id": message.chat_id, "message_id": message.reply_context["message_id"]},
            payload={"card": topics.offer_card(task.id), "_reply": True},
        )
    return task


async def _told_progress(
    session: AsyncSession, bot: InboundBot, message: InboundMessage, key: str, event_id: int
) -> bool:
    """正在做他交代的事时他问「到哪了」：直接回进度，不排队、不打断、不进模型。"""
    if not asks_progress(text_of(message)) or message.reply_context.get("parent_id"):
        return False
    if any(part.type != "text" for part in message.parts):
        return False
    sender = message.sender.platform_user_id or ""
    if not await steering.working_for(session, bot.id, key, sender):
        return False
    from coreman.core.chat import busy_choice

    view = await busy_choice.progress_snapshot(
        session, bot.id, key, sender, before_task_id=2**63 - 1
    )
    if view is None:
        return False
    target: dict[str, Any] = {"chat_id": message.chat_id}
    # 企微的出站只读 markdown。
    field = "text" if message.platform == "feishu" else "markdown"
    payload: dict[str, Any] = {field: busy_choice.asked_text(view)}
    message_id = message.reply_context.get("message_id")
    if message.platform == "feishu" and message_id:
        target["message_id"] = message_id
        payload["_reply"] = True
    await outbox.add(
        session,
        bot_id=bot.id,
        platform=message.platform,
        kind="send",
        dedupe_key=f"inbound:{event_id}:progress",
        target=target,
        payload=payload,
    )
    return True


async def _steers(
    session: AsyncSession, bot: InboundBot, message: InboundMessage, new: NewTask
) -> bool:
    """这条能不能插进他自己正在跑的那一轮。"""
    context = message.reply_context
    needs = steering.needs([part.model_dump() for part in message.parts], context)
    if new.kind != "chat" or needs is None:
        return False
    key = str(new.session_key)
    sender = message.sender.platform_user_id or ""
    if not await steering.can_join(session, bot.id, key, sender, text_of(message), needs):
        return False
    parent = context.get("parent_id")
    return not parent or await steering.quotes_this_talk(
        session, bot.id, message.chat_id, key, str(parent)
    )


async def _hold_for_background(
    session: AsyncSession, bot: InboundBot, message: InboundMessage, new: NewTask
) -> bool:
    """会话正在后台阶段、这条不是开工那一轮的提问人发的：排队等后台结束；返回要不要发选择卡片。

    进程里带着前一位提问人的凭据，别人的消息不能写进去，另起进程续同一会话又会让会话记录分叉。
    同一个人连发几条只发一张卡。
    """
    from sqlalchemy import select

    from coreman.core.chat import background_runs

    sender = message.sender.platform_user_id or ""
    run = await background_runs.running_for(session, bot.id, str(new.session_key))
    if run is None or not sender or sender == run.owner_platform_user_id:
        return False
    new.payload["serialize_session"] = True
    new.payload["background_hold"] = str(run.id)
    new.payload["background_waited"] = True
    new.run_after = background_runs.hold_until(run)
    offered = await session.scalar(
        select(Task.id)
        .where(
            Task.bot_id == bot.id,
            Task.session_key == new.session_key,
            Task.kind == "chat",
            Task.status == "queued",
            Task.cancel_requested_at.is_(None),
            Task.payload["background_hold"].astext == str(run.id),
            Task.payload["background_offer"].astext == "true",
            Task.payload["platform_user_id"].astext == sender,
        )
        .limit(1)
    )
    if offered is not None:
        return False
    new.payload["background_offer"] = True
    return True


async def _offer_background_choice(
    session: AsyncSession,
    bot: InboundBot,
    message: InboundMessage,
    task_id: int,
    event_id: int,
    new: NewTask,
) -> None:
    from coreman.core.chat import background_runs, busy_choice

    run = await background_runs.running_for(session, bot.id, str(new.session_key))
    count = len(background_runs.running(run.tasks or [])) if run is not None else 0
    target: dict[str, Any] = {"chat_id": message.chat_id}
    payload: dict[str, Any] = {
        "card": busy_choice.background_offer_card(message.platform, task_id, running=count)
    }
    message_id = message.reply_context.get("message_id")
    if message.platform == "feishu" and message_id:
        target["message_id"] = message_id
        payload["_reply"] = True
    await outbox.add(
        session,
        bot_id=bot.id,
        platform=message.platform,
        kind="send",
        dedupe_key=f"inbound:{event_id}:busy",
        target=target,
        payload=payload,
    )


async def _queue_behind_own(
    session: AsyncSession, bot: InboundBot, message: InboundMessage, new: NewTask
) -> bool:
    """同一个人上一条还没做完：这条排在后面，不再直接停掉上一条；返回要不要发选择卡片。

    这个人前面已经有一条在等他选的，就只排队不再发卡：连发几条不刷一串卡片。
    """
    from sqlalchemy import select

    sender = message.sender.platform_user_id or ""
    if not sender:
        return False
    held = await session.scalar(
        select(Task)
        .where(
            Task.bot_id == bot.id,
            Task.session_key == new.session_key,
            Task.kind == "chat",
            Task.status == "queued",
            Task.cancel_requested_at.is_(None),
            Task.payload["stale_hold"].astext == "true",
            Task.payload["platform_user_id"].astext == sender,
        )
        .order_by(Task.id)
        .limit(1)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if held is not None:
        # 在等确认时又发了新消息：算回答了，和等着的那些合在一起马上处理。
        from coreman.core.bus.tasks import release_hold

        await release_hold(session, held)
        new.payload["serialize_session"] = True
        return False
    own = (
        select(Task.id)
        .where(
            Task.bot_id == bot.id,
            Task.session_key == new.session_key,
            Task.kind == "chat",
            Task.status.in_(("queued", "claimed", "running")),
            Task.cancel_requested_at.is_(None),
            Task.payload["origin"].astext.is_distinct_from("observe"),
            Task.payload["platform_user_id"].astext == sender,
        )
        .limit(1)
    )
    if await session.scalar(own) is None:
        return False
    new.payload["serialize_session"] = True
    waiting = await session.scalar(
        own.where(Task.status == "queued", Task.payload["busy_offer"].astext == "true")
    )
    if waiting is not None:
        return False
    new.payload["busy_offer"] = True
    return True


async def _offer_busy_choice(
    session: AsyncSession,
    bot: InboundBot,
    message: InboundMessage,
    task_id: int,
    event_id: int,
    *,
    steer: bool,
) -> None:
    from coreman.core.chat import busy_choice

    target: dict[str, Any] = {"chat_id": message.chat_id}
    progress = await busy_choice.progress_of(
        session,
        bot.id,
        message.chat_id,
        message.sender.platform_user_id or "",
        before_task_id=task_id,
        min_running=60,
        markdown=message.platform == "feishu",
    )
    payload: dict[str, Any] = {
        "card": busy_choice.offer_card(message.platform, task_id, progress=progress, steer=steer)
    }
    message_id = message.reply_context.get("message_id")
    if message.platform == "feishu" and message_id:
        # 引用这条消息发卡：群里一眼看出问的是哪一条。
        target["message_id"] = message_id
        payload["_reply"] = True
    await outbox.add(
        session,
        bot_id=bot.id,
        platform=message.platform,
        kind="send",
        dedupe_key=f"inbound:{event_id}:busy",
        target=target,
        payload=payload,
    )


async def _refresh_busy_choice(
    session: AsyncSession, bot: InboundBot, message: InboundMessage, task: Task, event_id: int
) -> None:
    """这个人已经有一张「上一条还在处理」的卡，又接着发：不再发新卡，把那张卡换成此刻的状态。

    写上一条跑了多久、停在哪一步、前面还有几条，按钮照旧（点过「等它做完」的也重新给出「停下」）。
    只有飞书能随时改已经发出的卡；企微的卡只能在点击的回调里改。
    """
    from sqlalchemy import func, select

    from coreman.core.bus import tasks
    from coreman.core.chat import busy_choice

    sender = message.sender.platform_user_id or ""
    in_line = (
        Task.bot_id == bot.id,
        Task.session_key == task.session_key,
        Task.kind == "chat",
        Task.cancel_requested_at.is_(None),
        Task.id < task.id,
    )
    offered = await session.scalar(
        select(Task.id)
        .where(
            *in_line,
            Task.status == "queued",
            Task.payload["busy_offer"].astext == "true",
            Task.payload["platform_user_id"].astext == sender,
        )
        .order_by(Task.id.desc())
        .limit(1)
    )
    if offered is None:
        return
    card_id = busy_choice.card_task_id(offered)
    message_id = await session.scalar(
        select(OutboxItem.payload["_feishu_message_id"].astext)
        .where(
            OutboxItem.bot_id == bot.id,
            OutboxItem.kind == "send",
            OutboxItem.status == "sent",
            OutboxItem.payload["card"]["task_id"].astext == card_id,
        )
        .order_by(OutboxItem.id)
        .limit(1)
    )
    view = await busy_choice.progress_snapshot(
        session, bot.id, str(task.session_key), sender, before_task_id=offered
    )
    if not message_id or view is None:
        # 卡还没发出去（马上就到，内容是新的），或者上一条已经做完、正被停下：不改。
        return
    ahead = await session.scalar(
        select(func.count()).select_from(Task).where(*in_line, Task.status.in_(tasks.OPEN))
    )
    progress = busy_choice.view_text(view, markdown=True)
    progress += "\n" + msg("busy_refresh_ahead", n=ahead)
    steer = await steering.can_offer(session, bot.id, str(task.session_key), sender)
    await outbox.add(
        session,
        bot_id=bot.id,
        platform="feishu",
        kind="card_update",
        dedupe_key=f"inbound:{event_id}:busy_refresh",
        target={"message_id": message_id, "chat_id": message.chat_id, "task_id": card_id},
        payload={"card": busy_choice.offer_card("feishu", offered, progress=progress, steer=steer)},
    )


async def _queue_behind_others(
    session: AsyncSession,
    bot: InboundBot,
    message: InboundMessage,
    new: NewTask,
    event_id: int,
    *,
    quiet: bool = False,
) -> None:
    """群里同一个机器人只有一条会话：别人交代的事还没做完时，这条排在后面，不打断它。

    同一个人接着发的消息见 `_queue_behind_own`；主动插话不算（谁 @ 它都让给谁）。
    飞书上引用这条消息回一句「先做完手上的再处理」，免得对方以为没人理。
    """
    from sqlalchemy import select

    sender = message.sender.platform_user_id or ""
    others = await session.scalar(
        select(Task.id)
        .where(
            Task.bot_id == bot.id,
            Task.session_key == new.session_key,
            Task.kind == "chat",
            Task.status.in_(("queued", "claimed", "running")),
            Task.cancel_requested_at.is_(None),
            Task.payload["origin"].astext.is_distinct_from("observe"),
            Task.payload["platform_user_id"].astext.is_distinct_from(sender),
            # 等后台阶段结束的消息不算：开工那一轮的提问人接着发的要能马上写进进程。
            Task.payload["background_hold"].astext.is_(None),
        )
        .limit(1)
    )
    if others is None:
        return
    new.payload["serialize_session"] = True
    message_id = message.reply_context.get("message_id")
    # 换运行时期间另有一句提示，这句「先做完手上的」不再发。
    if not quiet and message.platform == "feishu" and message_id:
        await outbox.add(
            session,
            bot_id=bot.id,
            platform="feishu",
            kind="send",
            dedupe_key=f"inbound:{event_id}:queued",
            target={"chat_id": message.chat_id, "message_id": message_id},
            payload={"text": msg("group_queued"), "_reply": True},
        )
