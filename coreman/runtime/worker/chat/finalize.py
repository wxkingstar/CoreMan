"""收尾阶段：抢终态、额度后处理、提问卡片、终稿投递与 chat_logs。"""

from __future__ import annotations

import asyncio
import re
import time
import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.api_tasks.service import SILENT_KEY
from coreman.core.bots import auto_switch
from coreman.core.bots.permissions import can_switch_relay
from coreman.core.bus import outbox, streams, tasks
from coreman.core.chat import chat_logs, interactions, liveness, sessions, solo_group
from coreman.core.chat.chat_logs import ChatLogEntry
from coreman.core.chat.rate_limit import (
    RATE_LIMITED_CODE,
    countdown,
    is_rate_limited,
    quota_table,
    quota_warning,
    strip_rate_limit_notice,
)
from coreman.core.db import outage
from coreman.core.db.models import (
    BackgroundRun,
    Bot,
    BotMember,
    RelayServer,
    Task,
    User,
    WorkTask,
)
from coreman.core.i18n.messages import msg
from coreman.core.logging import failure_fields
from coreman.core.relay.accounts import note_limit_hit
from coreman.core.relay.client import (
    RelayBusyError,
    RelayError,
    RelayInterruptedError,
    UnsandboxedPoolRequest,
    WorkspacePrepareError,
)
from coreman.core.relay.custom_providers import load_bindings
from coreman.core.relay.labels import load_nodes, relay_label, signed_in
from coreman.core.relay.observations import HealthObservation, provider_failure, save_health
from coreman.core.relay.quota import Quota, parse_quota, save_quota
from coreman.core.runtime_nodes.transport import RuntimeQueueTimeout
from coreman.core.wecom.cards import (
    choice_card,
    make_choice_prefix,
    make_ratelimit_prefix,
    question_task_id,
    switch_offer_card,
)
from coreman.runtime.worker.chat.base import ChatStageBase
from coreman.runtime.worker.chat.models import Outcome, Prepared, Verdict
from coreman.runtime.worker.chat.records import log_entry, recorded
from coreman.runtime.worker.chat.reply_files import ReplyFiles, unlink
from coreman.runtime.worker.context import TaskContext


def never_reached_node(error: BaseException | None) -> bool:
    """这一轮的请求确定没有到过节点：排队超时，且撤销时调用仍在排队（节点从没领到）。"""
    cause = error.__cause__ if isinstance(error, RelayBusyError) else None
    return isinstance(cause, RuntimeQueueTimeout) and cause.unclaimed


def quota_exhausted_text(
    text: str,
    now: datetime,
    *,
    locale: str,
    platform: str,
    can_switch: bool,
    auto_resume: bool = False,
) -> str:
    """额度用完的终稿：末尾那句运行时的告示（英文原文）换成给人看的说明——发生了什么、预计何时
    恢复、现在可以怎么办。告示之前已经写出的正文照留。

    恢复时间只在告示里写明了的时候写（带时区的时刻，或「多久之后」），认不出就不写。显示方式同
    自动切换的等待说明（`capacity.waiting_text`）：飞书按看的人的时区显示时刻，其余写还有多久。
    `auto_resume`：这一轮所属的任务已停在等额度、到点平台自动接着做，后一句不叫人重发。
    """
    from coreman.core.work_tasks.wakeups import parse_reset

    kept = strip_rate_limit_notice(text)
    at = parse_reset(text[len(kept) :], now, strict=True)
    if at is None:
        said = msg("quota_exhausted", locale)
    elif platform == "feishu":
        said = msg("quota_exhausted_at", locale, time=liveness.clock(at, now))
    else:
        said = msg("quota_exhausted_in", locale, duration=countdown(at, now, locale))
    if auto_resume:
        said += msg("quota_exhausted_next_task", locale)
    else:
        said += msg("quota_exhausted_next_admin" if can_switch else "quota_exhausted_next", locale)
    return f"{kept}\n\n{said}" if kept else said


# `_record_final` 的结果：判定、是不是这一轮写的终态、后台阶段、要不要不出声、对话记录、
# 对话记录写成了没有。
type Recorded = tuple[Verdict, bool, BackgroundRun | None, bool, ChatLogEntry, bool]


# 撞限记录发生在送达回复之前，最多等这么久（秒）。
OBSERVE_TIMEOUT_SECONDS = 5


def updates_runtime_account_state(request: Any, *, sandboxed: bool) -> bool:
    """Whether this turn may update the instance's health, quota or auto-switch.

    Personal-assistant sandbox turns and external-provider turns must not:
    their stream frames and failures (401/429 included) belong to the sandbox
    or the external gateway, not to the node's subscription account.
    """
    return not sandboxed and request.provider_config is None


class FinalizeStage(ChatStageBase):
    """收尾：抢到终态之后才推送、开卡片、落日志。"""

    def _with_note(self, ctx: TaskContext, text: str, note: str) -> str:
        """把额度表 / 预警接在终稿后面，但让「✅ 任务已完成」继续压尾。

        `_classify` 已经把 ✅ 拼进终稿了，直接追加会变成「✅ 之后还有一大张表」，读起来像
        任务完成之后又出了什么事；剥掉再拼回去，顺序保持「表/预警 → ✅」。
        """
        done = msg("done_suffix", ctx.locale)
        if text.endswith(done):
            return text[: -len(done)] + note + done
        return text + note

    async def _queue_for_quota(
        self,
        session: AsyncSession,
        ctx: TaskContext,
        pre: Prepared,
        verdict: Verdict,
        quota_seen: Quota | None,
    ) -> Verdict:
        """业务系统发起的任务撞了额度：同一会话里另排一轮，到额度重置时用原内容重跑。"""
        if not verdict.final_text or not is_rate_limited(verdict.final_text):
            return verdict
        from coreman.core.api_tasks import quota
        from coreman.core.db.models import ApiTask

        raw = ctx.task.payload.get("api_task_id")
        row = await session.get(ApiTask, uuid.UUID(str(raw)), with_for_update=True) if raw else None
        if row is None or row.task_id != ctx.task.id:
            return verdict
        if quota_seen is not None:
            # 这一轮自己带回来的重置时间先存下，才算得出真正的恢复时间。后面照常再存一次，内容相同。
            await save_quota(session, pre.relay.id, quota_seen)
        now = datetime.now(UTC)
        relay = await session.get(RelayServer, pre.relay.id, populate_existing=True)
        at = await quota.requeue(session, ctx.task, row, relay, now)
        note = quota.notice(at, now) if at is not None else "\n\n" + quota.EXPIRED_MESSAGE
        return replace(verdict, final_text=verdict.final_text + note)

    async def _parked_for_quota(self, session: AsyncSession, pre: Prepared) -> bool:
        """这一轮所属的任务此刻停在等额度、到点由平台自动接着做（`wakeups.park_failed` 停的）。
        只读任务行；不是任务会话的一轮、次数用完没停成的都是 False。"""
        from coreman.core.work_tasks import wakeups
        from coreman.runtime.worker.chat.work import code_of

        code = code_of(pre.intake.session_key)
        row = await session.scalar(select(WorkTask).where(WorkTask.code == code)) if code else None
        return (
            row is not None
            and wakeups.waiting_retry(row)
            and (row.waiting_on or {}).get("reason") == "quota"
        )

    async def _postprocess_rate_limit(
        self, ctx: TaskContext, pre: Prepared, verdict: Verdict
    ) -> tuple[Verdict, dict[str, Any] | None]:
        """额度后处理：触限时把运行时的告示换成给人看的说明，有权切换的人再附额度表、推一张
        切换卡；未触限附预警。只在有终稿的收尾做。

        取消 / 超时那几路不进来：用户根本没拿到模型的回答，一张额度表帮不上任何忙。
        """
        if verdict.log_status not in ("success", "error") or not verdict.final_text:
            return verdict, None
        from coreman.core.api_tasks.service import parse_client_session_key

        if ctx.task.payload.get("api_client"):
            # 业务系统发起的主轮撞额度时排队重跑（见 `_queue_for_quota`），不给额度表和切换卡。
            return verdict, None
        if pre.request.provider_config is not None:
            # 外部供应商自己的限流：留着网关的原话，订阅额度表和切换卡都帮不上。
            return verdict, None
        if parse_client_session_key(pre.intake.session_key) is not None:
            # 业务系统任务的续接轮（求助、凭证、选择卡）不发切换卡，但仍把撞限原文改写成可读说明。
            if verdict.error_code == RATE_LIMITED_CODE and is_rate_limited(verdict.final_text):
                verdict = replace(
                    verdict,
                    final_text=quota_exhausted_text(
                        verdict.final_text,
                        datetime.now(UTC),
                        locale=ctx.locale,
                        platform=pre.intake.bot.platform,
                        can_switch=False,
                    ),
                )
            return verdict, None
        now = datetime.now(UTC)
        limited = is_rate_limited(verdict.final_text)
        async with ctx.session_factory() as session:
            # 切换是写操作：认不出人、或者这个人本来就没权限，额度表和切换卡都不给。
            user = (
                await session.get(User, pre.intake.speaker.user_id)
                if limited and pre.intake.speaker.user_id is not None
                else None
            )
            if user is not None:
                member_ids = set(
                    (
                        await session.execute(
                            select(BotMember.user_id).where(BotMember.bot_id == pre.intake.bot.id)
                        )
                    )
                    .scalars()
                    .all()
                )
                if not can_switch_relay(user, pre.intake.bot, member_ids):
                    user = None
            if limited and verdict.error_code == RATE_LIMITED_CODE:
                # 读终稿的判断到这里都做完了（限流识别、任务等额度、席位记用完、对话记录、
                # 上面的 `limited`），才把告示换掉：它们读到的一直是运行时的原话。
                verdict = replace(
                    verdict,
                    final_text=quota_exhausted_text(
                        verdict.final_text,
                        now,
                        locale=ctx.locale,
                        platform=pre.intake.bot.platform,
                        can_switch=user is not None,
                        auto_resume=await self._parked_for_quota(session, pre),
                    ),
                )
            relays = list(
                (
                    await session.execute(
                        select(RelayServer).where(RelayServer.is_active.is_(True))
                    )
                ).scalars()
            )
            nodes = await load_nodes(session, relays)
            bindings_by_relay = await load_bindings(session, {r.id for r in relays})
            labels = {r.id: relay_label(r, nodes.get(r.runtime_node_id)) for r in relays}
            # 没装或没登录这种 AI 的实例既不列进额度表、也不推荐：额度是旧值，切过去也用不了。
            relays = sorted(
                (
                    r
                    for r in relays
                    if r.id == pre.relay.id
                    or signed_in(
                        r,
                        nodes.get(r.runtime_node_id),
                        bindings_by_relay.get(r.id, []),
                    )
                ),
                key=lambda r: labels[r.id],
            )
            current = next((r for r in relays if r.id == pre.relay.id), None)
            if current is None:
                # 这一轮跑完的工夫实例被下线了：额度数据已经无从谈起，不附表、不发卡。
                return verdict, None
            if not limited:
                note = quota_warning(current, now, ctx.locale)
            elif user is not None:
                note = quota_table(
                    relays, current_id=current.id, now=now, locale=ctx.locale, labels=labels
                )
            else:
                # 各运行时的额度是给能切换的人做决定用的，其他人不附。
                note = ""
            if note:
                verdict = replace(
                    verdict, final_text=self._with_note(ctx, verdict.final_text, note)
                )
            if user is None:
                return verdict, None
            # 推荐目标取自动切换方案里第一个同底座的实例：两个窗口都看，同一个已用完账号的
            # 实例、离线或排空中的节点都不会被推荐。
            try:
                target = await auto_switch.card_target(session, pre.intake.bot, user, now)
            except Exception:  # noqa: BLE001 推荐目标只是锦上添花，出错就当没有合适的、不发卡片
                ctx.log.warning("auto_switch_card_target_failed", exc_info=True)
                target = None
            if target is None:
                return verdict, None
            prefix = make_ratelimit_prefix(
                pre.intake.bot.bot_key, pre.intake.speaker.platform_user_id, now=time.time()
            )
            pct = (
                float(target.rate_limit_7d_used_pct)
                if target.rate_limit_7d_used_pct is not None
                else None
            )
            state = {
                "idx": 0,
                "platform_user_id": pre.intake.speaker.platform_user_id,
                "user_id": str(user.id),
                "current_relay_id": str(current.id),
                "current_name": labels[current.id],
                "target_relay_id": str(target.id),
                "target_name": labels.get(target.id, target.name),
                "target_pct_7d": pct,
                "chat_id": pre.intake.chat_id,
                "chat_type": pre.intake.chat_type,
            }
            await interactions.open_state(
                session,
                bot_id=pre.intake.bot.id,
                kind=interactions.KIND_RELAY_SWITCH,
                scope_key=interactions.choice_scope(
                    pre.intake.bot.id, pre.intake.speaker.platform_user_id
                ),
                state=state,
                task_id_prefix=prefix,
                # 30 分钟后作废：额度数据早就换过几轮，那时候再按这张卡切是照着陈数据切。
                expires_at=now + timedelta(minutes=30),
            )
            await session.commit()
        ctx.log.info("relay_switch_offered", target=target.name, prefix=prefix)
        return verdict, switch_offer_card(
            task_id=question_task_id(prefix, 0),
            current_name=labels[current.id],
            target_name=labels.get(target.id, target.name),
            pct_text=f"{pct:.0f}%" if pct is not None else msg("rl_pct_unknown", ctx.locale),
            icon_url=await self._icon_url(ctx),
            locale=ctx.locale,
        )

    async def _observe_auto_switch(self, ctx: TaskContext, pre: Prepared, out: Outcome) -> None:
        """这一轮撞了限：全平台自动切换为「只记录」时，记下此刻会把这位员工换到哪。只记录，
        什么都不动；出错或超时只记日志，不影响这一轮收尾（这一步在送达回复之前，不能拖慢）。
        「开」时不记这一条：自动切换自己记它实际做了什么。"""

        async def record() -> None:
            mode = await auto_switch.mode(ctx.settings_store)
            if mode != "observe":
                return
            async with ctx.session_factory() as session:
                bot = await session.get(Bot, pre.intake.bot.id)
                if bot is None:
                    return
                await auto_switch.observe(
                    session,
                    bot,
                    relay_id=pre.relay.id,
                    seat_id=out.runtime_seat_id,
                    trigger="limit_hit",
                    mode=mode,
                    now=datetime.now(UTC),
                )
                await session.commit()

        try:
            await asyncio.wait_for(record(), timeout=OBSERVE_TIMEOUT_SECONDS)
        except Exception:  # noqa: BLE001 只是记录，失败或超时都不能影响这一轮
            ctx.log.warning("auto_switch_observe_failed", exc_info=True)

    async def _finalize(self, ctx: TaskContext, pre: Prepared, out: Outcome) -> None:
        verdict = self._classify(ctx, pre, out)
        pre.writer.thinking.add_end(msg("thinking_end", ctx.locale))
        supervisor = pre.supervisor
        elapsed = int(ctx.clock() - pre.started_clock)
        # 和点暂停、交回上级这些同时改同一件任务时可能互相等：只重跑这一个事务，发消息都在它之后。
        # 库短暂不可用时等它恢复再记：活已经干完，记成失败会让人再发一次、把做过的事重做一遍。
        written: list[Recorded] = []
        verdict, owned, run, collaboration_silent, entry, logged = await outage.settle(
            lambda: self._record_final(ctx, pre, out, verdict, written), what="finalize"
        )
        sandboxed = pre.request.sandbox
        external_provider = not updates_runtime_account_state(pre.request, sandboxed=sandboxed)
        if not owned:
            ctx.log.warning("task_already_finalized", status=verdict.task_status, elapsed_s=elapsed)
            return
        if verdict.error_code == RATE_LIMITED_CODE and not external_provider:
            await self._observe_auto_switch(ctx, pre, out)
            # 任务会话的一轮：任务已停在等额度，先试自动切换，换成了就提前接着做。
            await self._work_after_limit(ctx, pre, out)
        if run is not None:
            from coreman.core.chat import background_runs

            pre.writer.set_background(background_runs.view(run))
        elif not out.live_joined:
            # 没进后台阶段（被停、出错）：主回合里收到过的后台任务快照不再画区块。
            pre.writer.set_background(None)
        # 节点失联、读超时、硬超时这类中断：卡片标红、群里 @ 提问人（网关按 activity 处理）。
        pre.writer.interrupted = liveness.interrupt_reason(
            verdict.error_code, verdict.error_message
        )
        if collaboration_silent:
            await pre.writer.complete(verdict.final_text)
            if not logged:
                ctx.chat_logs.submit_finish(entry)
            if ctx.task.payload.get("work_silent") and not ctx.task.payload.get(SILENT_KEY):
                # 子任务的一轮不出声，但它暂存的写操作要有人确认：卡照样发给以其身份做事的人。
                await self._release_writes(ctx, pre, verdict)
            return
        if ctx.task.payload.get("origin") == "observe":
            await self._finish_observe(ctx, pre, verdict, out)
            if not logged:
                ctx.chat_logs.submit_finish(entry)
            return
        if ctx.task.payload.get("origin") == "dispatch":
            await self._finish_dispatch(ctx, pre, verdict, out)
            if not logged:
                ctx.chat_logs.submit_finish(entry)
            return
        logged_text = ctx.final_text = verdict.final_text
        verdict = await self._switch_notice(ctx, pre, verdict)
        # 撞限且自动切换接手了：终稿只有一行状态，不附额度表、不发切换卡。
        continued = await self._continue_after_limit(ctx, pre, verdict, out)
        offer: dict[str, Any] | None = None
        if continued is not None:
            verdict = continued
        else:
            verdict, offer = await outage.settle(
                lambda: self._postprocess_rate_limit(ctx, pre, verdict), what="finalize_quota"
            )
        verdict = await outage.settle(
            lambda: self._attach_files(ctx, pre, verdict, out), what="finalize_files"
        )
        from coreman.core.api_tasks.service import parse_client_session_key

        if parse_client_session_key(pre.intake.session_key) is not None and verdict.final_text:
            # 业务系统发起的独立会话（含求助、凭证、选择卡续接轮）：回复发在私聊或群里，
            # 尾注说明它不在那里的对话上下文中；群承接模式在群主会话里跑的不加。
            verdict = replace(
                verdict, final_text=verdict.final_text + msg("api_push_footer", ctx.locale)
            )
        # 待答状态与卡片排在抢到终态之后：被 reaper 收过尾的那一轮已经告诉用户「异常中断」，
        # 再开一轮提问就是让用户对着一张没人接的卡片作答。
        card = (
            await outage.settle(
                lambda: self._open_choice(ctx, pre, out.questions), what="finalize_choice"
            )
            if verdict.log_status == "ask_user" and out.questions
            else None
        )
        # 触限时模型不会同时提问，两张卡不会真的打架；真撞上了以切换卡为准——额度没了，
        # 那一轮问答无论怎么答都跑不起来。
        card = offer or card
        if out.reason == "hard_ttl":
            # 硬 TTL 是「被掐掉」，不是完成：只发终止通知，不发 ✅ 完成推送。
            await supervisor.on_expired(resumable=out.saw_event)
            await pre.writer.complete(verdict.final_text, pending_card=card)
        elif supervisor.switched:
            # 只有真成功才配 ✅：出错 / 超时 / 被停都走不冠完成前缀的那条路。
            await supervisor.on_finish(
                verdict.final_text,
                success=verdict.log_status == "success",
                waiting=verdict.log_status == "ask_user",
            )
            await pre.writer.complete(verdict.final_text, pending_card=card)
            # 网关早就不跟这条流了，它那条「finish 之后发卡片」的路不会再走：卡片得自己送。
            await self._queue_card(ctx, pre, card)
        else:
            # 先 complete 再看它带回来的投递状态：这样「网关翻 proactive」与「worker 收尾」
            # 无论谁先，终稿都只由后手那一边负责送达，不会两边都以为对方会送。
            done = await pre.writer.complete(verdict.final_text, pending_card=card)
            await self._push_if_proactive(ctx, pre, verdict, done, card)
            if run is None:
                # 进了后台阶段的不算做完：完成由后台逐条回复。
                await self._notify_long_task(ctx, pre, verdict, done, elapsed)
        # 额度表 / 预警是抢到终态之后才接上的，记录里的回复要补成用户实际收到的这一份。
        # 续跑排上了的除外：记录留着被打断那一轮真的回过的话，续跑那一轮要据此告诉模型做到了哪
        # （用户看到的那行状态不是模型说的）。
        # 额度告示换成了给人看的说明的也除外：运行时的原话留在记录里，供排查。
        kept = continued is not None or (
            is_rate_limited(logged_text) and not is_rate_limited(verdict.final_text)
        )
        if not logged:
            # 同事务里没写成（已记告警）：交给写入端事后补写；中途出错没走到这里的，由巡检结掉。
            ctx.chat_logs.submit_finish(
                entry if kept else replace(entry, response_content=ctx.redact(verdict.final_text))
            )
        elif not kept and verdict.final_text != logged_text:
            ctx.chat_logs.submit_amend(
                ctx.task.id, ctx.redact(verdict.final_text), bot_id=ctx.task.bot_id
            )
        ctx.log.info(
            "task_finished",
            status=verdict.log_status,
            elapsed_s=elapsed,
            events=out.counted,
            tools=len(out.tools),
        )
        await self._release_writes(ctx, pre, verdict)
        await outage.settle(lambda: self._after_finalize(ctx, pre, verdict), what="finalize_after")
        await self._release_marks(ctx, pre)

    async def _record_final(
        self,
        ctx: TaskContext,
        pre: Prepared,
        out: Outcome,
        verdict: Verdict,
        written: list[Recorded],
    ) -> Recorded:
        """一轮的终态、任务状态、额度与对话记录，都在一个事务里。返回收尾后面几步要用的。

        `written`：上一遍走到提交时的结果。提交时断开连接，可能其实已经写进去了：重跑时任务已是
        那一遍写的终态，就沿用它的结果，不当成被看护收走。
        """
        intake = pre.intake
        # 收尾的第一件事是抢终态：守卫没过说明 reaper 已经替这个任务写过终态、也已经告诉过
        # 用户「异常中断」。那时候再推送、再改写终稿、再补一条 chat_log，用户会收到两份自相
        # 矛盾的回答，管理台也会多一条假成功记录——所以就此收手，一个字都不再落。
        async with ctx.session_factory() as session:
            # Same lock order as timeout/stop: collaboration first, then its task.
            # Otherwise a simultaneous B completion and human stop can deadlock.
            if intake.bot.platform == "feishu":
                from coreman.core.db.models import BotCollaboration

                cid = ctx.task.payload.get("collaboration_id")
                condition = (
                    BotCollaboration.id == uuid.UUID(cid)
                    if cid
                    else BotCollaboration.source_task_id == ctx.task.id
                )
                await session.scalar(select(BotCollaboration).where(condition).with_for_update())
                from coreman.core.db.models import HumanCollaboration

                hid = ctx.task.payload.get("human_collaboration_id")
                await session.scalar(
                    select(HumanCollaboration)
                    .where(
                        HumanCollaboration.id == uuid.UUID(hid)
                        if hid
                        else HumanCollaboration.source_task_id == ctx.task.id
                    )
                    .with_for_update()
                )
            # Cancellation wins even when it lands between the last SSE frame and finalization.
            current = await session.get(Task, ctx.task.id, with_for_update=True)
            if current is not None and written and recorded(current, written[0][0]):
                return written[0]
            if current and current.cancel_requested_at:
                verdict = self._classify(
                    ctx, pre, replace(out, cancelled=True, reason=current.cancel_reason)
                )
            elif current and current.payload.get("collaboration_handoff") and not out.cancelled:
                # Registration is durable; EOF before the next poll must not undo accepted help.
                verdict = self._classify(ctx, pre, replace(out, collaboration_handoff=True))
            owned = await tasks.finish(
                session,
                ctx.task.id,
                status=verdict.task_status,
                error_code=verdict.error_code,
                error_message=verdict.error_message,
                only_active=True,
                bot_id=ctx.task.bot_id,
            )
            # 个人助理在沙箱里的一轮：流里的额度、运行时、报错帧都可能是沙箱里的进程伪造的，不拿来改
            # 实例的额度与健康记录（这一轮自己的用量照常记进它的对话记录）。
            sandboxed = pre.request.sandbox
            # 外部模型供应商的一轮走平台下发的 provider_config，报错/额度属于外部
            # 网关，不是节点上订阅账号的健康与额度：不写实例健康状态与订阅额度。
            external_provider = not updates_runtime_account_state(pre.request, sandboxed=sandboxed)
            quota = None if sandboxed or external_provider else _quota_of(out)
            if owned and ctx.task.payload.get("api_client"):
                verdict = await self._queue_for_quota(session, ctx, pre, verdict, quota)
            # 流里收到了 background 帧、请求也没被我们断开：进程已经在后台阶段，不论这一轮怎么
            # 收尾都要记下来，否则进程没人看着、本人下一条消息也会被写进一个平台不知道的进程。
            run = (
                await self._enter_background(session, ctx, pre, out)
                if owned
                and out.background
                and not out.live_joined
                and not out.cancelled
                and pre.request.live_owner
                else None
            )
            if run is not None and verdict.task_status == "cancelled":
                # 停下落在最后一帧和收尾之间：后台任务一并停掉。
                from coreman.core.chat import background_runs

                await background_runs.request_close(session, run, "user")
            collaboration_silent = False
            if owned and intake.bot.platform == "feishu":
                from coreman.runtime.worker.chat.collaboration import final_transition

                verdict, collaboration_silent = await final_transition(session, ctx, pre, verdict)
                from coreman.runtime.worker.chat import human_collaboration

                verdict = await human_collaboration.final_transition(session, ctx, pre, verdict)
                from coreman.runtime.worker.chat import work

                done_suffix = msg("done_suffix", ctx.locale)
                held, state = (
                    # 任务的一轮说完一句、后台任务还在跑：这句多半是「在等」，结果等后台阶段收尾
                    # 再交回任务（background_handback），这里只写状态行。
                    await work.hold_for_background(session, ctx, intake)
                    if run is not None and verdict.task_status != "cancelled"
                    else (False, None)
                )
                if held:
                    assert run is not None
                    run.handback = True
                else:
                    state = await work.final_transition(session, ctx, intake, verdict, done_suffix)
                if (
                    state
                    and not ctx.task.payload.get("work_silent")
                    and verdict.final_text.endswith(done_suffix)
                ):
                    # 任务会话的回合：末尾写这件事此刻的状态，不写「回复已生成」——派出子任务、
                    # 在等结果的一轮看起来不该像办完了。
                    verdict = replace(
                        verdict,
                        final_text=verdict.final_text.removesuffix(done_suffix) + f"\n\n{state}",
                    )
                # 子任务的一轮不出声：结果已经由平台交回上级任务。
                collaboration_silent = collaboration_silent or bool(
                    ctx.task.payload.get("work_silent")
                )
            # 静默执行的业务系统任务：结果只经查询接口返回，私聊里什么都不发。
            api_silent = bool(ctx.task.payload.get(SILENT_KEY))
            collaboration_silent = collaboration_silent or api_silent
            entry = (
                log_entry(
                    ctx,
                    intake,
                    status=verdict.log_status,
                    relay_session_id=pre.info.relay_session_id,
                    response_content=verdict.final_text,
                    tools_used=out.tools,
                    tool_trace=out.tool_trace,
                )
                # 协作 helper 的回答只是交给平台解析的 JSON；子任务、静默的业务系统任务是完整的
                # 一轮，用量照常记。
                if collaboration_silent
                and not ctx.task.payload.get("work_silent")
                and not api_silent
                else log_entry(
                    ctx,
                    intake,
                    status=verdict.log_status,
                    relay_session_id=pre.info.relay_session_id,
                    response_content=verdict.final_text,
                    tools_used=out.tools,
                    tool_trace=out.tool_trace,
                    error_code=verdict.error_code,
                    error_message=verdict.error_message,
                    usage=out.usage,
                    content=pre.content,
                )
            )
            # 额度来自本轮实际请求，比 Agent 定时上报新；写在这里，下面的额度预警读到的就是它。
            if owned and quota is not None:
                await save_quota(session, pre.relay.id, quota)
            model_overridden = pre.intake.model != pre.intake.bot.model
            if (
                owned
                and not sandboxed
                and not external_provider
                and verdict.error_code == RATE_LIMITED_CODE
            ):
                # 撞限也是一次观测：给这一轮所用席位的账号记下「已用完」。放在保存额度之后，
                # 这一轮自己带回的用量不会把刚记下的状态清掉。
                # 节点没在流里报席位（未升级）时按开流时的当前席位记：这一轮进行中席位可能被换走，
                # 按收尾时的当前席位记会把换过去的新账号标成用完。
                await note_limit_hit(
                    session,
                    pre.relay.id,
                    out.runtime_seat_id or ctx.dispatch_seat_id,
                    require_high_usage=model_overridden,
                )
            # Actual provider output proves inference; cancellations, queue
            # waits and business/tool failures do not prove a model failure.
            observation = None
            if sandboxed or external_provider:
                pass
            elif (
                owned
                and not out.cancelled
                and not out.relay_error
                and out.error is None
                and not out.collaboration_handoff
                and verdict.log_status in ("success", "ask_user")
                and (out.text_events > 0 or out.ask_user)
            ):
                observation = HealthObservation(
                    status="healthy",
                    check_kind="conversation",
                    requested_model=pre.request.model,
                    model=out.actual_model,
                    seat_id=out.runtime_seat_id,
                    reply_verified=True,
                )
            elif (
                owned
                and not out.cancelled
                and not out.refused
                and not isinstance(
                    out.error,
                    (
                        RelayBusyError,
                        RelayInterruptedError,
                        UnsandboxedPoolRequest,
                        WorkspacePrepareError,
                    ),
                )
                and (
                    out.relay_error
                    or (out.finish_reason == "error" and verdict.log_status == "error")
                    or isinstance(out.error, RelayError)
                )
            ):
                status, code, detail = provider_failure(
                    str(out.relay_error_text or out.error or verdict.error_message or "")
                )
                # 单轮指定非默认模型触发的模型级失败/限额不把 Runtime 写 down，
                # 避免连坐同节点其他员工；账号受限与认证失败照常写入。
                if not (
                    model_overridden
                    and code in ("model_request_failed", "quota_limited", "rate_limited")
                ):
                    observation = HealthObservation(
                        status=status,
                        error_code=code,
                        detail=detail,
                        check_kind="conversation",
                        requested_model=pre.request.model,
                        seat_id=out.runtime_seat_id,
                    )
            if observation is not None:
                await save_health(session, pre.relay.id, observation)
            if pre.request.transcript is not None and never_reached_node(out.error):
                # 排队超时、确定没有节点领到：交接编号作废，下一轮还能续上一份转录。
                from coreman.core.assistants import transcripts

                await transcripts.release(
                    session,
                    bot_id=intake.bot.id,
                    session_id=pre.info.relay_session_id,
                    transfer=uuid.UUID(pre.request.transcript["transfer"]),
                )
            # 记录与任务同一事务结束：不会出现任务结束了、记录还停在进行中。
            logged = owned and await chat_logs.finish_turn(session, entry)
            if (
                owned
                and pre.info.inherited_from is not None
                and verdict.log_status in ("success", "ask_user")
            ):
                await sessions.settle_carry(
                    session,
                    bot_id=intake.bot.id,
                    session_key=intake.session_key,
                    relay_session_id=pre.info.relay_session_id,
                )
            if (
                owned
                and pre.info.forked_from is not None
                and verdict.log_status in ("success", "ask_user")
            ):
                await sessions.settle_fork(
                    session,
                    bot_id=intake.bot.id,
                    session_key=intake.session_key,
                    relay_session_id=pre.info.relay_session_id,
                )
            # 这一轮有没有被节点确认做状态镜像：和上一轮不一样才写（开关关着时两边都是否，不写）。
            # 沙箱里的帧不可信，按没有算。没收到节点首帧（runtime_seat_id 空）的轮次不知道镜像
            # 还在不在，不写。记不上不能影响这一轮的收尾，所以单独放进保存点。
            mirrored = out.state_mirrored and not sandboxed
            if owned and out.runtime_seat_id is not None and mirrored != pre.info.state_mirrored:
                try:
                    async with session.begin_nested():
                        await sessions.note_state_mirror(
                            session,
                            bot_id=intake.bot.id,
                            session_key=intake.session_key,
                            relay_session_id=pre.info.relay_session_id,
                            mirrored=mirrored,
                        )
                except Exception:
                    ctx.log.warning("state_mirror_note_failed", exc_info=True)
            result = (verdict, owned, run, collaboration_silent, entry, logged)
            written[:] = [result] if owned else []
            await session.commit()
        return result

    async def _finish_observe(
        self, ctx: TaskContext, pre: Prepared, verdict: Verdict, out: Outcome
    ) -> None:
        """插话回合收尾：只有成功且 agent 没有改主意才发；出错、被停一律不在群里出声。

        两个例外不能没下文：跑太久被停下时，改发一句认领（要花时间，@ 它再接着做）；
        已经回过「我看一下」的，改主意或出错也补一句交代。它在这个群第一次主动说话时，
        末尾附上旁听说明（会看群消息、怎么让它安静）。
        """
        from coreman.core.chat import group_observe
        from coreman.core.db.models import GroupObserveDecision, GroupObserveState

        # 成功的终稿带着「✅ 回复已生成」：主动插话不要这句（话少），判断「不说话」也要先剥掉它。
        body = verdict.final_text.removesuffix(msg("done_suffix", ctx.locale)).strip()
        success = verdict.log_status == "success"
        outcome = "sent" if success else "failed"
        text: str | None = None
        if out.reason == "observe_timeout":
            text = msg("observe_timeout", ctx.locale)
        elif success and body and group_observe.NO_REPLY not in body:
            text = body
        else:
            outcome = "vetoed" if success else "failed"
            if out.observe_acked:
                text = msg("observe_ack_vetoed" if success else "observe_ack_failed", ctx.locale)
        bot = pre.intake.bot

        async def first_time() -> bool:
            async with ctx.session_factory() as session:
                state = await session.get(GroupObserveState, (bot.id, pre.intake.chat_id))
                return state is not None and state.last_interjected_at is None

        if text is not None and await outage.settle(first_time, what="observe_state"):
            text += "\n\n" + msg("observe_intro", ctx.locale, name=bot.name)
        sent = text if text is not None else group_observe.NO_REPLY
        done = await pre.writer.complete(sent)
        if text is not None:
            await self._push_if_proactive(ctx, pre, replace(verdict, final_text=sent), done)

        async def record() -> None:
            async with ctx.session_factory() as session:
                decision_id = ctx.task.payload.get("observe_decision_id")
                row = await session.get(GroupObserveDecision, decision_id) if decision_id else None
                if row is not None:
                    row.outcome = outcome
                if text is not None:
                    await group_observe.mark_spoke(session, bot.id, pre.intake.chat_id)
                await session.commit()

        await outage.settle(record, what="observe_outcome")
        ctx.log.info(
            "observe_turn_finished",
            spoke=text is not None,
            status=verdict.log_status,
            reason=out.reason,
            acked=out.observe_acked,
        )

    async def _finish_dispatch(
        self, ctx: TaskContext, pre: Prepared, verdict: Verdict, out: Outcome
    ) -> None:
        """调度回合收尾：校验调度员的决定并记录。试运行只记成 shadow 任务，群里什么也不发；
        开启时任务交给执行员工，群里回原消息一行（分派、补充给谁，问一句，或单人群里直接回一句）。出错不出声，
        只有运行时额度用完例外：开启时在群里说明一次（同一个群一小时内不重复），否则没人知道为什么没人接。"""
        from coreman.core.chat import group_observe

        intake = pre.intake
        live = group_observe.dispatch_live(
            intake.bot.group_observe,
            mentioned=bool(ctx.task.payload.get("mentioned")),
            solo=bool(ctx.task.payload.get("solo")),
        )
        # 叫停一件事和它那一轮收尾可能同时发生、互相等：整个事务重跑一遍，发消息都在它之后。
        line, result, outcome = await outage.settle(
            lambda: self._record_dispatch(ctx, pre, verdict, out, live), what="dispatch"
        )
        sent = line or group_observe.NO_REPLY
        done = await pre.writer.complete(sent)
        if line:
            await self._push_if_proactive(ctx, pre, replace(verdict, final_text=sent), done)

            async def spoke() -> None:
                async with ctx.session_factory() as session:
                    await group_observe.mark_spoke(session, intake.bot.id, intake.chat_id)
                    await session.commit()

            await outage.settle(spoke, what="dispatch_spoke")
        ctx.log.info(
            "dispatch_turn_finished", outcome=outcome, codes=result.get("codes"), spoke=bool(line)
        )

    async def _record_dispatch(
        self, ctx: TaskContext, pre: Prepared, verdict: Verdict, out: Outcome, live: bool
    ) -> tuple[str | None, dict[str, Any], str]:
        """核对并记下调度员的决定，返回回在群里的一行、记下的内容和结果。"""
        from coreman.core.chat import dispatch
        from coreman.core.db.models import GroupObserveDecision

        intake = pre.intake
        line: str | None = None
        result: dict[str, Any] = {"raw": (verdict.final_text or "")[:8000]}
        outcome = "dispatch_failed"
        async with ctx.session_factory() as session:
            decision_id = ctx.task.payload.get("observe_decision_id")
            row = await session.get(GroupObserveDecision, decision_id) if decision_id else None
            if row is not None and row.dispatch is not None:
                # 上一遍提交时断开、其实已经记下了：不再建一遍任务。
                return row.dispatch.get("said"), row.dispatch, row.outcome
            if verdict.final_text and is_rate_limited(verdict.final_text):
                # 终稿是额度告示（驱动按出错或按正文回传都有）：不是调度员的决定，不去解析。
                result["error"] = "rate_limited"
                if live and not await dispatch.quota_notice_sent(
                    session, intake.bot.id, intake.chat_id
                ):
                    line = msg("dispatch_rate_limited", ctx.locale)
            elif verdict.log_status != "success" or out.reason == "dispatch_timeout":
                result["error"] = out.reason or verdict.error_code or verdict.log_status
            else:
                try:
                    plan = dispatch.parse(
                        verdict.final_text,
                        ctx.dispatch_staff,
                        ctx.dispatch_codes,
                        # 单人群和有人 @ 它的回合都要回应：允许直接回一句。
                        solo=bool(
                            ctx.task.payload.get("solo") or ctx.task.payload.get("mentioned")
                        ),
                        referenced=ctx.dispatch_referenced,
                        # 没人直接找它（判断模型筛出来的那一轮）：只能补充已有的任务，不建新的。
                        addressed=bool(
                            ctx.task.payload.get("solo")
                            or ctx.task.payload.get("mentioned")
                            or ctx.task.payload.get("awaited")
                        ),
                    )
                except ValueError as exc:
                    outcome, result["error"] = "dispatch_invalid", str(exc)
                else:
                    outcome = dispatch.OUTCOMES[plan.action]
                    result["plan"] = {
                        "action": plan.action,
                        "reason": plan.reason,
                        "tasks": plan.tasks,
                        "task_code": plan.task_code,
                        "note": plan.note,
                        "question": plan.question,
                        "text": plan.text,
                        "mode": plan.mode,
                    }
                    result["codes"], line = await dispatch.record(
                        session,
                        plan=plan,
                        dispatcher=intake.bot,
                        chat_id=intake.chat_id,
                        event_id=intake.inbound.id,
                        requester_id=intake.speaker.user_id,
                        requester_name=intake.speaker.display_name or "",
                        staff=ctx.dispatch_staff,
                        decision_id=decision_id,
                        chat_task_id=ctx.task.id,
                        live=live,
                        requester_pid=intake.speaker.platform_user_id,
                        base_url=ctx.public_base_url,
                        speakers=ctx.dispatch_speakers,
                    )
            result["staff"] = [e.key for e in ctx.dispatch_staff]
            if line:
                result["said"] = line
            if row is not None:
                row.outcome = outcome
                row.dispatch = result
            await session.commit()
        return line, result, outcome

    async def _attach_files(
        self, ctx: TaskContext, pre: Prepared, verdict: Verdict, out: Outcome
    ) -> Verdict:
        """正文里链接的本地文件作为飞书文件消息发出，只是提到的换成文件名。

        见 reply_files。
        """
        bot = pre.intake.bot
        if (
            verdict.log_status not in ("success", "error")
            or not verdict.final_text
            or not ReplyFiles.applies(bot)
            or unlink(verdict.final_text) == verdict.final_text
        ):
            return verdict
        inbound = pre.intake.inbound
        async with ctx.session_factory() as session:
            text = await ReplyFiles(
                bot,
                pre.relay,
                ctx.cipher,
                session_id=pre.request.session_id if pre.request.worktree else "",
                touched=out.file_paths,
            ).attach(
                session,
                verdict.final_text,
                task_id=ctx.task.id,
                chat_id=str(inbound.reply_context.get("chat_id") or inbound.chat_id),
                reply_to=inbound.reply_context.get("message_id"),
            )
            await session.commit()
        return replace(verdict, final_text=text)

    async def _notify_long_task(
        self,
        ctx: TaskContext,
        pre: Prepared,
        verdict: Verdict,
        done: streams.Completion,
        elapsed: int,
    ) -> None:
        """耗时 ≥LONG_TASK_SECONDS 且正常完成时，另发一条完成提醒。

        流式气泡是原地刷新，企微 / 飞书都不会因此弹新消息通知，用户切走之后不知道已经
        完成。只有终稿仍由网关按流收尾（`delivery_mode=stream`）才需要：主动推送与后台切换
        那几路的终稿本身就是一条新消息，已经会提醒；提问轮的卡片同理，出错 / 被停不算完成。
        群聊与私聊一样直接发到会话里，不 @ 发言者。

        飞书带上 `_long_done`：网关改成只给提问人一张会提醒的「已完成」消息流卡片，会话里
        不再多一条；卡片建不成时照旧发 `markdown` 这条。
        """
        if (
            verdict.log_status != "success"
            or done.delivery_mode != "stream"
            or elapsed < self.LONG_TASK_SECONDS
        ):
            return
        delay = timedelta(seconds=self.LONG_TASK_NOTICE_DELAY_SECONDS)
        payload: dict[str, Any] = {"markdown": msg("long_task_done", ctx.locale, seconds=elapsed)}
        if pre.intake.bot.platform == "feishu" and pre.intake.speaker.platform_user_id:
            group = pre.intake.chat_type == "group"
            payload["_long_done"] = {
                "user": pre.intake.speaker.platform_user_id,
                "task_id": ctx.task.id,
                "seconds": elapsed,
                "group": group,
                # 群里卡片的预览写上问的是什么，几轮才分得清；私聊不建卡片，不用带。
                "question": _question(pre.intake.text) if group else "",
            }

        async def write() -> None:
            async with ctx.session_factory() as session:
                await outbox.add(
                    session,
                    bot_id=pre.intake.bot.id,
                    platform=pre.intake.bot.platform,
                    kind="send",
                    dedupe_key=f"{ctx.task.id}:send:long_done",
                    target={"chat_id": pre.intake.chat_id},
                    payload=payload,
                    not_before=datetime.now(UTC) + delay,
                )
                await session.commit()

        await outage.settle(write, what="long_task_notice")
        ctx.log.info("long_task_notice_queued", elapsed_s=elapsed)

    async def _enter_background(
        self, session: AsyncSession, ctx: TaskContext, pre: Prepared, out: Outcome
    ) -> BackgroundRun:
        """主回合结束时还有后台任务：记一段后台阶段，建观察任务接上节点。

        和任务终态同一事务：要么两样都有，要么都没有。同一会话还挂着一段 running（上一段的
        收尾没走完）：同一个会话的记为被新进程接替；不是同一个会话的关掉旧进程、告诉提问人，再记
        新的（一个会话只能有一段在跑）。
        """
        from coreman.core.chat import background_runs

        intake = pre.intake
        old = await background_runs.running_for(
            session, intake.bot.id, intake.session_key, lock=True
        )
        if old is not None and old.relay_session_id == pre.info.relay_session_id:
            # 这一轮没有写进旧进程（它已不在）：旧的一段交给它的观察任务收完。
            await background_runs.replace(session, old)
        elif old is not None:
            # 例如改绑到别的节点后换了新会话：直接写终态的话，结果和「停了」都没人告诉。
            await background_runs.request_close(session, old, "reset")
            await background_runs.conclude(session, old, "stopped", "superseded")
        deadline = out.background_deadline or pre.request.live_deadline or 0
        run = BackgroundRun(
            bot_id=intake.bot.id,
            session_key=intake.session_key,
            relay_session_id=pre.info.relay_session_id,
            origin_task_id=ctx.task.id,
            owner_platform_user_id=pre.request.live_owner,
            owner_user_id=intake.speaker.user_id,
            node_id=pre.relay.runtime_node_id,
            relay_server_id=pre.relay.id,
            platform=intake.bot.platform,
            chat_id=intake.chat_id,
            chat_type=intake.chat_type,
            origin_message_id=intake.inbound.reply_context.get("message_id"),
            tasks=list(out.background_tasks),
            deadline=datetime.fromtimestamp(deadline, UTC),
            card_ref={"task_id": ctx.task.id},
            silent=bool(ctx.task.payload.get("work_silent")),
        )
        session.add(run)
        await session.flush()
        run.secrets_enc = background_runs.seal_secrets(ctx.cipher, run, ctx.secrets)
        await background_runs.enqueue_watch(session, run)
        ctx.log.info(
            "background_started",
            run_id=run.id,
            running=len(background_runs.running(run.tasks)),
        )
        return run

    async def _after_finalize(self, ctx: TaskContext, pre: Prepared, verdict: Verdict) -> None:
        """收尾之后的挂钩（清理本轮独有的状态）。只在这一轮真的抢到终态时才会走到。"""

    async def _release_marks(self, ctx: TaskContext, pre: Prepared) -> None:
        """个人助理：这一轮打的「处理中」表情还挂着的撤掉；交给子任务或调度接着查的，等那件事的
        结论交回的这一轮结束再撤（`marks.release_due`）。

        以所有者身份调飞书，自己一个短事务；撤不掉的留给盯消息顺带的检查再试，不影响这一轮。
        调过飞书之后照常提交：刷新过的令牌不能丢。
        """
        if pre.intake.bot.kind != "assistant":
            return
        from coreman.core.assistants import watch
        from coreman.core.assistants.approvals import marks
        from coreman.core.db.models import AssistantSettings, Bot
        from coreman.core.feishu_personal.toolbase import Call

        released = 0
        try:
            async with ctx.session_factory() as session:
                bot = await session.get(Bot, pre.intake.bot.id)
                prefs = await session.get(AssistantSettings, pre.intake.bot.id)
                if bot is None or prefs is None or not await marks.due(session, bot.id):
                    return
                scope, _code = await watch.owner_scope(session, bot, prefs)
                if scope is not None:
                    try:
                        released = await marks.release_due(
                            session, Call(session, ctx.cipher, scope), bot.id
                        )
                    except Exception as exc:  # noqa: BLE001 只记类型，留给顺带检查再试
                        ctx.log.warning("assistant_marks_release_failed", **failure_fields(exc))
                await session.commit()
        except Exception as exc:  # noqa: BLE001 收尾之后的兜底，不影响这一轮
            ctx.log.warning("assistant_marks_release_failed", **failure_fields(exc))
        if released:
            ctx.log.info("assistant_marks_released", count=released)

    async def _release_writes(self, ctx: TaskContext, pre: Prepared, verdict: Verdict) -> None:
        """本轮暂存的业务系统写操作（以及个人助理的云服务写操作）：正常结束就在终稿之后发一张
        确认卡，否则作废。"""
        from coreman.core.cloud_proxy import confirm as cloud_confirm
        from coreman.core.systems_catalog import batch as systems_batch
        from coreman.core.systems_catalog import confirm as systems_confirm

        send = verdict.log_status in ("success", "ask_user")
        bot_id, task_id = pre.intake.bot.id, ctx.task.id

        async def release_writes() -> bool:
            async with ctx.session_factory() as session:
                queued = await systems_confirm.release(
                    session, ctx.cipher, bot_id=bot_id, task_id=task_id, send=send
                )
                await session.commit()
            return queued

        async def release_batch() -> bool:
            async with ctx.session_factory() as session:
                queued = await systems_batch.release(
                    session, ctx.cipher, bot_id=bot_id, task_id=task_id, send=send
                )
                await session.commit()
            return queued

        async def release_cloud() -> bool:
            async with ctx.session_factory() as session:
                queued = await cloud_confirm.release(
                    session, bot_id=bot_id, task_id=task_id, send=send
                )
                await session.commit()
            return queued

        # 各种批次各自一个事务、各自兜住异常：前一个出错不能让后面的不交出去。
        sent = cloud_sent = False
        try:
            sent = await outage.settle(release_writes, what="systems_write_release")
        except Exception as exc:  # noqa: BLE001 只记类型
            ctx.log.warning("systems_write_release_failed", **failure_fields(exc))
        batch_sent = False
        try:
            batch_sent = await outage.settle(release_batch, what="systems_batch_release")
        except Exception as exc:  # noqa: BLE001 只记类型
            ctx.log.warning("systems_batch_release_failed", **failure_fields(exc))
        try:
            cloud_sent = await outage.settle(release_cloud, what="cloud_write_release")
        except Exception as exc:  # noqa: BLE001 只记类型
            ctx.log.warning("cloud_write_release_failed", **failure_fields(exc))
        if sent:
            ctx.log.info("systems_write_card_queued")
        if batch_sent:
            ctx.log.info("systems_batch_card_queued")
        if cloud_sent:
            ctx.log.info("cloud_write_card_queued")
        if pre.intake.bot.kind == "assistant":
            await self._release_assistant_writes(ctx, pre, send)

    async def _release_assistant_writes(self, ctx: TaskContext, pre: Prepared, send: bool) -> None:
        """个人助理本轮暂存的飞书写：在场的发确认卡，无人在场的合成一张审批单提交；没正常结束的
        整批作废。出了意外只记日志：没交出去的批次由确认卡的清理任务删掉，不影响这一轮。"""
        from coreman.core.assistants.approvals import batch

        async def release() -> str | None:
            async with ctx.session_factory() as session:
                mode = await batch.release(
                    session, bot_id=pre.intake.bot.id, task_id=ctx.task.id, send=send
                )
                await session.commit()
            return mode

        try:
            released = await outage.settle(release, what="assistant_writes_release")
        except Exception as exc:  # noqa: BLE001 只记类型
            ctx.log.warning("assistant_writes_release_failed", **failure_fields(exc))
            return
        if released:
            ctx.log.info("assistant_writes_released", mode=released)

    @staticmethod
    async def _icon_url(ctx: TaskContext) -> str:
        """卡片左上角的小图标；没配就整个字段不发（见 cards._source）。"""
        return str(await ctx.settings_store.get("card_icon_url", default="") or "")

    async def _open_choice(
        self, ctx: TaskContext, pre: Prepared, questions: list[dict[str, Any]]
    ) -> dict[str, Any]:
        """写 interaction_states(choice) 并渲染首题卡片；同一发言者的旧状态被覆盖。

        `context` 是提交轮重建这次请求要的全部东西（relay 会话、模型、工作目录、提示词）：
        答完题再回到模型时，原来那个任务早就结束了，只有这份快照能把上下文接回去。里面
        一个密钥都不能有——env 与凭据留在 bots 表里，提交轮自己去解。提示词也不存：
        提交轮本来就按本轮重新构建身份与授权（见 choice_submit），而存下来的那份带着
        首轮的身份标签，留着只是让一个用不上的标签多躺在库里。
        """
        # 题面与选项是模型写的，会落进 interaction_states 再渲染成卡片发给用户：
        # 和终稿走的是两条路，所以这里单独过一次闸。
        questions = ctx.redact_json(questions)
        intake = pre.intake
        prefix = make_choice_prefix(
            intake.bot.bot_key,
            intake.speaker.platform_user_id,
            now=time.time(),
            rnd=uuid.uuid4().hex,
        )
        context = {
            "relay_session_id": str(pre.info.relay_session_id),
            "stream_id": ctx.stream_id,
            "relay_server_id": str(pre.relay.id),
            "model": pre.request.model,
            "working_dir": intake.bot.working_dir,
            "backend": pre.request.backend,
            "chat_type": intake.chat_type,
            "chat_id": intake.chat_id,
            "session_key": intake.session_key,
            "user_id": str(intake.speaker.user_id) if intake.speaker.user_id else None,
            "platform_user_id": intake.speaker.platform_user_id,
            "sse_timeout_seconds": intake.bot.sse_timeout_seconds,
            "verbosity_level": intake.bot.verbosity_level,
            "effort_level": pre.request.effort,
            # 提问这一轮只给本人看的，答完接着做的那一轮也一样。
            "private": ctx.private_turn or solo_group.kept_private(ctx.task),
        }
        state = {
            "questions": questions,
            "answers": [],
            "current_index": 0,
            "waiting_for_text": False,
            "waiting_since": None,
            "context": context,
        }
        async with ctx.session_factory() as session:
            await interactions.open_state(
                session,
                bot_id=intake.bot.id,
                kind=interactions.KIND_CHOICE,
                scope_key=interactions.choice_scope(intake.bot.id, intake.speaker.platform_user_id),
                state=state,
                task_id_prefix=prefix,
            )
            await session.commit()
        ctx.log.info("ask_user_opened", questions=len(questions), prefix=prefix)
        return choice_card(
            questions[0],
            index=0,
            total=len(questions),
            task_id=question_task_id(prefix, 0),
            icon_url=await self._icon_url(ctx),
            locale=ctx.locale,
            rich=intake.bot.platform == "feishu",
        )

    async def _queue_card(
        self, ctx: TaskContext, pre: Prepared, card: dict[str, Any] | None
    ) -> None:
        """主动模式下卡片也得自己入队；幂等键与网关那一路相同，两边抢着入也只会发一张。"""
        if card is None:
            return

        async def write() -> None:
            async with ctx.session_factory() as session:
                await outbox.add(
                    session,
                    bot_id=pre.intake.bot.id,
                    platform=pre.intake.bot.platform,
                    kind="send",
                    dedupe_key=f"{ctx.task.id}:card:0",
                    target={"chat_id": pre.intake.chat_id},
                    payload={"card": card},
                )
                await session.commit()

        await outage.settle(write, what="final_card")

    async def _push_if_proactive(
        self,
        ctx: TaskContext,
        pre: Prepared,
        verdict: Verdict,
        done: streams.Completion,
        card: dict[str, Any] | None = None,
        *,
        plain: bool = False,
    ) -> None:
        """流被别人改成了 proactive（网关排空、接管、租约换代）：终稿没人推了，自己推。

        判据用收尾那条 UPDATE 带回来的状态，不再另开一个事务去读：读和写之间正好插进一次
        drain，就会两边都以为对方负责终稿。`offset` 是网关已经投递出去的前缀长度（排空的
        finish 帧带走了那一段），只推剩下的，免得用户把同一段话看两遍。

        本任务自己切的后台走 `on_finish`；这里只兜「不是我切的」那一种，dedupe_key 固定
        `:send:final`，与后台增量的序号键不冲突，重复收尾也只会入队一条。

        只有真成功才配 ✅：出错 / 超时 / 被停走 `finish_failed`（同 `on_finish` 的口径），
        否则被接管的失败任务会被说成「任务已完成」。
        """
        if done.delivery_mode != "proactive":
            return
        pusher = pre.supervisor.pusher
        rest = (
            verdict.final_text[done.offset :]
            if verdict.log_status == "success" and not plain
            else verdict.final_text
        )
        ctx.log.info(
            "proactive_final_push",
            stream_version=done.version,
            status=verdict.log_status,
            offset=done.offset,
        )
        if verdict.log_status == "success" and not plain:
            # 开头那句已经说了「回复已生成」，终稿末尾的同一个标记去掉，只留一个。
            rest = rest.removesuffix(msg("done_suffix", ctx.locale))
            text = (
                pusher.cap(msg("bg_done_prefix", ctx.locale) + rest)
                if rest.strip()
                else msg("bg_done_plain", ctx.locale)
            )
        else:
            (text,) = pusher.finish_failed(rest)
        await pre.supervisor.push(text, dedupe_key=f"{ctx.task.id}:send:final")
        # 卡片排在终稿之后：先正文后选项卡，顺序反了用户会对着一张没头没尾的卡片发愣。
        await self._queue_card(ctx, pre, card)


def _quota_of(out: Outcome) -> Quota | None:
    """这一轮的流里带回来的额度；带了却认不出内容的，记成读取出错。"""
    if not out.rate_limits:
        return None
    quota = parse_quota(out.rate_limits) or Quota(
        read_status="error", error_code="invalid_provider_quota", seat_id=out.runtime_seat_id
    )
    return quota.model_copy(update={"source": "conversation"})


def _question(text: str) -> str:
    """提问的开头一句：去掉 @ 提及，压成一行，最多 30 个字。"""
    text = " ".join(_MENTION.sub(" ", text or "").split())
    return text if len(text) <= QUESTION_CHARS else text[: QUESTION_CHARS - 1] + "…"


QUESTION_CHARS = 30
_MENTION = re.compile(r"@\S+")
