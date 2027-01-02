"""command 任务处理器（reset / stop）。"""

from __future__ import annotations

import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.bus import outbox, tasks
from coreman.core.chat import interactions, sessions, stream_stop, switch_notice, topics
from coreman.core.chat.announcements import find_announcement
from coreman.core.chat.identity import resolve_feishu_event_speaker, resolve_speaker
from coreman.core.cloud_proxy.resume import RESUME_KIND as APPROVAL_RESUME_KIND
from coreman.core.db.models import Bot, BotAllowedUser, InboundEvent, Task
from coreman.core.i18n.messages import msg
from coreman.core.personal_credentials.service import RESUME_KIND
from coreman.runtime.worker.context import TaskContext
from coreman.runtime.worker.replies import load_inbound, reply_once


async def _speaker_id(
    session: AsyncSession, ctx: TaskContext, bot: Bot | None, platform_user_id: str
) -> str | None:
    """快车道也要先把发言者解析成明文 userid，再拿去清待答状态。

    待答状态的 scope 一律按 `resolve_speaker` 的结果建（`ChatTaskHandler._intake` 就是这么
    建的）。这里若直接用 payload 里的原始 id，同一个人走快车道 reset 与走整条流水线时会
    落在两个 scope 上——密文 open_userid 的用户就永远清不掉自己的待答状态。
    """
    if not platform_user_id or bot is None:
        return platform_user_id or None
    speaker = await resolve_speaker(
        session,
        platform=bot.platform,
        platform_user_id=platform_user_id,
        resolver=ctx.openuserid,
    )
    return speaker.platform_user_id or platform_user_id


async def _clear_states(
    session: AsyncSession, bot_id: uuid.UUID, session_key: str, platform_user_id: str | None
) -> int:
    """reset/stop 都作废待答状态：否则下一条输入会被吞成上一题的答案。"""
    closed = 0
    if platform_user_id:
        from sqlalchemy import or_, select

        from coreman.core.chat.bot_collaboration import ACTIVE, close
        from coreman.core.db.models import BotCollaboration, BotCollaborationRoute

        rows = list(
            await session.scalars(
                select(BotCollaboration)
                .join(BotCollaborationRoute)
                .where(
                    or_(
                        BotCollaborationRoute.source_bot_id == bot_id,
                        BotCollaborationRoute.target_bot_id == bot_id,
                    ),
                    BotCollaborationRoute.chat_id == topics.chat_of(session_key),
                    topics.same_conversation(BotCollaboration.source_session_key, session_key),
                    or_(
                        BotCollaborationRoute.source_bot_id == bot_id,
                        BotCollaboration.origin_platform_user_id == platform_user_id,
                    ),
                    BotCollaboration.status.in_(ACTIVE),
                )
                .with_for_update(of=BotCollaboration)
            )
        )
        closed = len(rows)
        for row in rows:
            await close(session, row, "cancelled", "原始用户停止了协作")
        await interactions.clear_for_speaker(
            session, bot_id=bot_id, platform_user_id=platform_user_id
        )
    await interactions.clear_for_session(session, bot_id=bot_id, session_key=session_key)
    return closed


async def do_reset(
    session: AsyncSession,
    ctx: TaskContext,
    bot_id: uuid.UUID,
    session_key: str,
    platform_user_id: str | None = None,
) -> str:
    from coreman.core.chat import background_runs

    try:
        # 放在保存点里：出错时只撤回清理这几步，外层事务还能把「没有重置」这句回执写出去。
        async with session.begin_nested():
            await _clear_states(session, bot_id, session_key, platform_user_id)
            # 后台阶段先关掉：进程还在续这个会话，清掉之后的新消息要起新进程。
            await background_runs.close_for_session(session, bot_id, session_key, "reset")
            await sessions.clear(session, bot_id, session_key)
            # 排着的审批续接要回的是被清掉的那个会话，留着只会在空会话里跑
            for t in await tasks.open_for_session(
                session, bot_id, session_key, APPROVAL_RESUME_KIND
            ):
                await tasks.request_cancel(session, t.id, "user_reset")
    except Exception:  # noqa: BLE001
        ctx.log.warning("session_reset_failed")
        return msg("session_reset_failed", ctx.locale)
    return msg("session_reset_ok", ctx.locale)


async def new_session_reply(
    session: AsyncSession,
    ctx: TaskContext,
    *,
    bot: Bot | None,
    inbound: InboundEvent,
    chat_type: str,
    text: str,
) -> bool:
    """飞书重置成功后的回执：私聊是「新会话」分割线并清屏，群里是一张灰色的分隔小卡片。

    由网关出站发送（飞书的系统消息只能发到私聊）；分割线发不出时网关改回文字回执 `text`。
    不是飞书或重置失败返回假，调用方照旧回文字。
    """
    if bot is None or bot.platform != "feishu" or text != msg("session_reset_ok", ctx.locale):
        return False
    await outbox.add(
        session,
        bot_id=bot.id,
        platform="feishu",
        kind="send",
        dedupe_key=f"new-session:{ctx.task.id}",
        target={"chat_id": inbound.chat_id, "message_id": inbound.reply_context.get("message_id")},
        payload={
            "_new_session": {
                "single": chat_type == "single",
                "label": msg("new_session_divider", ctx.locale),
                "hint": msg("new_session_hint", ctx.locale),
            },
            "text": text,
        },
    )
    return True


async def do_stop(
    session: AsyncSession,
    ctx: TaskContext,
    bot_id: uuid.UUID,
    session_key: str,
    platform_user_id: str | None = None,
    *,
    group: bool = False,
) -> str:
    """群里（`group`）只停发话人自己停得掉的，口径同卡片上的「停止」按钮：对话任务只认提问人，
    后台阶段认提问人与员工管理员；别人交代的、平台自己排的照样做完。私聊停掉会话里的全部。"""
    stopped = await _clear_states(session, bot_id, session_key, platform_user_id)
    # Ingress may have already cancelled the running collaboration before the fast lane runs.
    stopped += int(bool(ctx.task.payload.get("interrupted_previous_task")))
    from coreman.core.chat.human_collaboration import stop_for

    # Questions waiting on colleagues belong to whoever asked; others cannot withdraw them.
    if platform_user_id:
        stopped += await stop_for(session, bot_id, session_key, platform_user_id)
    # 发话人的两种 id 都认：对话任务记的是网关给的原始 id，续接任务记的是解析后的明文 id。
    speaker_ids = {str(ctx.task.payload.get("platform_user_id") or ""), platform_user_id or ""}

    def own(t: Task) -> bool:
        return not group or any(stream_stop.asked_by(t, pid) for pid in speaker_ids)

    # 没停、还在继续的别人的任务：回执要说清楚，不能让人以为也停了。
    kept = 0
    for t in await tasks.active_for_session(session, bot_id, session_key):
        if t.id == ctx.task.id:
            continue
        if not own(t):
            # 已经在停的不算还在继续。
            kept += int(t.cancel_requested_at is None)
        elif await tasks.request_cancel(session, t.id, "user_stop"):
            stopped += 1
    if await switch_notice.migration(session, bot_id) is not None:
        # 换运行时期间消息都排着还没开始：他说停止，指的就是这几条。
        for t in await tasks.open_for_session(session, bot_id, session_key, "chat"):
            if t.id > ctx.task.id or not own(t):
                continue
            status = await session.scalar(
                select(Task.status).where(Task.id == t.id).with_for_update()
            )
            if status == "queued":
                await tasks.finish(session, t.id, status="cancelled", error_code="user_stop")
                stopped += 1
    from coreman.core.chat import background_runs

    # 「停止」同样停掉这个会话的后台任务（停下回答的那一轮本来也会连带停掉它们）。
    run = await background_runs.running_for(session, bot_id, session_key, lock=True)
    if run is not None:
        if group and not any(
            [await background_runs.can_stop(session, run, pid) for pid in speaker_ids]
        ):
            kept += 1
        elif await background_runs.request_close(session, run, "user"):
            stopped += 1
    # A credential or approval resume still queued behind the running turn would restart the work
    # once it ends.
    for kind in (RESUME_KIND, APPROVAL_RESUME_KIND):
        for t in await tasks.open_for_session(session, bot_id, session_key, kind):
            if own(t) and await tasks.request_cancel(session, t.id, "user_stop"):
                stopped += 1
    if kept:
        return msg("stopped_own" if stopped else "nothing_running_own", ctx.locale)
    return msg("stopped" if stopped else "nothing_running", ctx.locale)


class CommandHandler:
    kind = "command"

    async def run(self, ctx: TaskContext) -> None:
        async with ctx.session_factory() as session:
            inbound = await load_inbound(session, ctx.task)
            bot = await session.get(Bot, ctx.task.bot_id)
            command = str(ctx.task.payload.get("command", ""))
            key = ctx.task.session_key or inbound.chat_id
            # 公告拦在最前，和 chat 流水线同一个口径：维护期连 reset/stop 也只回公告。
            hit = (
                await find_announcement(session, bot_id=bot.id, relay_server_id=bot.relay_server_id)
                if bot is not None
                else None
            )
            if hit is not None:
                ctx.log.info("announcement_intercepted", announcement_id=str(hit.id))
                await reply_once(
                    session, ctx, reply_context=inbound.reply_context, text=hit.content
                )
                await tasks.finish(
                    session,
                    ctx.task.id,
                    status="succeeded",
                    result={"announcement": True},
                    bot_id=ctx.task.bot_id,
                )
                await session.commit()
                return
            pid = await _speaker_id(
                session, ctx, bot, str(ctx.task.payload.get("platform_user_id") or "")
            )
            if bot is not None and bot.platform == "feishu":
                # 不拦外键检查（`key_share`）：看护先锁求助、再给这位员工写出站消息，拦住就互等。
                bot = await session.scalar(
                    select(Bot)
                    .where(Bot.id == bot.id)
                    .with_for_update(key_share=True)
                    # 前面已读过这一行：不重读的话，等锁期间刚停用的员工看着还是启用的。
                    .execution_options(populate_existing=True)
                )
                assert bot is not None
                speaker = await resolve_feishu_event_speaker(
                    session, bot=bot, event=inbound, cipher=ctx.cipher
                )
                pid = speaker.platform_user_id or pid
                allowed = set(
                    await session.scalars(
                        select(BotAllowedUser.user_id).where(BotAllowedUser.bot_id == bot.id)
                    )
                )
                # The gateway copies the original actor into the task. Require
                # that evidence to agree even when an empty app-B user_id is
                # resolved to its verified union identity; a conflicting actor must never gain
                # authority from somebody else's durable inbound event.
                task_actor = ctx.task.payload.get("platform_user_id")
                actor_matches = isinstance(task_actor, str) and task_actor == (
                    inbound.sender_platform_user_id or ""
                )
                if (
                    not actor_matches
                    or not bot.enabled
                    or (allowed and speaker.user_id not in allowed)
                ):
                    await reply_once(
                        session,
                        ctx,
                        reply_context=inbound.reply_context,
                        text=msg("no_permission", ctx.locale),
                    )
                    await tasks.finish(
                        session,
                        ctx.task.id,
                        status="succeeded",
                        result={"denied": True},
                        bot_id=ctx.task.bot_id,
                    )
                    await session.commit()
                    return
            if bot is not None and bot.platform == "feishu":
                from coreman.core.reminders import handle_request

                await handle_request(session, ctx.task, ctx.cipher)
            if command == "reset":
                text = await do_reset(session, ctx, ctx.task.bot_id, key, pid)
            elif command == "stop":
                text = await do_stop(
                    session, ctx, ctx.task.bot_id, key, pid, group=inbound.chat_type == "group"
                )
            else:
                text = msg("help", ctx.locale)
            if command != "reset" or not await new_session_reply(
                session,
                ctx,
                bot=bot,
                inbound=inbound,
                chat_type=inbound.chat_type,
                text=text,
            ):
                await reply_once(session, ctx, reply_context=inbound.reply_context, text=text)
            await tasks.finish(session, ctx.task.id, status="succeeded")
            await session.commit()
