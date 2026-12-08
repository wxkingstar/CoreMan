"""群聊旁听的判断任务：群里安静下来后，问判断模型这位 AI 员工该不该开口。

说多说少交给模型；代码只管三件事：不和正在进行的回复重叠、尊重静音、机器人之间连着说了
太多（防误判导致的无限接话）就停。判断为该说话、且开关是 on 时，排一个插话对话回合；
shadow 只记录。每次判断（含跳过）都写进 `group_observe_decisions`，管理台据此复核。

同一个群里有几个机器人开着旁听时，同一条消息可能都判断该说话。插话回合排队前先等
`PICK_DELAY_SECONDS` 让别的机器人判断完，再选概率最高的那个（并列取先判断的）接话；
其余记为 yielded，不进 agent 回合——没说话的机器人就没做事，不会有人做了事却没同步出来。

调度员（`group_role = dispatcher`）换一道判断题：是不是有事要安排人。判断为是时不插话，
排一个调度回合（见 core/chat/dispatch），试运行和开启都排，调度回合自己决定记录还是交接。
群里只有一位真人时不问判断模型，每批消息都排调度回合（判断记录为 `solo`）。
调度员等群安静的时长比旁听默认值短（见 `dispatch.QUIET_SECONDS`），单人群更短。
群里有调度员时，其他成员在这个群不再判断，被 @ 照常回答。
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, or_, select, text

from coreman.core.bus import tasks
from coreman.core.bus.tasks import NewTask, enqueue
from coreman.core.chat import decider as decider_mod
from coreman.core.chat import dispatch, group_observe
from coreman.core.config import get_settings
from coreman.core.db.models import (
    Bot,
    GroupObserveDecision,
    GroupObserveState,
    InboundEvent,
    Task,
    User,
    UserIdentity,
    WorkTask,
)
from coreman.core.work_tasks import group_manage, progress
from coreman.core.work_tasks.service import name_of
from coreman.runtime.worker.context import TaskContext

BUSY_RETRY_SECONDS = 5.0
# 有回复在跑时一直等它做完再判断这一批；等了这么久还没做完（卡住或排了很长的队）才放弃。
BUSY_MAX_WAIT = timedelta(minutes=30)
# 牵头的事办完后多久之内，代表人在群里说的话还算在交代它留下的后续。
AWAITED_AFTER_DONE = timedelta(hours=24)
# 同群还有别的机器人开着旁听时，判断该说话后等这么久再选谁接话。各机器人判断同一条消息
# 的时间差在一两秒内（同时收到、同样的安静时长）；晚于这个窗口才判断完的，见到已有人接话就让开。
PICK_DELAY_SECONDS = 3.0
# 调度员和成员各自收到同一条消息，记账先后差一点：调度员最近一条消息早于这一批开始不超过这么久，
# 就算它也收到了（还在群里）。
DISPATCHER_SEEN_SLACK = timedelta(minutes=1)


def _role(bot: Bot) -> str:
    """交给判断模型的职责：旁听职责说明，其次员工简介；都没写时让模型按名字理解它负责什么。"""
    role = (bot.group_observe_scope or bot.description).strip()
    return role or f"没写职责说明，按名字「{bot.name}」理解它负责什么；不确定是不是找它的就不说话。"


class GroupObserveHandler:
    kind = "group_observe"

    def __init__(self, decider: decider_mod.Decider | None = None) -> None:
        self._decider = decider
        self._loaded = decider is not None

    def _get_decider(self) -> decider_mod.Decider | None:
        if not self._loaded:
            self._decider = decider_mod.from_settings(get_settings())
            self._loaded = True
        return self._decider

    async def run(self, ctx: TaskContext) -> None:
        chat_id = str(ctx.task.payload.get("chat_id") or "")
        if ctx.task.payload.get("decision_id"):
            await self._pick(ctx, chat_id, int(ctx.task.payload["decision_id"]))
            return
        event_id = int(ctx.task.payload.get("event_id") or 0)
        store = ctx.settings_store
        quiet = float(await store.get("group_observe_quiet_seconds", default=15))
        max_wait = float(await store.get("group_observe_max_wait_seconds", default=60))
        threshold = float(await store.get("group_observe_threshold", default=0.3))
        streak_limit = int(await store.get("group_observe_bot_streak_limit", default=3))
        # 单人群（调度员才查）：在加锁之前查，查飞书最多几秒，不能让入站记账等着这把锁。
        async with ctx.session_factory() as session:
            first = await session.get(Bot, ctx.task.bot_id)
        solo = (
            first is not None
            and first.group_role == "dispatcher"
            and await dispatch.human_count(first, chat_id, ctx.cipher) == 1
        )
        now = datetime.now(UTC)
        async with ctx.session_factory() as session:
            bot = await session.get(Bot, ctx.task.bot_id)
            if bot is None or not bot.enabled or not group_observe.observing(bot):
                await self._finish(session, ctx, "cancelled", "observe_off")
                return
            mode = bot.group_observe
            dispatcher = bot.group_role == "dispatcher"
            solo = solo and dispatcher
            if dispatcher:
                quiet = min(quiet, dispatch.SOLO_QUIET_SECONDS if solo else dispatch.QUIET_SECONDS)
            busy_key = dispatch.session_key(chat_id) if dispatcher else chat_id
            state = await session.get(GroupObserveState, (bot.id, chat_id), with_for_update=True)
            if state is None or state.pending_since is None:
                # 已被更早的任务一起判断过，或期间有人 @ 了它。
                await self._finish(session, ctx, "succeeded", None, {"skipped": "nothing_pending"})
                return
            if not dispatcher and await self._has_dispatcher(
                session, bot, chat_id, state.pending_since
            ):
                # 群里有调度员：由它判断、安排人，成员在这个群不旁听（被 @ 照常回答）。
                state.pending_since = None
                await self._finish(session, ctx, "succeeded", None, {"skipped": "dispatcher"})
                return
            # 这一批里有人 @ 了调度员（开启或旁听）：他在直接对它说话，不问判断模型，也不因静音或
            # 机器人连发跳过，等群安静的时长按单人群算。旁听档只有这种时候才真的安排。
            mentioned = dispatcher and await self._mentioned(
                session, bot.id, chat_id, state.pending_since
            )
            # 这一批里有它牵头的事正在等的人说话（被问的人、代表人）：多半是在回答，
            # 同样不问判断模型——那句「同意」在判断模型看来不像在请人办事，会被当成闲聊漏掉。
            awaited = (
                await self._awaited(session, bot, chat_id, state.pending_since, now)
                if dispatcher and mode == "on" and not mentioned
                else []
            )
            if mentioned or awaited:
                quiet = min(quiet, dispatch.SOLO_QUIET_SECONDS)
            waited = (now - state.pending_since).total_seconds()
            idle = (now - (state.last_message_at or now)).total_seconds()
            latest = state.last_event_id == event_id
            if not latest and waited < max_wait:
                await self._finish(session, ctx, "succeeded", None, {"skipped": "newer_message"})
                return
            if latest and idle < quiet and waited < max_wait:
                await tasks.defer(
                    session, ctx.task.id, seconds=min(quiet - idle, max_wait - waited)
                )
                await session.commit()
                return
            if await self._busy(session, bot.id, busy_key):
                # 正在回复：等它说完再把这一批一起判断，待判断保留（更新的消息由它自己的任务等）。
                if not latest:
                    await self._finish(
                        session, ctx, "succeeded", None, {"skipped": "newer_message"}
                    )
                    return
                if now - state.pending_since < BUSY_MAX_WAIT:
                    await tasks.defer(session, ctx.task.id, seconds=BUSY_RETRY_SECONDS)
                    await session.commit()
                    return
                state.pending_since = None
                await self._record(session, bot, chat_id, event_id, mode, "busy")
                await self._finish(session, ctx, "succeeded", None, {"skipped": "busy"})
                return
            # 这一批由本任务判断：之后来的消息重新开始攒。
            since = state.pending_since
            state.pending_since = None
            muted = state.muted_until is not None and state.muted_until > now
            streak = state.bot_streak
            if (muted or streak >= streak_limit) and not mentioned and not awaited:
                outcome = "muted" if muted else "bot_streak"
                await self._record(session, bot, chat_id, event_id, mode, outcome)
                await self._finish(session, ctx, "succeeded", None, {"skipped": outcome})
                return
            if dispatcher and (mode == "on" or mentioned or solo):
                # 旁听的调度员平时只听不处理：被 @ 时（单人群不用 @）这一批从它上次处理之后算起，
                # 中间没人 @ 它时说的话一并交给这一轮。开启档每一批都判断过，起点不变。
                if mode == "shadow" and state.handled_at and state.handled_at < since:
                    since = state.handled_at
                state.handled_at = datetime.now(UTC)
            lines = await group_observe.transcript(session, bot, chat_id, now=now, new_since=since)
            await session.commit()
        # 别的机器人发的卡片事件里没有正文：放开状态行的锁之后再去飞书读。
        lines = await group_observe.read_cards(lines, bot, chat_id, ctx.cipher)
        # 它自己最后说话不算答过：那多半是在回复上一批，写的时候还没看到这一批。
        if not any(line.new for line in lines):
            async with ctx.session_factory() as session:
                await self._finish(session, ctx, "succeeded", None, {"skipped": "nothing_new"})
            return
        if dispatcher and (mode == "on" or mentioned or solo):
            # 调度员自己建的任务群：一个群一件事，人说的话直接补充给它牵头的那件事，
            # 不再先跑一轮分诊（省一次模型调用，也不再回一句「收到，记进 T-x 了」）。
            # 没人 @ 它的话只听不说：照样记进任务、交给它安排，但不在群里回话（单人群除外）。
            async with ctx.session_factory() as session:
                if await self._to_task_group(
                    session, ctx, bot, chat_id, event_id, mode, lines, speak=mentioned or solo
                ):
                    return
        payload: dict[str, Any] = {
            "bot": {"name": bot.name, "role": _role(bot)},
            "recent_messages": [line.out() for line in lines],
        }
        # 单人群：那位真人说的每句话都由调度员回应，不用判断模型筛。
        decision: decider_mod.Decision | None = None
        if solo or mentioned or awaited:
            outcome = "solo" if solo else "mentioned" if mentioned else "awaited"
        else:
            decider = self._get_decider()
            if decider is None:
                async with ctx.session_factory() as session:
                    await self._record(session, bot, chat_id, event_id, mode, "unconfigured")
                    await self._finish(session, ctx, "succeeded", None, {"skipped": "unconfigured"})
                return
            decision = await decider.should_interject(
                payload,
                instruction=(
                    decider_mod.DISPATCH_INSTRUCTION if dispatcher else decider_mod.INSTRUCTION
                ),
            )
            if decision.error:
                outcome = "error"
            elif decision.refused:
                outcome = "refused"
            elif decision.probability is None or decision.probability <= threshold:
                outcome = "below_threshold"
            else:
                outcome = "interject"
        anchor = next((line for line in reversed(lines) if line.event_id is not None), None)
        async with ctx.session_factory() as session:
            row = await self._record(
                session, bot, chat_id, event_id, mode, outcome, decision=decision, state=payload
            )
            turn: Task | None = None
            if (
                outcome in ("interject", "solo", "mentioned", "awaited")
                and dispatcher
                and anchor is not None
            ):
                if await self._busy(session, bot.id, busy_key):
                    row.outcome = "busy"
                else:
                    turn = await self._enqueue_turn(
                        session,
                        bot,
                        chat_id,
                        anchor.event_id,
                        row.id,
                        since,
                        origin=dispatch.ORIGIN,
                        session_key=busy_key,
                        solo=solo,
                        mentioned=mentioned,
                        awaited=awaited,
                    )
                    row.task_id = turn.id if turn else None
            elif outcome == "interject" and mode == "on" and anchor is not None:
                if await self._busy(session, bot.id, chat_id):
                    # 判断期间有人 @ 了它：交给那一轮。
                    row.outcome = "busy"
                elif await self._has_rivals(session, bot, chat_id):
                    await enqueue(
                        session,
                        NewTask(
                            bot_id=bot.id,
                            kind="group_observe",
                            lane="fast",
                            payload={
                                "chat_id": chat_id,
                                "decision_id": row.id,
                                "anchor_event_id": anchor.event_id,
                                "since": since.isoformat(),
                            },
                            session_key=group_observe.task_session_key(chat_id),
                            inbound_event_id=event_id or None,
                            run_after=datetime.now(UTC) + timedelta(seconds=PICK_DELAY_SECONDS),
                            dedupe_key=f"observe-pick:{row.id}",
                        ),
                    )
                else:
                    turn = await self._enqueue_turn(
                        session, bot, chat_id, anchor.event_id, row.id, since
                    )
                    row.task_id = turn.id if turn else None
            await self._finish(
                session, ctx, "succeeded", None, {"outcome": row.outcome, "decision_id": row.id}
            )
        ctx.log.info(
            "group_observe_decided",
            outcome=outcome,
            mode=mode,
            probability=decision.probability if decision else None,
            latency_ms=decision.latency_ms if decision else None,
        )

    async def _pick(self, ctx: TaskContext, chat_id: str, decision_id: int) -> None:
        """同一条消息好几个机器人都判断该说话：只让概率最高的那个进 agent 回合。"""
        async with ctx.session_factory() as session:
            # 同一个群的选择串行，免得两个机器人同时看到对方还没接话、都以为轮到自己。
            await session.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
                {"key": f"group_observe_pick:{chat_id}"},
            )
            row = await session.get(GroupObserveDecision, decision_id)
            bot = await session.get(Bot, ctx.task.bot_id)
            if row is None or row.outcome != "interject" or row.task_id is not None:
                await self._finish(session, ctx, "succeeded", None, {"skipped": "decided"})
                return
            if bot is None or not bot.enabled or bot.group_observe != "on":
                await self._finish(session, ctx, "cancelled", "observe_off")
                return
            rivals = await self._same_message(session, row)
            if all(r.id != row.id for r in rivals):
                rivals.append(row)
            taken = any(r.task_id is not None for r in rivals if r.id != row.id)
            waiting = [r for r in rivals if r.outcome == "interject" and r.task_id is None]
            best = min(waiting, key=lambda r: (-(r.probability or 0.0), r.id))
            if taken or best.id != row.id:
                row.outcome = "yielded"
            elif await self._busy(session, bot.id, chat_id):
                row.outcome = "busy"
            else:
                anchor = ctx.task.payload.get("anchor_event_id")
                since = ctx.task.payload.get("since")
                turn = await self._enqueue_turn(
                    session,
                    bot,
                    chat_id,
                    anchor,
                    row.id,
                    datetime.fromisoformat(since) if since else None,
                )
                row.task_id = turn.id if turn else None
            await self._finish(
                session, ctx, "succeeded", None, {"outcome": row.outcome, "decision_id": row.id}
            )
        ctx.log.info("group_observe_picked", outcome=row.outcome, rivals=len(rivals) - 1)

    async def _mentioned(self, session: Any, bot_id: Any, chat_id: str, since: datetime) -> bool:
        """这一批里有没有 @ 调度员、入站时交给调度的消息（见 `group_observe.note`）。"""
        found = await session.scalar(
            select(Task.id)
            .join(InboundEvent, InboundEvent.id == Task.inbound_event_id)
            .where(
                Task.bot_id == bot_id,
                Task.kind == "group_observe",
                Task.session_key == group_observe.task_session_key(chat_id),
                Task.payload["mentioned"].astext == "true",
                # 这一批的起点和消息的 received_at 是同一个数据库时间（见 `note`）。
                InboundEvent.received_at >= since,
            )
            .limit(1)
        )
        return found is not None

    async def _awaited(
        self, session: Any, bot: Bot, chat_id: str, since: datetime, now: datetime
    ) -> list[str]:
        """这一批里说话的人，正被调度员交接出去或牵头的哪几件事等着（任务编号）。

        等着的人见 `progress.awaited_users`：被问的人、代表人；办完不久、还留着要人处理的事时
        是代表人。
        """
        roots = await session.scalars(
            select(WorkTask)
            .where(
                WorkTask.chat_id == chat_id,
                WorkTask.source == "dispatch",
                WorkTask.dispatcher_bot_id == bot.id,
                # 它牵头的，和它交给员工、正等人补充或确认的。
                WorkTask.parent_id.is_(None),
                or_(WorkTask.closed_at.is_(None), WorkTask.closed_at >= now - AWAITED_AFTER_DONE),
            )
            .order_by(WorkTask.id.desc())
            .limit(dispatch.RECENT_TASKS)
        )
        waiting: dict[Any, list[str]] = {}
        for root in roots:
            for user_id in await progress.awaited_users(session, root):
                waiting.setdefault(user_id, []).append(root.code)
        if not waiting:
            return []
        identities = await session.execute(
            select(UserIdentity.platform_user_id, UserIdentity.user_id).where(
                UserIdentity.platform == bot.platform, UserIdentity.user_id.in_(waiting)
            )
        )
        people = {pid: user_id for pid, user_id in identities}
        if not people:
            return []
        senders = await session.scalars(
            select(InboundEvent.sender_platform_user_id).where(
                InboundEvent.bot_id == bot.id,
                InboundEvent.chat_id == chat_id,
                InboundEvent.kind == "message",
                InboundEvent.received_at >= since,
                InboundEvent.sender_platform_user_id.in_(people),
            )
        )
        return sorted({code for pid in senders for code in waiting[people[pid]]})

    async def _has_rivals(self, session: Any, bot: Bot, chat_id: str) -> bool:
        """这个群里还有别的机器人开着旁听（on）。"""
        count = await session.scalar(
            select(func.count())
            .select_from(GroupObserveState)
            .join(Bot, Bot.id == GroupObserveState.bot_id)
            .where(
                GroupObserveState.chat_id == chat_id,
                GroupObserveState.bot_id != bot.id,
                Bot.enabled.is_(True),
                Bot.platform == "feishu",
                Bot.group_observe == "on",
            )
        )
        return bool(count)

    async def _has_dispatcher(self, session: Any, bot: Bot, chat_id: str, since: datetime) -> bool:
        """这个群里有开着旁听的调度员，且它也收到了这一批消息（还在群里）。"""
        count = await session.scalar(
            select(func.count())
            .select_from(GroupObserveState)
            .join(Bot, Bot.id == GroupObserveState.bot_id)
            .where(
                GroupObserveState.chat_id == chat_id,
                GroupObserveState.bot_id != bot.id,
                GroupObserveState.last_message_at >= since - DISPATCHER_SEEN_SLACK,
                Bot.enabled.is_(True),
                Bot.platform == "feishu",
                Bot.group_observe != "off",
                Bot.group_role == "dispatcher",
            )
        )
        return bool(count)

    async def _same_message(
        self, session: Any, row: GroupObserveDecision
    ) -> list[GroupObserveDecision]:
        """各机器人对同一条飞书消息（message_id 全企业一致）的 on 判断，含自己这条。"""
        message_id = (
            select(InboundEvent.platform_msg_id)
            .where(InboundEvent.id == row.event_id)
            .scalar_subquery()
        )
        stmt = (
            select(GroupObserveDecision)
            .join(InboundEvent, InboundEvent.id == GroupObserveDecision.event_id)
            .where(
                GroupObserveDecision.chat_id == row.chat_id,
                GroupObserveDecision.mode == "on",
                GroupObserveDecision.created_at >= row.created_at - timedelta(minutes=10),
                InboundEvent.platform_msg_id == message_id,
            )
        )
        return list(await session.scalars(stmt))

    async def _busy(self, session: Any, bot_id: Any, chat_id: str) -> bool:
        return bool(await tasks.open_for_session(session, bot_id, chat_id, "chat"))

    async def _enqueue_turn(
        self,
        session: Any,
        bot: Bot,
        chat_id: str,
        event_id: int | None,
        decision_id: int,
        since: datetime | None,
        *,
        origin: str = "observe",
        session_key: str | None = None,
        solo: bool = False,
        mentioned: bool = False,
        awaited: list[str] | None = None,
    ) -> Task | None:
        event = await session.get(InboundEvent, event_id) if event_id else None
        if event is None:
            return None
        return await enqueue(
            session,
            NewTask(
                bot_id=bot.id,
                kind="chat",
                payload={
                    "message": event.payload,
                    "bot_key": bot.bot_key,
                    "platform_user_id": event.sender_platform_user_id,
                    "origin": origin,
                    "observe_decision_id": decision_id,
                    # 这一批的起点：回合里把它之后的群消息标成【新】，一并处理。
                    **({"observe_since": since.isoformat()} if since else {}),
                    **({"solo": True} if solo else {}),
                    **({"mentioned": True} if mentioned else {}),
                    **({"awaited": awaited} if awaited else {}),
                },
                session_key=session_key or chat_id,
                inbound_event_id=event.id,
                dedupe_key=f"observe-turn:{decision_id}",
            ),
        )

    async def _to_task_group(
        self,
        session: Any,
        ctx: TaskContext,
        bot: Bot,
        chat_id: str,
        event_id: int,
        mode: str,
        lines: list[group_observe.Line],
        *,
        speak: bool,
    ) -> bool:
        heard = [
            line
            for line in lines
            if line.new and line.sender_kind == "human" and line.event_id is not None
        ]
        if not heard:
            return False
        lead = await group_manage.group_lead(session, bot, chat_id)
        if lead is None:
            return False
        anchor = heard[-1]
        inbound = await session.get(InboundEvent, anchor.event_id)
        pid = str(inbound.sender_platform_user_id or "") if inbound is not None else ""
        speaker = (
            await session.scalar(
                select(User)
                .join(UserIdentity, UserIdentity.user_id == User.id)
                .where(UserIdentity.platform == "feishu", UserIdentity.platform_user_id == pid)
            )
            if pid
            else None
        )
        note = "\n".join(f"{line.sender}：{line.text}" for line in heard)
        # 代表人锁定（开发类任务群固定技术负责人）时，这一批里只要有两位负责人之外的人说话，
        # 就是一轮讨论汇总：不以谁的身份做事，要动手的请技术负责人确认
        # （见 dispatch.DISCUSSION_NOTE）。需求负责人的话直接交给调度员
        # （见 dispatch.speaks_directly）。
        discussion: list[str] | None = None
        if lead.principal_pinned:
            ids = [await self._sender_id(session, line.event_id) for line in heard]
            if any(
                uid != lead.principal_user_id and not dispatch.speaks_directly(lead, uid)
                for uid in ids
            ):
                discussion = list(dict.fromkeys(str(uid) for uid in ids if uid))
        row = await self._record(session, bot, chat_id, event_id, mode, "task_group")
        codes, _ = await dispatch.record(
            session,
            plan=dispatch.Plan(action="append", task_code=lead.code, note=note),
            dispatcher=bot,
            chat_id=chat_id,
            event_id=anchor.event_id,
            requester_id=speaker.id if speaker is not None else None,
            requester_name=name_of(speaker) if speaker is not None else anchor.sender,
            staff=[],
            decision_id=row.id,
            chat_task_id=ctx.task.id,
            live=True,
            requester_pid=pid,
            base_url=ctx.public_base_url,
            discussion=discussion,
            silent=not speak,
        )
        row.dispatch = {
            "plan": {"action": "append", "task_code": lead.code, "note": note},
            "codes": codes,
            "shortcut": "task_group",
            **({} if speak else {"silent": True}),
        }
        await self._finish(session, ctx, "succeeded", None, {"task_group": lead.code})
        return True

    @staticmethod
    async def _sender_id(session: Any, event_id: int | None) -> uuid.UUID | None:
        """一条群消息的发言人对应的成员；认不出来时为 None。"""
        inbound = await session.get(InboundEvent, event_id) if event_id else None
        pid = str(inbound.sender_platform_user_id or "") if inbound is not None else ""
        if not pid:
            return None
        found: uuid.UUID | None = await session.scalar(
            select(UserIdentity.user_id).where(
                UserIdentity.platform == "feishu", UserIdentity.platform_user_id == pid
            )
        )
        return found

    async def _record(
        self,
        session: Any,
        bot: Bot,
        chat_id: str,
        event_id: int,
        mode: str,
        outcome: str,
        *,
        decision: decider_mod.Decision | None = None,
        state: dict[str, Any] | None = None,
    ) -> GroupObserveDecision:
        row = GroupObserveDecision(
            bot_id=bot.id,
            chat_id=chat_id,
            event_id=event_id or None,
            mode=mode,
            outcome=outcome,
            probability=decision.probability if decision else None,
            model=decision.model if decision else None,
            latency_ms=decision.latency_ms if decision else None,
            input_tokens=decision.input_tokens if decision else None,
            state=state or {},
        )
        session.add(row)
        await session.flush()
        return row

    async def _finish(
        self,
        session: Any,
        ctx: TaskContext,
        status: str,
        error_code: str | None,
        result: dict[str, Any] | None = None,
    ) -> None:
        await tasks.finish(
            session,
            ctx.task.id,
            status=status,
            error_code=error_code,
            result=result,
            only_active=True,
            bot_id=ctx.task.bot_id,
        )
        await session.commit()
