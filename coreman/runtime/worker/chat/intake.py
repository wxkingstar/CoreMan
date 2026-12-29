"""入站阶段：加载机器人、入站消息与发言者。

公告、白名单、内置命令、待答文本答案都在这里就地了结；relay 不可用排在最后。
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.assistants.records import is_assistant
from coreman.core.bus import tasks
from coreman.core.chat import alert_sources, interactions
from coreman.core.chat.announcements import find_announcement
from coreman.core.chat.commands import classify_command, is_cancel_word
from coreman.core.chat.identity import resolve_feishu_event_speaker, resolve_speaker
from coreman.core.db.models import (
    Bot,
    BotAllowedUser,
    RelayServer,
    Task,
)
from coreman.core.i18n.messages import msg
from coreman.core.observability.metrics import WHITELIST_DENIED, after_commit
from coreman.core.onboarding_claim import claim_owner
from coreman.core.timeutils import parse_ts
from coreman.runtime.worker.chat.base import ChatStageBase
from coreman.runtime.worker.chat.inbound import (
    joined_text,
    mentioned,
    message_type_of,
    strip_mention,
)
from coreman.runtime.worker.chat.models import Intake
from coreman.runtime.worker.chat.records import log_entry
from coreman.runtime.worker.choice_flow import (
    FREE_TEXT_WAIT_SECONDS,
    advance_choice,
    record_answer,
)
from coreman.runtime.worker.commands import do_reset, do_stop, new_session_reply
from coreman.runtime.worker.context import TaskContext
from coreman.runtime.worker.replies import load_inbound, reply_once


class IntakeStage(ChatStageBase):
    """入站：能就地了结的分支在这里全部了结。"""

    async def _resolve(
        self, session: AsyncSession, ctx: TaskContext
    ) -> tuple[Intake, RelayServer, list[dict[str, Any]]] | None:
        """这一轮从哪儿来。chat 是入站消息；子类可以换成别的入口（提交轮读状态快照）。"""
        if ctx.task.payload.get("collaboration_id"):
            from coreman.runtime.worker.chat.collaboration import resolve

            return await resolve(session, ctx)
        if ctx.task.payload.get("human_collaboration_id"):
            from coreman.runtime.worker.chat import human_collaboration

            return await human_collaboration.resolve(session, ctx)
        if ctx.task.payload.get("work_task_id"):
            from coreman.runtime.worker.chat import work

            return await work.resolve(session, ctx)
        if ctx.task.payload.get("api_task_id"):
            from coreman.runtime.worker.chat import api

            return await api.resolve(session, ctx)
        return await self._intake(session, ctx)

    def _needs_content(self) -> bool:
        """要不要走「组装内容（下载媒体）」这一步。入口自带成品文本的子类返回 False。"""
        return True

    async def _intake(
        self, session: AsyncSession, ctx: TaskContext
    ) -> tuple[Intake, RelayServer, list[dict[str, Any]]] | None:
        """加载 bot / 入站消息 / relay 与发言者；能就地了结的分支在这里全部了结。"""
        bot = await session.get(Bot, ctx.task.bot_id)
        if bot is None or not bot.enabled:
            ctx.log.warning("bot_disabled")
            await tasks.finish(session, ctx.task.id, status="cancelled", error_code="bot_disabled")
            return None
        inbound = await load_inbound(session, ctx.task)
        message: dict[str, Any] = ctx.task.payload.get("message") or inbound.payload
        parts = [p for p in (message.get("parts") or []) if isinstance(p, dict)]
        chat_id = str(message.get("chat_id") or inbound.chat_id)
        chat_type = str(message.get("chat_type") or inbound.chat_type)
        session_key = ctx.task.session_key or chat_id
        sender = message.get("sender") or {}
        # 群聊旁听的插话回合与调度回合：没人 @ 它，是它自己判断要说话；
        # 触发的消息可以来自其他机器人。
        observe = ctx.task.payload.get("origin") in ("observe", "dispatch")
        alert = ctx.task.payload.get("origin") == alert_sources.ORIGIN
        if sender.get("sender_type", "user") != "user" and not observe and not alert:
            await tasks.finish(
                session, ctx.task.id, status="cancelled", error_code="bot_requires_collaboration"
            )
            return None
        platform_user_id = str(
            sender.get("platform_user_id") or inbound.sender_platform_user_id or ""
        )
        if alert:
            resolved = await alert_sources.resolve_speaker(
                session, bot=bot, event=inbound, source_id=ctx.task.payload.get("alert_source_id")
            )
            if resolved is None or bot.group_observe != "on":
                await tasks.finish(
                    session, ctx.task.id, status="cancelled", error_code="alert_source_unavailable"
                )
                return None
            speaker = resolved
        elif bot.platform == "feishu":
            speaker = await resolve_feishu_event_speaker(
                session, bot=bot, event=inbound, cipher=ctx.cipher
            )
            # 首次上手：引导管理员扫码建的员工，扫码人第一次私聊时认领为平台管理员。
            if speaker.user_id is None and await claim_owner(
                session,
                bot=bot,
                inbound=inbound,
                chat_type=chat_type,
                store=ctx.settings_store,
                cipher=ctx.cipher,
                factory=ctx.session_factory,
            ):
                speaker = await resolve_feishu_event_speaker(
                    session, bot=bot, event=inbound, cipher=ctx.cipher
                )
        else:
            speaker = await resolve_speaker(
                session,
                platform=bot.platform,
                platform_user_id=platform_user_id,
                resolver=ctx.openuserid,
            )
        text = strip_mention(joined_text(parts), bot.name, mentioned(message))
        if is_assistant(bot) and chat_type == "single" and not observe and not alert:
            from coreman.runtime.worker import (
                assistant_board,
                assistant_range,
                assistant_scope,
                assistant_shift,
                assistant_stop,
            )

            # 所有者发「停用助理」：认出人就截下，排在公告、待答与运行时检查之前（开通没走完、
            # 运行时暂停或不可用时也能停用）。普通员工只多这一次属性判断。
            if await assistant_stop.intercept(session, ctx, bot, speaker, chat_id, text):
                return None
            # 「上班」「下班」同样在这里截下，不经模型。
            if await assistant_shift.intercept(session, ctx, bot, speaker, chat_id, text):
                return None
            # 「看板」同样在这里截下，平台直接回总表卡片。
            if await assistant_board.intercept(session, ctx, bot, speaker, chat_id, text):
                return None
            # 「托管设置」：勾选不托管（或只托管）的会话，同样不经模型。
            if await assistant_scope.intercept(session, ctx, bot, speaker, chat_id, text):
                return None
            # 「授权范围」：全部会话 / 只群聊 / 只单聊，改了要重新授权。
            if await assistant_range.intercept(session, ctx, bot, speaker, chat_id, text):
                return None
            # 助理只听所有者本人的：这一轮跑在他的沙箱里，带着他的知识页和各项授权，后面挂的
            # 助理工具按助理取数、不再认人。网关按发言人分发，别人的消息正常到不了这里；到了
            # 还对不上所有者的（含这里核验不过身份的），与上面几个命令一样就此结束、不回话。
            if speaker.user_id is None or speaker.user_id != bot.owner_id:
                ctx.log.warning("assistant_not_owner", identified=speaker.user_id is not None)
                await tasks.finish(
                    session,
                    ctx.task.id,
                    status="succeeded",
                    result={"assistant": "not_owner"},
                    only_active=True,
                    bot_id=bot.id,
                )
                return None
        if bot.platform == "feishu" and not observe and not alert:
            from coreman.runtime.worker.feishu_escalations import consume_reply

            if await consume_reply(session, ctx, bot, inbound, speaker, parts, text):
                return None
            from coreman.runtime.worker.chat import human_collaboration

            # Before the whitelist: the asked colleague need not be allowed to use this bot.
            if await human_collaboration.consume_reply(
                session, ctx, bot, inbound, speaker, parts, text
            ):
                return None
            if chat_type == "group":
                # 接着调度员派给它的某个任务说：续进那个任务的会话。
                from coreman.runtime.worker.chat import work
                from coreman.runtime.worker.chat.feishu_quote import persisted_text

                parent = inbound.reply_context.get("parent_id")
                quoted = (
                    await persisted_text(session, bot=bot, chat_id=chat_id, parent_id=parent)
                    if isinstance(parent, str) and parent
                    else None
                )
                continued = await work.continued(
                    session,
                    bot,
                    chat_id,
                    text,
                    quoted,
                    parent_id=parent if isinstance(parent, str) and parent else None,
                    speaker_id=speaker.user_id,
                )
                if continued and continued != session_key:
                    # 队列里这一条也改记到任务会话：群文档、个人工具的凭证按队列记录的会话核对，
                    # 不改会被当成「会话变了」拒掉。
                    queued = await session.get(Task, ctx.task.id)
                    if queued is not None:
                        queued.session_key = continued
                    ctx.task.session_key = continued
                session_key = continued or session_key
        relay = await session.get(RelayServer, bot.relay_server_id) if bot.relay_server_id else None
        intake = Intake(
            bot,
            relay,
            inbound,
            speaker,
            chat_id,
            chat_type,
            session_key,
            text,
            message_type_of(parts),
        )
        from coreman.runtime.worker.chat import solo

        # 单人群按私聊：排在「连接飞书」等拦截之前，它们和后面挂工具的阶段都只看 `intake.private`。
        intake = await solo.apply(session, ctx, intake)
        if observe:
            return await self._observe_intake(session, ctx, intake, parts)
        if alert:
            # 排查回合不走命令、公告、白名单这些「有人在说话」的拦截，运行时不可用时不在群里回话。
            if relay is None or not relay.is_active:
                await tasks.finish(
                    session, ctx.task.id, status="cancelled", error_code="relay_unavailable"
                )
                return None
            problem = await self._external_provider_problem(session, ctx, relay, intake.model)
            if problem is not None:
                ctx.log.warning("external_model_unavailable", relay_id=str(relay.id), error=problem)
                await tasks.finish(
                    session,
                    ctx.task.id,
                    status="cancelled",
                    error_code="external_provider_unavailable",
                )
                return None
            return intake, relay, parts
        if await self._announced(session, ctx, intake):
            return None
        if await self._denied(session, ctx, intake):
            return None
        from coreman.runtime.worker.chat.reminders import intercept

        if await intercept(session, ctx, intake):
            return None
        if await self._command(session, ctx, intake):
            return None
        from coreman.runtime.worker.chat.personal import intercept

        if await intercept(session, ctx, intake):
            return None
        from coreman.runtime.worker.chat import wecom_personal

        if await wecom_personal.intercept(session, ctx, intake):
            return None
        if await self._pending_answer(session, ctx, intake):
            return None
        if await self._sessions(session, ctx, intake):
            return None
        if relay is None or not relay.is_active:
            ctx.log.warning("relay_unavailable", relay_id=str(bot.relay_server_id))
            await reply_once(
                session,
                ctx,
                reply_context=inbound.reply_context,
                text=msg("runtime_unconfigured", ctx.locale),
            )
            await tasks.finish(
                session, ctx.task.id, status="failed", error_code="relay_unavailable"
            )
            ctx.chat_logs.submit(
                log_entry(
                    ctx,
                    intake,
                    status="error",
                    error_code="relay_unavailable",
                    error_message="机器人未绑定可用的运行时",
                )
            )
            return None
        problem = await self._external_provider_problem(session, ctx, relay, intake.model)
        if problem is not None:
            ctx.log.warning("external_model_unavailable", relay_id=str(relay.id), error=problem)
            await reply_once(
                session,
                ctx,
                reply_context=inbound.reply_context,
                text=msg("external_model_unavailable", ctx.locale),
            )
            await tasks.finish(
                session,
                ctx.task.id,
                status="failed",
                error_code="external_provider_unavailable",
            )
            ctx.chat_logs.submit(
                log_entry(
                    ctx,
                    intake,
                    status="error",
                    error_code="external_provider_unavailable",
                    error_message=problem,
                )
            )
            return None
        return intake, relay, parts

    async def _external_provider_problem(
        self, session: AsyncSession, ctx: TaskContext, relay: RelayServer, model: str
    ) -> str | None:
        """外部模型在当前实例不可用（未绑定/已停用/旧节点）时返回原因；订阅模型返回 None。"""
        from coreman.core.relay.custom_providers import CustomProviderError, resolve_provider_config

        if not getattr(relay, "model_provider", None):
            return None
        try:
            await resolve_provider_config(session, relay, model, ctx.cipher)
        except CustomProviderError as exc:
            return str(exc)
        return None

    async def _observe_intake(
        self,
        session: AsyncSession,
        ctx: TaskContext,
        intake: Intake,
        parts: list[dict[str, Any]],
    ) -> tuple[Intake, RelayServer, list[dict[str, Any]]] | None:
        """插话回合：公告、命令、待答、个人工具这些拦截都是给「有人在对它说话」准备的，跳过；
        白名单不通过、运行时不可用、开关已关时一声不吭地结束，不在群里回任何话。"""
        from coreman.core.chat.group_observe import observing

        stmt = select(BotAllowedUser.user_id).where(BotAllowedUser.bot_id == intake.bot.id)
        allowed = set((await session.execute(stmt)).scalars())
        reason = None
        if ctx.task.payload.get("origin") == "dispatch":
            # 调度回合在试运行时也跑（只记录不交接），但调度员身份或旁听被关掉就不跑了。
            if not observing(intake.bot) or intake.bot.group_role != "dispatcher":
                reason = "observe_off"
        elif not observing(intake.bot) or intake.bot.group_observe != "on":
            reason = "observe_off"
        elif allowed and intake.speaker.user_id not in allowed:
            reason = "observe_not_allowed"
        elif intake.relay is None or not intake.relay.is_active:
            reason = "relay_unavailable"
        elif (
            await self._external_provider_problem(session, ctx, intake.relay, intake.model)
            is not None
        ):
            reason = "external_provider_unavailable"
        if reason is not None:
            await tasks.finish(session, ctx.task.id, status="cancelled", error_code=reason)
            return None
        assert intake.relay is not None
        return intake, intake.relay, parts

    async def _announced(self, session: AsyncSession, ctx: TaskContext, intake: Intake) -> bool:
        """公告命中：直接以公告回复并结束，不进 AI、不落 chat_logs、不动会话与状态。"""
        hit = await find_announcement(
            session, bot_id=intake.bot.id, relay_server_id=intake.bot.relay_server_id
        )
        if hit is None:
            return False
        ctx.log.info("announcement_intercepted", announcement_id=str(hit.id))
        await reply_once(session, ctx, reply_context=intake.inbound.reply_context, text=hit.content)
        await tasks.finish(
            session,
            ctx.task.id,
            status="succeeded",
            result={"announcement": True},
            bot_id=ctx.task.bot_id,
        )
        return True

    async def _denied(self, session: AsyncSession, ctx: TaskContext, intake: Intake) -> bool:
        """白名单非空且发言者不在其中（含身份未知）→ 固定拒绝文案，不落 chat_logs。"""
        stmt = select(BotAllowedUser.user_id).where(BotAllowedUser.bot_id == intake.bot.id)
        allowed = set((await session.execute(stmt)).scalars())
        if not allowed or (
            intake.speaker.user_id is not None and intake.speaker.user_id in allowed
        ):
            return False
        # 身份未知与不在名单分开计数：前者成批出现通常是应用未绑定、用户不在可见范围或
        # 解密接口抖动，整批员工被拒却只有 info 日志，运维看不到。
        reason = "identity_unknown" if intake.speaker.user_id is None else "not_allowed"
        ctx.log.warning(
            "whitelist_denied", reason=reason, platform_user_id=intake.speaker.platform_user_id
        )
        after_commit(session, lambda: WHITELIST_DENIED.labels(reason).inc())
        await reply_once(
            session,
            ctx,
            reply_context=intake.inbound.reply_context,
            text=msg("no_permission", ctx.locale),
        )
        await tasks.finish(
            session,
            ctx.task.id,
            status="succeeded",
            result={"denied": True},
            bot_id=ctx.task.bot_id,
        )
        return True

    async def _command(self, session: AsyncSession, ctx: TaskContext, intake: Intake) -> bool:
        """内置命令就地处理，不二次入队、不落 chat_logs（命令不是一轮对话）。"""
        from coreman.runtime.worker.chat import api

        reply = await api.alias_command(session, intake)
        if reply is not None:
            ctx.log.info("builtin_command", command="api_alias")
            await reply_once(session, ctx, reply_context=intake.inbound.reply_context, text=reply)
            await tasks.finish(
                session,
                ctx.task.id,
                status="succeeded",
                result={"command": "api_alias"},
                bot_id=ctx.task.bot_id,
            )
            return True
        command = classify_command(intake.text)
        if command is None:
            return False
        pid = intake.speaker.platform_user_id
        if command in ("quiet", "unquiet"):
            from coreman.core.chat import group_observe

            # 只对开了旁听的机器人在群里有意义；其余情况当普通消息交给 AI。
            if intake.chat_type != "group" or not group_observe.observing(intake.bot):
                return False
            await group_observe.set_muted(
                session, intake.bot.id, intake.chat_id, command == "quiet"
            )
            text = msg("observe_muted" if command == "quiet" else "observe_unmuted", ctx.locale)
        elif command == "reset":
            text = await do_reset(session, ctx, intake.bot.id, intake.session_key, pid)
        elif command == "stop":
            text = await do_stop(
                session,
                ctx,
                intake.bot.id,
                intake.session_key,
                pid,
                group=intake.chat_type == "group",
            )
        else:
            text = msg("help", ctx.locale)
        ctx.log.info("builtin_command", command=command)
        if command != "reset" or not await new_session_reply(
            session,
            ctx,
            bot=intake.bot,
            inbound=intake.inbound,
            chat_type=intake.chat_type,
            text=text,
        ):
            await reply_once(session, ctx, reply_context=intake.inbound.reply_context, text=text)
        await tasks.finish(
            session,
            ctx.task.id,
            status="succeeded",
            result={"command": command},
            bot_id=ctx.task.bot_id,
        )
        return True

    async def _pending_answer(
        self, session: AsyncSession, ctx: TaskContext, intake: Intake
    ) -> bool:
        """AskUserQuestion 的自由文本答案 / 取消词。

        排在命令之后、relay 检查之前：答一道题既不进模型也不碰 relay，机器人此刻没有可用
        实例照样答得下去；而 reset/stop 得先把待答状态清掉，不能被这里吞成一句答案。

        作用域按 `intake.speaker.platform_user_id`（解密后的明文 userid）建，与提问那一轮
        写状态时用的是同一个 id——用原始载荷里的密文 id 会落在另一个 scope 上，这个人就
        永远答不上自己的题。
        """
        scope = interactions.choice_scope(intake.bot.id, intake.speaker.platform_user_id)
        st = await interactions.get_open(session, kind=interactions.KIND_CHOICE, scope_key=scope)
        if st is None:
            return False
        if is_cancel_word(intake.text):
            # 取消随时可用（不限于正在等文字）：卡片还挂在那儿，用户想退出就得退得掉。
            await interactions.remove(session, st.id)
            ctx.log.info("choice_cancelled", state_id=str(st.id))
            await reply_once(
                session,
                ctx,
                reply_context=intake.inbound.reply_context,
                text=msg("choice_cancelled", ctx.locale),
            )
            await tasks.finish(
                session,
                ctx.task.id,
                status="succeeded",
                result={"choice": "cancelled"},
                bot_id=ctx.task.bot_id,
            )
            return True
        state = dict(st.state)
        # 没点「其他」就不等文字：这时的消息是新话题，照常进 AI。纯图片（没有文字）同理，
        # 吞下去只会把一个空答案写进状态。
        if not state.get("waiting_for_text") or not intake.text.strip():
            return False
        since = parse_ts(state.get("waiting_since"))
        if since is None or (datetime.now(UTC) - since).total_seconds() > FREE_TEXT_WAIT_SECONDS:
            # 等了半小时还没打字，这条多半是新话题：清掉等待标记放行，状态与卡片仍留着。
            await interactions.patch_state(
                session,
                st.id,
                {"waiting_for_text": False, "waiting_since": None},
                bot_id=st.bot_id,
            )
            ctx.log.info("choice_wait_expired", state_id=str(st.id))
            return False
        questions = [q for q in (state.get("questions") or []) if isinstance(q, dict)]
        index = int(state.get("current_index") or 0)
        answers = record_answer(state, index, intake.text)
        await reply_once(
            session,
            ctx,
            reply_context=intake.inbound.reply_context,
            text=msg("answer_recorded", ctx.locale, answer=intake.text[:60]),
        )
        await advance_choice(
            session,
            ctx=ctx,
            bot=intake.bot,
            st=st,
            questions=questions,
            answers=answers,
            index=index,
            chat_id=intake.chat_id,
            chat_type=intake.chat_type,
            platform_user_id=intake.speaker.platform_user_id,
            icon_url=await self._icon_url(ctx),
        )
        await tasks.finish(
            session,
            ctx.task.id,
            status="succeeded",
            result={"choice": "answered"},
            bot_id=ctx.task.bot_id,
        )
        return True
